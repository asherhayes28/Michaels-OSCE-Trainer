"""
Station extras: a second drill track built from the cases' own marking checklists — the
condition-specific content the grader expects (panic disorder management, LP consent risks,
hyperkalaemia red flags) that sits BEYOND the candidate's personal checklist library.

The split from checklists/*.json is deliberate and one-way:
  - checklists/*.json stays the candidate's "must cover" library — the only thing the Checklist
    Helper shows mid-station, and never written to from here.
  - Extras are derived, labelled separately in the UI ("Station extra" badge, own source filter),
    and cached in the drill_extras table, keyed by a hash of the case's checklist.

Per case, one model call distils the marking checklist into 0-4 short drill units, dropping
anything the library already covers (intro/consent/hand hygiene, ICE, SNAPIIT, SIGECAPS, the
exam routines) and generic communication, and keeping only reusable clinical content. Each
distilled item records which marking item(s) it came from, so an extra built from items you
MISSED in your last graded attempt at that station starts out weighted as weak (see
verdict_priors) — it surfaces before you've ever drilled it.
"""
import hashlib
import json
import logging
import re
import threading
from concurrent.futures import ThreadPoolExecutor

from anthropic import Anthropic

from app.config import ANTHROPIC_API_KEY, GRADING_MODEL
from app.db import (
    all_checklists,
    cases_for_extras,
    get_drill_extras,
    latest_verdicts_by_case,
    upsert_drill_extras,
)
from app.drills import DRILL_GROUPS, _slug, _write_questions, auto_letter, clean_name, verify_questions

logger = logging.getLogger("osce.station_extras")

# Accuracy matters more than speed here — it's an offline-ish background build, and deciding
# what's genuinely beyond the library (and clinically sound) is a judgement call.
EXTRAS_MODEL = GRADING_MODEL
BUILD_WORKERS = 4

# Extras share the core drill topics where they fit, so a panic-disorder extra follows SIGECAPS
# naturally; these cover station content with no matching personal checklist.
EXTRA_ONLY_GROUPS = ["Acute care & emergencies", "Medicine", "Surgery", "Primary care & prevention"]
ALL_GROUPS = list(DRILL_GROUPS) + EXTRA_ONLY_GROUPS

_client = None
_build_lock = threading.Lock()
_build_progress = {"running": False, "done": 0, "total": 0}


def client() -> Anthropic:
    global _client
    if _client is None:
        _client = Anthropic(api_key=ANTHROPIC_API_KEY)
    return _client


# Bump to re-distil every case when the distilling rules change (v2: one question per unit, every
# item must answer it, no items stated as scenario facts — the v1 units mixed symptom history,
# complication screens and red flags under one "red flags" question).
EXTRAS_RULES_VERSION = "2"


def _checklist_hash(case: dict) -> str:
    payload = EXTRAS_RULES_VERSION + json.dumps(case["checklist"], sort_keys=True)
    return hashlib.sha1(payload.encode()).hexdigest()[:16]


def library_summary() -> str:
    """Names + top two levels of the personal checklist library — enough for the model to judge
    "already covered" without sending all ~1,000 leaf items on every call."""
    lines = []
    for cl in all_checklists():
        parts = []
        for node in cl["items"]:
            label = node if isinstance(node, str) else node.get("label", "")
            kids = [] if isinstance(node, str) else node.get("items") or []
            kid_labels = [k if isinstance(k, str) else k.get("label", "") for k in kids]
            parts.append(label + (f" ({'; '.join(kid_labels)})" if kid_labels else ""))
        lines.append(f"- {clean_name(cl['name'])}: " + " | ".join(parts))
    return "\n".join(lines)


