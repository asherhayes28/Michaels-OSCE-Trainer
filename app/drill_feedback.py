"""
The ⚑ flag as a human-in-the-loop feedback channel for drill questions.

When the candidate flags a drill they say why (a one-tap reason, plus an optional comment), and
the flag carries everything needed to judge it: the question as served, their full answer, how
each item was marked and the guesses. The attempt itself is never recorded. A background repair
then:

  checklist drills — diagnoses the question against the answer key and the candidate's answer.
      A faulty question is replaced by a rewrite that must pass the independent question checker
      (drills.verify_questions); one that was fine (the complaint was really about marking) is
      kept. Either way the lesson is distilled into a rule — for this checklist, or for every
      checklist — that every later question writer and checker sees (drills.unit_lessons), and
      the other cached questions it applies to are re-checked against it straight away.
  grilling cards — the card is revised (question, answer points, accepted phrasings), retired
      if it can't be saved, or kept; the lesson goes to the bank builder for that group.
  station extras — the question is dropped (as before) and any general lesson recorded.

Every flag's outcome is stored on its drill_flags row and listed in the drill Stats panel.
"""
import json
import logging
import threading

from app.db import (
    add_drill_lesson,
    get_drill_lessons,
    get_drill_prompts,
    replace_cached_question,
    update_drill_flag,
    upsert_drill_prompts,
)
from app import drills

logger = logging.getLogger("osce.drill_feedback")

REASONS = {
    "giveaway": "The question gave away part of the answer.",
    "unclear": "It was unclear what was being asked, or it pointed at the wrong section/thing.",
    "unrealistic": "The scenario was clinically unrealistic or would teach unsafe practice.",
    "answer_key": "The answer key is wrong, outdated or incomplete.",
    "marking": "The marking was wrong (credit missed, or a guess wrongly penalised).",
    "other": "Something else (see comment).",
}

# Reasons that are about the question itself (vs. its marking or answer key).
QUESTION_REASONS = {"giveaway", "unclear", "unrealistic"}
_lock = threading.Lock()  # one repair at a time — they touch the same caches and files

REPAIR_TOOL = {
    "name": "submit_repair",
    "description": "Diagnose a flagged drill question and repair it.",
    "input_schema": {
        "type": "object",
        "properties": {
            "diagnosis": {"type": "string", "description": "One or two sentences: what actually went wrong."},
            "question_is_faulty": {"type": "boolean", "description": "True if the question itself contributed (gave away, misdirected, unclear, unrealistic). False ONLY when the question was fine and the problem was purely the marking."},
            "replacement": {"type": "string", "description": "A rewritten question that fixes the fault, or empty if not faulty."},
            "lesson": {"type": "string", "description": "A general, reusable rule for writing questions that would have prevented this, phrased as an instruction. Empty if there's nothing general to learn."},
            "lesson_scope": {"type": "string", "enum": ["this_checklist", "all_checklists", "none"]},
        },
        "required": ["diagnosis", "question_is_faulty", "replacement", "lesson", "lesson_scope"],
    },
}

REPAIR_SYSTEM = """A medical student drilling OSCE checklists by voice flagged a question. You
fix the question-writing, not the student: they're the human in the loop, and their flag is
evidence that something about the question misled or failed them.

You get the unit (its answer key and the checklist's other sections), the flagged question, the
other questions currently used for it, the student's reason and comment, their full answer and
how each item was marked.

Decide:
- Was the QUESTION faulty — did it give away items, point at the wrong section or only some of
  the items, set an unrealistic or unsafe scenario, or otherwise make a correct, complete answer
  unlikely? Then write a replacement that fixes it while following every question-writing rule
  (concrete ask, covers every item, names the section, gives nothing away, no item count).
- Or was the question fine and the problem the marking (credit missed, guess penalised)? Then
  question_is_faulty is false and replacement is empty.
- Distil a LESSON: a general, reusable instruction for question writers that would have
  prevented this — not a restatement of this one question. Scope it to "this_checklist" when it
  depends on this checklist's content, "all_checklists" when it's true of question-writing in
  general, "none" when there's nothing reusable (e.g. a pure marking slip).
Take the student's comment seriously; they know what they meant. Respond by calling
`submit_repair` once."""