EXTRAS_TOOL = {
    "name": "submit_station_extras",
    "description": "Submit the drill units distilled from this station's marking checklist.",
    "input_schema": {
        "type": "object",
        "properties": {
            "units": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "title": {"type": "string", "description": "Short reusable topic, e.g. 'Panic disorder — management plan'"},
                        "group": {"type": "string", "enum": ALL_GROUPS},
                        "questions": {"type": "array", "items": {"type": "string"}},
                        "items": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "short": {"type": "string", "description": "Crisp recallable heading, 1-6 words"},
                                    "detail": {"type": "string", "description": "Optional one-line elaboration"},
                                    "source_ids": {"type": "array", "items": {"type": "string"}},
                                },
                                "required": ["short", "source_ids"],
                            },
                        },
                    },
                    "required": ["title", "group", "questions", "items"],
                },
            }
        },
        "required": ["units"],
    },
}

EXTRAS_SYSTEM = """You turn an OSCE station's marking checklist into quick-fire recall drills for
a medical student. The student already drills their OWN checklist library (given below) — your job
is to extract only what the marking checklist expects BEYOND that library.

DROP anything that is:
- already covered by the library — e.g. introductions, consent, hand hygiene, ICE, SNAPIIT/social
  history, SIGECAPS-style depression screening, the physical exam routines, SPIKES structure,
  systems-review questions the library already lists;
- generic communication/process ("establishes rapport", "summarises", "checks understanding",
  "uses no jargon", "thanks patient");
- trivially case-specific with no reusable lesson ("asks Sam about his job as a designer").

KEEP reusable clinical content specific to this presentation/condition: red flags and
differentials to screen for, condition-specific history points, investigations, management steps,
counselling content, risks/benefits for consent, safety-netting specifics, prescribing points.

Group what you keep into 0-6 units of 2-8 items each. Each unit answers ONE question, and every
item in it must be something a complete answer to that question includes — a good student asked
it would say all of them, and nothing in the unit is about a different question. Split mixed
lists: "diabetic neuropathy — symptom history" (character, distribution, nocturnal worsening,
unnoticed injuries) and "diabetic neuropathy — other complications to screen for" (vascular,
autonomic GI/GU, retinopathy) are two units, not one. The title must describe exactly what the
items are — call it "red flags" only if every item is a red flag. Write each item as a crisp recallable heading (1-6
words: "CBT", "Graded exposure", "SSRI if persistent") with an optional one-line detail, and list
the marking item id(s) it came from in source_ids. Titles must be reusable topics ("Panic attack —
cardiorespiratory red flags"), not the patient's name. It's fine — often correct — to return no
units at all if nothing beyond the library remains. Only include clinically accurate content.

For each unit write 2 short questions (1-2 sentences): a brief clinical setting drawn from this
station, then ask for the full list — concretely (what do you ask / examine / do / advise), never
"what areas" or "what components". Never name or hint at any item, never state the count, never
present some items and ask for "the others", and never put an item into the scenario as a given
fact (if "burning pain" is an item, the scenario mustn't say the patient has burning pain). E.g. "A 27-year-old has been diagnosed with
panic disorder after repeated ED visits. What does your management plan include?"

Pick the best-fitting group for each unit from the allowed list.

Respond by calling `submit_station_extras` once."""