def _item_states(unit: dict, results: list[str]) -> list[str]:
    lines = []
    for i, it in enumerate(unit["items"]):
        state = results[i] if i < len(results) else "?"
        text = f"{it['heading']} — parts: {', '.join(it['parts'])}" if it.get("parts") else it["full"]
        lines.append(f"{i + 1}. [{state}] {text}")
    return lines


def _context_block(unit, prompt, answer, reason, comment, context) -> str:
    results = (context or {}).get("results") or []
    guesses = (context or {}).get("guesses") or []
    parts = [
        f"UNIT: {unit['title']}",
        "ANSWER KEY (with how the student's answer was marked):",
        *_item_states(unit, results),
        f"FLAGGED QUESTION: {prompt}",
        f"STUDENT'S REASON: {REASONS.get(reason, reason or 'not given')}",
        f"STUDENT'S COMMENT: {comment or '(none)'}",
        "STUDENT'S ANSWER:\n<<<\n" + (answer or "(nothing said)")[:6000] + "\n>>>",
    ]
    if guesses:
        parts.append("GUESSES (said but not on the key): " + "; ".join(
            f"\"{g.get('quote')}\" ({g.get('kind')})" if isinstance(g, dict) else str(g) for g in guesses))
    return "\n".join(parts)


RULE_CHECK_OUTPUT = {
    "type": "object",
    "properties": {
        "breaches": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "key": {"type": "string"},
                    "offending_words": {"type": "string", "description": "The exact words in the question that break the rule."},
                },
                "required": ["key", "offending_words"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["breaches"],
    "additionalProperties": False,
}

RULE_CHECK_SYSTEM = """You check drill questions against ONE question-writing rule. A question
breaches it only if it does the specific thing the rule forbids — not because it could be
better, and not for any other fault. For each breach, copy the exact words in the question that
break the rule. When in doubt, it's not a breach."""


def _recheck(units: list[dict], all_units: list[dict], lesson: str | None = None) -> int:
    """Apply a new rule to existing cached questions: ONLY that rule — every other check already
    passed when they were written, and re-running the full checker churns good questions. A
    breach must quote the offending words (checked here), which keeps false positives out.
    Questions that breach are dropped; a unit left with none is regenerated (with the rule).
    Returns how many were dropped. With no `lesson`, only regenerates empty units."""
    from pipeline import build_grilling as bank  # the Opus structured-output call

    cache = get_drill_prompts()
    keyed: dict[str, tuple[str, str]] = {}
    lines = []
    for u in units:
        for q in cache.get(u["unit_id"], {}).get("prompts", []):
            key = f"q{len(keyed)}"
            keyed[key] = (u["unit_id"], q)
            lines.append(f"{key} [{u['title']}]: {q}")
    dropped = 0
    if lesson and keyed:
        out = bank._call(RULE_CHECK_SYSTEM, f"RULE: {lesson}\n\nQUESTIONS:\n" + "\n".join(lines),
                         RULE_CHECK_OUTPUT)
        for b in out.get("breaches", []):
            hit = keyed.get(b.get("key"))
            words = drills._norm(b.get("offending_words", ""))
            if hit and words and words in drills._norm(hit[1]):
                replace_cached_question(*hit, None)
                dropped += 1
    cache = get_drill_prompts()
    emptied = [u for u in units if u["unit_id"] in cache and not cache[u["unit_id"]].get("prompts")]
    by_checklist: dict[str, list[dict]] = {}
    for u in emptied:
        by_checklist.setdefault(u["checklist_id"], []).append(u)
    for cid, us in by_checklist.items():
        upsert_drill_prompts(drills.generate_prompts_for_checklist(
            us, [x for x in all_units if x["checklist_id"] == cid]))
    return dropped


def repair_checklist_flag(flag_id, unit, prompt, answer, reason, comment, context):
    all_units = drills.build_units()
    unit = drills.with_parts(unit)
    others = [q for q in get_drill_prompts().get(unit["unit_id"], {}).get("prompts", []) if q != prompt]
    user = _context_block(unit, prompt, answer, reason, comment, context)
    user += "\nOTHER QUESTIONS CURRENTLY USED FOR THIS UNIT: " + (" | ".join(others) or "(none)")
    existing = drills.unit_lessons(unit)
    if existing:
        user += "\nRULES ALREADY LEARNT (don't repeat them as the lesson):\n" + "\n".join(f"- {l}" for l in existing)
    sections = drills._other_sections(unit, all_units)
    if sections:
        user += "\nTHE CHECKLIST'S OTHER SECTIONS: " + "; ".join(sections)

    resp = drills.client().messages.create(
        model=drills.MARKING_MODEL, max_tokens=2000, timeout=60.0, system=REPAIR_SYSTEM,
        tools=[REPAIR_TOOL], tool_choice={"type": "tool", "name": "submit_repair"},
        messages=[{"role": "user", "content": user}],
    )
    r = next(b.input for b in resp.content if b.type == "tool_use")
    outcome = {"diagnosis": r.get("diagnosis", ""), "lesson": "", "replacement": None}

    lesson, scope = (r.get("lesson") or "").strip(), r.get("lesson_scope", "none")
    if lesson and scope in ("this_checklist", "all_checklists"):
        add_drill_lesson("all_checklists" if scope == "all_checklists" else f"checklist:{unit['checklist_id']}",
                         lesson, flag_id)
        outcome["lesson"], outcome["lesson_scope"] = lesson, scope

    # The candidate is the human in the loop: when they say the QUESTION misled them, it doesn't
    # go back into rotation, whatever the model concluded.
    faulty = bool(r.get("question_is_faulty")) or reason in QUESTION_REASONS
    if faulty:
        replacement = (r.get("replacement") or "").strip()
        ok = False
        if replacement and not drills._prompt_leaks(replacement, unit):
            passing, failures = drills.verify_questions([{
                "id": unit["unit_id"], "items": [it["full"] for it in unit["items"]], "questions": [replacement],
                "others": sections, "style": drills._question_style(unit), "lessons": drills.unit_lessons(unit)}])
            ok = bool(passing.get(unit["unit_id"]))
            if not ok:
                outcome["replacement_rejected"] = [why for _, why in failures.get(unit["unit_id"], [])]
        replace_cached_question(unit["unit_id"], prompt, replacement if ok else None)
        outcome["replacement"] = replacement if ok else None
        resolution = "replaced" if ok else "removed"
    else:
        replace_cached_question(unit["unit_id"], prompt, prompt)  # the question was fine — put it back
        resolution = "kept"

    # Apply the new rule to the rest of THIS checklist now. A rule for every checklist shapes
    # every question written from here on, but doesn't sweep the whole library — a sweep churns
    # far more good questions than it catches bad ones.
    if outcome["lesson"]:
        scope_units = [u for u in all_units if u["checklist_id"] == unit["checklist_id"]]
        outcome["rechecked_dropped"] = _recheck(scope_units, all_units, outcome["lesson"])
    elif resolution == "removed" and not get_drill_prompts().get(unit["unit_id"], {}).get("prompts"):
        _recheck([unit], all_units)  # regenerates a unit left with no questions
    return resolution, outcome


# ---- Grilling cards ----

GRILL_REPAIR_SYSTEM = """A medical student drilling OSCE examiner-grilling cards by voice flagged a
card. Their flag is evidence: take their reason and comment seriously, and check them against
current Australian practice (eTG, AMH, Australian Immunisation Handbook, RACGP). You get the card,
their full answer, how each point was marked and their reason.

Decide the action:
- "revise": fix the card. Fix wrong or outdated facts; reword a question that gave something
  away or was ambiguous; split or merge points; and when marking missed something they genuinely
  said, add their phrasing to that point's `accept` list (only if it truly means the same thing).
  Keep what was right.
- "retire": the card is wrong at its core or can't be marked fairly.
- "keep": the card is right and fairly marked — the student's answer genuinely missed it.
Also distil a LESSON for whoever writes more cards in this group: a reusable instruction that
would have prevented this, or empty if there's nothing general to learn.

Card rules: the question asks one thing; 1-8 answer points (aim 3-6); `short` is what a student
would say (1-5 words); `detail` at most ~20 words; `accept` lists 1-5 spoken phrasings meaning
the same thing; `explanation` 1-3 sentences; nothing in the question gives a point away."""

GRILL_REPAIR_OUTPUT = {
    "type": "object",
    "properties": {
        "action": {"type": "string", "enum": ["revise", "retire", "keep"]},
        "diagnosis": {"type": "string"},
        "question": {"type": "string"},
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "short": {"type": "string"},
                    "detail": {"type": "string"},
                    "accept": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["short", "detail", "accept"],
                "additionalProperties": False,
            },
        },
        "explanation": {"type": "string"},
        "lesson": {"type": "string"},
    },
    "required": ["action", "diagnosis", "question", "items", "explanation", "lesson"],
    "additionalProperties": False,
}


def repair_grill_flag(flag_id, unit, prompt, answer, reason, comment, context):
    # The bank builder owns the card files (atomic writes) and the Opus structured-output call.
    from pipeline import build_grilling as bank

    card_id = unit["unit_id"][2:]
    group = unit["group"]
    cards = bank.load_bank(group)
    card = next((c for c in cards if c["id"] == card_id), None)
    if card is None:
        return "logged", {"diagnosis": "Card no longer in the bank."}
    user = _context_block(unit, prompt, answer, reason, comment, context)
    user += "\nTHE CARD (JSON):\n" + json.dumps(
        {k: card[k] for k in ("question", "items", "explanation")}, ensure_ascii=False, indent=1)
    r = bank._call(GRILL_REPAIR_SYSTEM, user, GRILL_REPAIR_OUTPUT)
    outcome = {"diagnosis": r["diagnosis"], "lesson": ""}
    if r.get("lesson", "").strip():
        add_drill_lesson(f"grill:{group}", r["lesson"].strip(), flag_id)
        outcome["lesson"] = r["lesson"].strip()

    action = r["action"]
    if action == "revise" and r["items"]:
        old_question = card["question"]
        card.update({
            "question": r["question"].strip() or old_question,
            "items": [{"short": it["short"].strip(), "detail": it["detail"].strip(),
                       "accept": [a.strip() for a in it.get("accept", []) if a.strip()][:5]}
                      for it in r["items"] if it.get("short", "").strip()][:8],
            "explanation": r["explanation"].strip() or card.get("explanation", ""),
            "reviewed": False,
            "revised_from_flag": flag_id,
        })
        bank.save_bank(group, cards)
        outcome["question"] = card["question"]
        outcome["question_changed"] = card["question"] != old_question
        return "revised", outcome
    if action == "keep":
        return "kept", outcome
    return "retired", outcome