def distil_case(case: dict, library: str) -> list[dict]:
    sections = []
    valid_ids = set()
    for sec in case["checklist"]:
        items = "\n".join(f"    [{it['id']}] {it['item']}" for it in sec.get("items", []))
        valid_ids |= {it["id"] for it in sec.get("items", [])}
        sections.append(f"  {sec.get('task', '')} — {sec.get('section', '')}\n{items}")
    user_content = (
        f"STUDENT'S CHECKLIST LIBRARY (already drilled — exclude):\n{library}\n\n"
        f"STATION DOOR STEM:\n{case['door_stem']}\n\n"
        f"MARKING CHECKLIST:\n" + "\n".join(sections)
    )
    resp = client().messages.create(
        model=EXTRAS_MODEL,
        max_tokens=4000,
        system=EXTRAS_SYSTEM,
        tools=[EXTRAS_TOOL],
        tool_choice={"type": "tool", "name": "submit_station_extras"},
        messages=[{"role": "user", "content": user_content}],
    )
    units = []
    for block in resp.content:
        if block.type != "tool_use" or block.name != "submit_station_extras":
            continue
        for u in block.input.get("units", []):
            if not isinstance(u, dict):
                continue
            items = [
                {
                    "short": it["short"].strip(),
                    "detail": (it.get("detail") or "").strip(),
                    "source_ids": [i for i in it.get("source_ids", []) if i in valid_ids],
                }
                for it in u.get("items", [])
                if isinstance(it, dict) and (it.get("short") or "").strip()
            ]
            questions = [q.strip() for q in u.get("questions", []) if isinstance(q, str) and q.strip()]
            if len(items) < 2 or not questions or not (u.get("title") or "").strip():
                continue
            units.append({
                "title": u["title"].strip(),
                "group": u.get("group") if u.get("group") in ALL_GROUPS else "Medicine",
                "questions": questions,
                "items": items[:8],
            })
    return units[:6]


def build_extras(case_ids: set[str] | None = None) -> None:
    """Builds (or rebuilds, if a case's checklist changed) extras for every case missing them —
    practiced cases first. Safe to call repeatedly; only one build runs at a time."""
    if not _build_lock.acquire(blocking=False):
        return
    try:
        cached = get_drill_extras()
        todo = [
            c for c in cases_for_extras()
            if (case_ids is None or c["id"] in case_ids)
            and (c["id"] not in cached
                 or cached[c["id"]]["content_hash"] != _checklist_hash(c)
                 or any(not u.get("verified") for u in cached[c["id"]]["units"]))
        ]
        _build_progress.update(running=True, done=0, total=len(todo))
        if not todo:
            return
        library = library_summary()

        def work(case):
            try:
                entry = cached.get(case["id"])
                if entry and entry["content_hash"] == _checklist_hash(case):
                    units = entry["units"]  # already distilled — only the question check is new
                else:
                    units = distil_case(case, library)
                    # An empty result is sometimes right (a pure communication station), but on a
                    # content-heavy checklist it's usually a model miss — one retry is cheap.
                    if not units and sum(len(s.get("items", [])) for s in case["checklist"]) >= 15:
                        units = distil_case(case, library)
                units = _verify_unit_questions(units)
                upsert_drill_extras(case["id"], _checklist_hash(case), units)
            except Exception:
                logger.exception("Station extras build failed for case %s", case["id"])
            finally:
                _build_progress["done"] += 1

        with ThreadPoolExecutor(max_workers=BUILD_WORKERS) as pool:
            list(pool.map(work, todo))
        logger.info("Station extras built for %d case(s)", len(todo))
    finally:
        _build_progress["running"] = False
        _build_lock.release()


def _verify_unit_questions(units: list[dict]) -> list[dict]:
    """Same independent coverage/give-away check as the core drills' questions (see
    app.drills.verify_questions). A unit left with no passing question falls back to a plain
    "<title> — list everything you'd cover"."""
    if not units:
        return units
    def item_texts(u):
        return [it["short"] + (f" — {it['detail']}" if it.get("detail") else "") for it in u["items"]]

    checked, failures = verify_questions([
        {"id": str(i), "items": item_texts(u), "questions": u["questions"]} for i, u in enumerate(units)
    ])
    # Like the core drills: a unit with no passing question gets one rewrite using the checker's
    # reasons, then a re-check — before falling back to the bare template.
    redo = [str(i) for i in range(len(units)) if not checked.get(str(i))]
    if redo:
        pseudo = {i: {"unit_id": i, "checklist_id": "extra", "title": units[int(i)]["title"],
                      "path": [units[int(i)]["title"]], "is_root": False, "acronym": None,
                      "items": [{"short": t} for t in item_texts(units[int(i)])]} for i in redo}
        try:
            rewritten = _write_questions(list(pseudo.values()), list(pseudo.values()),
                                         feedback={i: failures.get(i, []) for i in redo})
            again, _ = verify_questions([
                {"id": i, "items": item_texts(units[int(i)]), "questions": qs}
                for i, qs in rewritten.items() if qs
            ])
            for i, qs in again.items():
                if qs:
                    checked[i] = qs
        except Exception:
            logger.exception("Station extras question rewrite failed")
    return [{**u, "questions": checked.get(str(i), []), "verified": True} for i, u in enumerate(units)]