def process_flag(flag_id: int, unit: dict | None, prompt: str, answer: str | None, reason: str | None,
                 comment: str | None, context: dict | None):
    """Run in a background thread by POST /api/drills/flag."""
    with _lock:
        try:
            if unit is None:
                resolution, outcome = "logged", {"diagnosis": "Drill no longer exists."}
            elif unit.get("source") == "frame" and unit.get("format") in ("case", "door"):
                kind = "worked case" if unit.get("format") == "case" else "door-stem card"
                resolution, outcome = "logged", {
                    "diagnosis": f"Flag on a {kind}.",
                    "reply": (f"Logged. This {kind} isn't from a source document: "
                              + ("its answer is computed by a calculator in app/frameworks.py, so a wrong answer "
                                 "means a calculator threshold needs fixing — that gets reviewed by hand."
                                 if kind == "worked case" else
                                 "it's a hand-written list of frameworks for the stem (app/frameworks.py DOOR_STEMS), "
                                 "reviewed by hand."))}
            elif unit.get("source") == "img":
                resolution, outcome = "logged", {
                    "diagnosis": "Image card — logged for review.",
                    "reply": "Logged. Image cards are fixed by hand (or with ✏️ Edit this card); "
                             "if the image itself is wrong or shows text, say so and it gets swapped."}
            elif unit.get("source") in ("grill", "rapid", "frame", "cond", "abx"):
                resolution, outcome = repair_bank_flag(flag_id, unit, prompt, answer, reason, comment, context)
            elif unit.get("source") in ("full", "emerg"):
                # Full-exam questions are fixed templates; the flag (with its marking context) is
                # the record for a hand fix of the checklist or the marking.
                kind = "Full-exam" if unit.get("source") == "full" else "Emergency"
                resolution, outcome = "logged", {"diagnosis": f"{kind} drill — logged for review."}
            elif unit.get("source") == "extra":
                resolution, outcome = repair_extra_flag(flag_id, unit, prompt, answer, reason, comment, context)
            else:
                resolution, outcome = repair_checklist_flag(flag_id, unit, prompt, answer, reason, comment, context)
            update_drill_flag(flag_id, "done", resolution, outcome)
            logger.info("Flag %s on %s: %s — %s", flag_id, unit and unit["unit_id"], resolution, outcome.get("diagnosis"))
        except Exception as e:
            logger.exception("Flag %s repair failed", flag_id)
            update_drill_flag(flag_id, "failed", None, {"error": str(e)[:300]})


# ---- Bank cards (grilling, Rx): web-grounded repair with a written reply ----
#
# Grilling and Rx flags used to be repaired from memory, and (until a lookup bug was fixed) not
# at all. Now Opus reads the flag, searches public Australian guideline sites, and returns a reply
# to the student with citations, a repaired card (or several, split by context), and a general
# lesson. Citations are verified in code against what the searches returned; content only
# changes on the strength of a verified citation.

BANK_LESSON_SCOPES = {"all_banks": "bank:all"}

BANK_REPAIR_OUTPUT = {
    "type": "object",
    "properties": {
        "reply": {"type": "string", "description": "Direct reply to the student about their flag, citing sources by URL."},
        "diagnosis": {"type": "string"},
        "action": {"type": "string", "enum": ["revise", "split", "keep", "retire"]},
        "cards": {"type": "array", "items": {
            "type": "object",
            "properties": {
                "question": {"type": "string"},
                "items": {"type": "array", "items": {
                    "type": "object",
                    "properties": {"short": {"type": "string"}, "detail": {"type": "string"},
                                   "accept": {"type": "array", "items": {"type": "string"}}},
                    "required": ["short", "detail", "accept"], "additionalProperties": False}},
                "explanation": {"type": "string"},
            },
            "required": ["question", "items", "explanation"], "additionalProperties": False}},
        "citations": {"type": "array", "items": {
            "type": "object",
            "properties": {"url": {"type": "string"}, "title": {"type": "string"}, "quote": {"type": "string"}},
            "required": ["url", "title", "quote"], "additionalProperties": False}},
        "lesson": {"type": "string"},
        "lesson_scope": {"type": "string", "enum": ["all_banks", "this_group", "none"]},
    },
    "required": ["reply", "diagnosis", "action", "cards", "citations", "lesson", "lesson_scope"],
    "additionalProperties": False,
}

BANK_REPAIR_SYSTEM = """A final-year Australian medical student drilling OSCE recall cards by voice
flagged a card. You are the senior clinician who maintains the bank. Take the flag seriously:
the student is usually right that something is wrong — with the facts, the question, or how the
answer is broken into points — and the point of the bank is efficient recall of what examiners
ask.

Search public Australian sources (state health guidelines, Austroads "Assessing Fitness to
Drive", RACGP, RCH, Stroke Foundation, Heart Foundation, TGA/NPS, healthdirect and similar) for
the facts the card depends on, then decide:
- "revise": fix the card — correct facts, reword the question so it asks ONE clear thing with the
  context needed to answer it, and shape the answer points the way a student would say them.
- "split": the honest answer depends on context (licence class, first seizure vs epilepsy,
  adult vs child…) — write one card per context, each self-contained.
- "keep": the card was right and fair; explain why in the reply.
- "retire": not worth drilling.

How answer points should be shaped (this is what students most often flag):
- One point = one thing a student would SAY in answer to this question. Parameters of a point —
  its dose, duration, target, threshold, timing, which drugs make up a regimen — are that point's
  `detail`, not separate points. "Dual antiplatelet therapy (aspirin + clopidogrel) for 21 days,
  then single" is ONE point (or two at most), not five.
- The question must make clear what's wanted and how much: no answer list the student couldn't
  reasonably be expected to produce from the question as asked.
- `short` 1-6 words; `detail` up to ~25 words; `accept`: other ways to say the same point.

`reply`: write to the student directly, 2-6 sentences: what was wrong (or why it was right), what
you changed, and the key facts with the source URL(s) inline. No flattery.
`citations`: 1-4 pages you actually retrieved, exact URLs from your searches, each with a short
verbatim quote supporting the card's facts. Never cite a page you didn't retrieve.
`lesson`: a reusable rule for writing ALL cards that would have prevented this (empty if none);
`lesson_scope` "all_banks" if it applies to every card, "this_group" if only to this topic."""