def drop_question(unit_id: str, prompt: str) -> bool:
    """Takes one flagged question out of a station extra's cached questions."""
    case_id, _, slug = unit_id[2:].partition("/")
    entry = get_drill_extras().get(case_id)
    if entry is None:
        return False
    changed = False
    for u in entry["units"]:
        if _slug(u["title"]) == slug and prompt in (u.get("questions") or []):
            u["questions"] = [q for q in u["questions"] if q != prompt]
            changed = True
    if changed:
        upsert_drill_extras(case_id, entry["content_hash"], entry["units"])
    return changed


def build_progress() -> dict:
    return dict(_build_progress)


def _case_label(case: dict) -> str:
    """The door stem's first informative sentence — skipping the "You are the on-call JMO…"
    setting line, which says nothing about which station this was."""
    stem = re.split(r"\n\s*TASK:", case["door_stem"], flags=re.I)[0].strip()
    # "Mr. Smith" isn't a sentence end — the label used to come out as just "Mr."
    stem = re.sub(r"\b(Mr|Mrs|Ms|Mx|Dr|Prof|St|Sr|Jr)\.", r"\1", stem)
    sentences = re.findall(r"[^.!?]+[.!?]", stem) or [stem]
    for sent in sentences:
        sent = sent.strip()
        if not re.match(r"^(you are|you're|you have been|you work)\b", sent, re.I):
            return sent if len(sent) <= 180 else sent[:177].rsplit(" ", 1)[0] + "…"
    return sentences[0].strip()[:180]


def build_extra_units() -> list[dict]:
    """Extras in the same unit shape app/drills.py uses, so selection, marking, stats and the UI
    all work unchanged — plus `source: "extra"`, the originating case, and cached questions."""
    cases = {c["id"]: c for c in cases_for_extras()}
    units = []
    for case_id, entry in get_drill_extras().items():
        case = cases.get(case_id)
        if case is None:
            continue
        for u in entry["units"]:
            items = [{
                "short": it["short"],
                "detail": it.get("detail", ""),
                "full": it["short"] + (f" — {it['detail']}" if it.get("detail") else ""),
                "letter": auto_letter(it["short"]),
                "sub": [],
                "source_ids": it.get("source_ids", []),
            } for it in u["items"]]
            units.append({
                "unit_id": f"x:{case_id}/{_slug(u['title'])}",
                "checklist_id": f"case:{case_id}",
                "checklist_name": u["title"],
                "checklist_type": "extra",
                "group": u["group"],
                "path": [],
                "title": u["title"],
                "is_root": False,
                "acronym": None,
                "items": items,
                "source": "extra",
                "case_id": case_id,
                "case_label": _case_label(case),
                "questions": u["questions"],
            })
    return units


def verdict_priors(units: list[dict]) -> dict[str, float]:
    """{unit_id: prior accuracy} for extras whose source marking items were graded in your most
    recent attempt at that station — used for weighting until you've actually drilled the unit."""
    verdicts = latest_verdicts_by_case()
    value = {"satisfied": 1.0, "partial": 0.5, "not_satisfied": 0.0}
    priors = {}
    for u in units:
        case_verdicts = verdicts.get(u.get("case_id"), {})
        scores = []
        for it in u["items"]:
            vs = [value.get(case_verdicts[i], 0.0) for i in it.get("source_ids", []) if i in case_verdicts]
            if vs:
                scores.append(min(vs))
        if scores:
            priors[u["unit_id"]] = sum(scores) / len(scores)
    return priors