def _bank_for(unit: dict):
    if unit.get("source") == "frame":
        from pipeline import build_frameworks as bank
    elif unit.get("source") == "rapid":
        from pipeline import build_rapidfire as bank
    elif unit.get("source") == "cond":
        from pipeline import build_conditions as bank
    elif unit.get("source") == "abx":
        from pipeline import build_antibiotics as bank
    else:
        from pipeline import build_grilling as bank
    return bank


def repair_bank_flag(flag_id, unit, prompt, answer, reason, comment, context):
    from pipeline import build_grilling
    from pipeline.build_rapidfire import _host_allowed, _norm_url, _source_call
    bank = _bank_for(unit)
    card_id = unit["unit_id"][2:]
    group = unit["group"]
    cards = bank.load_bank(group)
    card = next((c for c in cards if c["id"] == card_id), None)
    if card is None:
        return "logged", {"diagnosis": "Card not found in its bank file.", "reply": ""}
    user = _context_block(unit, prompt, answer, reason, comment, context)
    user += "\nTHE CARD (JSON):\n" + json.dumps(
        {k: card[k] for k in ("question", "items", "explanation") if k in card}, ensure_ascii=False, indent=1)
    lessons = get_drill_lessons(["bank:all", f"grill:{group}"], limit=15)
    if lessons:
        user += "\n\nRULES ALREADY LEARNT FROM EARLIER FLAGS:\n" + "\n".join(f"- {l}" for l in lessons)
    r, seen_urls, _ = _source_call(user, BANK_REPAIR_SYSTEM, BANK_REPAIR_OUTPUT, max_uses=8)
    cites = [c for c in r.get("citations", [])
             if _host_allowed(c["url"]) and _norm_url(c["url"]) in seen_urls and c["quote"].strip()]
    outcome = {"diagnosis": r["diagnosis"], "reply": r["reply"].strip(), "citations": cites[:4], "lesson": ""}
    if r.get("lesson", "").strip() and r.get("lesson_scope") != "none":
        scope = "bank:all" if r["lesson_scope"] == "all_banks" else f"grill:{group}"
        add_drill_lesson(scope, r["lesson"].strip(), flag_id)
        outcome["lesson"] = r["lesson"].strip()

    action = r["action"]
    if action in ("revise", "split") and r["cards"]:
        if not cites:
            # Content only changes on a verified source; the card stays retired meanwhile.
            outcome["diagnosis"] += " (Not applied: no verifiable Australian source was found.)"
            return "logged", outcome
        new_cards = build_grilling._finalise(
            [{**card, "question": c["question"], "items": c["items"], "explanation": c["explanation"],
              "id": card_id.split("--", 1)[-1] + (f"-{k}" if k else "")}
             for k, c in enumerate(r["cards"][:4])],
            group, card.get("provenance", "generated"))
        if not new_cards:
            return "logged", outcome
        extra = {k: card[k] for k in ("format", "letter", "drug", "condition", "scenario_group") if k in card}
        new_cards[0]["id"] = card_id  # the first keeps the card's id (and its history)
        for c in new_cards:
            c.update(extra)
            c["revised_from_flag"] = flag_id
            if unit.get("source") in ("rapid", "cond", "abx"):
                c.update({"sources": cites[:3], "source_checked": True})
        if unit.get("source") in ("rapid", "abx") and card.get("format") in (None, "scenario"):
            from pipeline.build_rapidfire import extract_alternatives, extract_doses
            extract_doses(new_cards)
            extract_alternatives(new_cards)
        idx = cards.index(card)
        cards[idx:idx + 1] = new_cards
        bank.save_bank(group, cards)
        outcome["cards"] = [{"question": c["question"], "points": [i["short"] for i in c["items"]]} for c in new_cards]
        outcome["question"] = new_cards[0]["question"]
        outcome["question_changed"] = new_cards[0]["question"] != card["question"]
        return ("split" if len(new_cards) > 1 else "revised"), outcome
    if action == "keep":
        return "kept", outcome
    return "retired", outcome


# ---- Station extras: questions that need their case's context ----

EXTRA_REPAIR_OUTPUT = {
    "type": "object",
    "properties": {
        "reply": {"type": "string"},
        "diagnosis": {"type": "string"},
        "action": {"type": "string", "enum": ["rewrite", "retire"]},
        "questions": {"type": "array", "items": {"type": "string"}},
        "lesson": {"type": "string"},
    },
    "required": ["reply", "diagnosis", "action", "questions", "lesson"],
    "additionalProperties": False,
}

EXTRA_REPAIR_SYSTEM = """A medical student flagged a "station extra" drill: a recall question built
from one OSCE station's marking checklist. These often fail because the answer list depends on
the specific patient in that station, but the question didn't give that patient's details, so a
reasonable answer is marked wrong.

You get the station's door stem, the drill's answer list, the flagged question, and the student's
answer and comment. Decide:
- "rewrite": write 1-3 replacement questions that carry ALL the context the answer list depends
  on (age, key history, findings, setting from the door stem) and ask clearly for what the list
  contains, so a student who knows the topic could produce it. Don't reveal answer points.
- "retire": the list is too station-specific to be fair as recall.
`reply`: 2-5 sentences to the student, direct: was their answer reasonable, what was missing from
the question, what you changed. `lesson`: a reusable rule for writing all station-extra
questions (empty if none)."""


def repair_extra_flag(flag_id, unit, prompt, answer, reason, comment, context):
    from app import station_extras
    from app.db import get_conn, get_drill_extras, row_to_case, upsert_drill_extras
    case_id, _, slug = unit["unit_id"][2:].partition("/")
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM cases WHERE id = ?", (case_id,)).fetchone()
    case = row_to_case(row) if row else None
    entry = get_drill_extras().get(case_id)
    if case is None or entry is None:
        station_extras.drop_question(unit["unit_id"], prompt)
        return "removed", {"diagnosis": "Station no longer available; question removed.", "reply": ""}
    user = (f"STATION DOOR STEM:\n{case['door_stem']}\n\n" + _context_block(unit, prompt, answer, reason, comment, context))
    resp = drills.client().messages.create(
        model=drills.MARKING_MODEL, max_tokens=3000, system=EXTRA_REPAIR_SYSTEM,
        tools=[{"name": "submit", "description": "Submit the repair.", "input_schema": EXTRA_REPAIR_OUTPUT}],
        tool_choice={"type": "tool", "name": "submit"},
        messages=[{"role": "user", "content": user}])
    r = next(b.input for b in resp.content if b.type == "tool_use")
    # The tool isn't schema-enforced: infer a missing action from whether questions came back.
    r["questions"] = [q for q in r.get("questions") or [] if isinstance(q, str)]
    r.setdefault("action", "rewrite" if r["questions"] else "retire")
    outcome = {"diagnosis": r.get("diagnosis", ""), "reply": (r.get("reply") or "").strip(),
               "lesson": (r.get("lesson") or "").strip()}
    if outcome["lesson"]:
        add_drill_lesson("extras:all", outcome["lesson"], flag_id)
    for u in entry["units"]:
        if drills._slug(u["title"]) == slug:
            u["questions"] = [q for q in u.get("questions") or [] if q != prompt]
            if r["action"] == "rewrite":
                u["questions"] = [q.strip() for q in r["questions"] if q.strip()][:3] + u["questions"]
    upsert_drill_extras(case_id, entry["content_hash"], entry["units"])
    if r["action"] == "rewrite" and r["questions"]:
        outcome["question"] = r["questions"][0]
        return "rewritten", outcome
    return "removed", outcome
