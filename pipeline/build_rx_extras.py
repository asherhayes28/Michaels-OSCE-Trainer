"""
Two more kinds of Rx card, added to the rapid-fire bank (rapidfire/*.json) and served by the
💊 Rx drill source alongside the first-line cards. Both are list cards ("name everything you'd
say"), marked by meaning like grilling, so extra correct points cost nothing.

  ATHLETICS — drug counselling, one card per letter (Action, Timing, How it's taken, Length of
              treatment, Effects, Tests/monitoring, Interactions, Complications/contraindications,
              Supplementary advice) for the drugs OSCE counselling stations use. Built from the
              candidate's own vault flashcards where they exist (ATHLETICS_DRUGS), expanded to be
              comprehensive.
  reverse   — for every drug in the first-line bank: "Atropine: what is it used for?", the
              high-yield indications, capped at REVERSE_MAX.

Every card goes through the same web source check as the first-line bank (build_rapidfire:
source_check), with list-card rules: each point must be supported by a public Australian source
(TGA consumer medicine information, NPS, healthdirect, state guidelines…), and the checker adds
classic points that are missing. Cards with no verifiable citation are dropped.

  python -m pipeline.build_rx_extras --athletics            # drugs without ATHLETICS cards yet
  python -m pipeline.build_rx_extras --athletics --drug Clozapine --rebuild
  python -m pipeline.build_rx_extras --reverse              # drugs without a reverse card yet
"""
import argparse
import json
import logging
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed

from pipeline.build_grilling import CARDS_OUTPUT, WORKERS, _call, _finalise, _slug, athletics_cards
from pipeline.build_rapidfire import RAPID_DIR, load_bank, save_bank, source_check

logger = logging.getLogger("osce.build_rx_extras")

ATHLETICS_MAX = 12
REVERSE_MAX = 6
REVERSE_BATCH = 8

# (drug, drill group, vault note with ATHLETICS flashcards or None)
ATHLETICS_DRUGS = [
    ("Lithium", "Psychiatry", "Lithium"),
    ("Clozapine", "Psychiatry", "Clozapine"),
    ("Sodium valproate", "Psychiatry", None),
    ("SSRIs (e.g. sertraline)", "Psychiatry", None),
    ("Atypical antipsychotics (e.g. olanzapine, risperidone)", "Psychiatry", None),
    ("Warfarin", "Cardiorespiratory", "Warfarin"),
    ("Statins", "Cardiorespiratory", "Statin"),
    ("ACE inhibitors", "Cardiorespiratory", "Angiotensin Converting Enzyme Inhibitor"),
    ("Aspirin (secondary prevention)", "Cardiorespiratory", None),
    ("Ticagrelor", "Cardiorespiratory", None),
    ("Beta blockers (e.g. metoprolol)", "Cardiorespiratory", None),
    ("Apixaban (DOACs)", "Cardiorespiratory", None),
    ("Budesonide-formoterol (ICS-LABA)", "Cardiorespiratory", None),
    ("Salbutamol (reliever)", "Cardiorespiratory", None),
    ("Metformin", "Abdominal & endocrine", "Metformin"),
    ("Levothyroxine", "Abdominal & endocrine", "Levothyroxine"),
    ("Insulin (basal-bolus)", "Abdominal & endocrine", None),
    ("SGLT2 inhibitors (e.g. empagliflozin)", "Abdominal & endocrine", None),
    ("Mesalazine", "Abdominal & endocrine", None),
    ("Methotrexate", "Musculoskeletal", "Methotrexate"),
    ("Bisphosphonates", "Musculoskeletal", "Bisphosphonate"),
    ("Allopurinol", "Musculoskeletal", None),
    ("Colchicine", "Musculoskeletal", None),
    ("Corticosteroids (oral prednisolone)", "Medicine", "Corticosteroid"),
    ("Oxycodone (opioid analgesia)", "Medicine", None),
    ("Furosemide", "Medicine", None),
    ("Menopausal hormone therapy", "Women's health", "Hormone Replacement Therapy"),
    ("Combined oral contraceptive pill", "Women's health", None),
    ("HIV PrEP (tenofovir-emtricitabine)", "Primary care & prevention", "Emtricitabine-Tenofovir Disoproxil Fumarate"),
    ("Oral iron", "Primary care & prevention", "Iron Supplementation"),
    ("Adrenaline autoinjector", "Acute care & emergencies", None),
]

# (card id key, letter, section name, what the card asks)
LETTERS = [
    ("a", "A", "Action", "What does it do, and what is it used for?"),
    ("t1", "T", "Timing", "When and how often is it taken?"),
    ("h", "H", "How it's taken", "How is it taken?"),
    ("l", "L", "Length of treatment", "How long is it taken for, and how soon does it work?"),
    ("e", "E", "Effects", "What are the expected effects and side effects, including red flags?"),
    ("t2", "T", "Tests and monitoring", "What tests and monitoring are needed?"),
    ("i", "I", "Interactions", "What are the important interactions?"),
    ("c", "C", "Complications and contraindications", "What are the complications and contraindications?"),
    ("s", "S", "Supplementary advice", "What supplementary advice do you give the patient?"),
]

# What each letter covers, and its point cap. A point belongs to exactly one letter: "never stop
# suddenly" is supplementary advice, not length of treatment; "TSH 6 weeks after a dose change"
# is tests, not length. Short letters stay short — padding them with other letters' points is
# what made the L cards unanswerable.
LETTER_SCOPE = {
    "a": (5, "what class of drug it is, how it works in plain terms, and what it's used for"),
    "t1": (3, "when and how often: time of day, frequency, relation to meals/sleep, missed doses"),
    "h": (5, "route, formulation, how to take it (with water/food, swallow whole, inhaler technique), titration"),
    "l": (3, "ONLY how long it's taken for (lifelong, course length, until…) and how soon it starts working / full effect"),
    "e": (ATHLETICS_MAX, "expected effects and side effects: common ones, then red flags to seek help for"),
    "t2": (8, "tests and monitoring: baseline and ongoing bloods, levels, ECG, obs, how often, and dose titration by results"),
    "i": (10, "drug, food, alcohol and supplement interactions"),
    "c": (ATHLETICS_MAX, "complications and contraindications (absolute and relative), cautions, pregnancy/breastfeeding"),
    "s": (8, "everything else to tell the patient: don't stop suddenly, don't self-adjust, sick-day rules, driving, storage, what to carry, when to see the doctor"),
}

LIST_RULES = """Each card is one question an OSCE examiner or a counselling station asks about a drug,
answered out loud from memory as a list and marked point by point (by meaning, so a correct
point said differently still counts).

Card rules:
- Current Australian practice and Australian generic names/spelling (TGA consumer medicine
  information and product information, AMH, eTG, NPS, RACGP, state guidelines).
- Each answer point is one thing a student would say: `short` 1-6 words ("Agranulocytosis",
  "Take with food", "FBC weekly for 18 weeks"). `detail` is the useful why/how/threshold in at
  most ~20 words. Never put a different point inside `detail`.
- `accept`: 1-4 other ways to SAY the same point (synonyms, lay terms, abbreviations). Never
  broader or a different point.
- Points answer the question asked and nothing else, most important first. No trivia.
- `explanation`: one sentence, the thing worth remembering. `yield`: "high" or "core".
  `kind`: "medication". `sources`: [].
- Nothing unsafe or outdated: a student will say these to a patient."""

ATHLETICS_SYSTEM = f"""You write drug-counselling recall cards for a final-year Australian medical
student whose OSCE includes counselling stations. One card per ATHLETICS letter.

{LIST_RULES}

ATHLETICS cards for one drug, ids exactly: a (Action), t1 (Timing), h (How it's taken), l (Length
of treatment), e (Effects: expected effects + side effects incl. red flags to seek help for),
t2 (Tests/monitoring), i (Interactions), c (Complications/contraindications), s (Supplementary
advice). Write all nine, in that order, `cluster` = the drug name exactly as given.

What each card covers, and its maximum points: a point belongs to exactly ONE card, the one
whose scope it answers; never pad a short card with another card's points.
{chr(10).join(f"- {k}: at most {n} points: {scope}" for k, (n, scope) in LETTER_SCOPE.items())}

Within those limits be COMPREHENSIVE where the letter is a list (effects, interactions,
contraindications, monitoring): the student wants a complete mental set to discuss with a
patient. Short letters (timing, length) are usually 1-3 points: only what the question asks. If the
student's own flashcards are attached, keep every correct point from them, in their wording where
it's right, then add what's missing and fix anything wrong or outdated. Write clean cards, with no
notes about what you added."""

REVERSE_SYSTEM = f"""You write reverse drug cards for a final-year Australian medical student's
OSCE: given a drug, what is it used for?

{LIST_RULES}

For each drug given, write ONE card. `cluster` = the drug name as given. `question`:
"<Drug>: what is it used for?" (add "high-yield indications" if it has many). Answer points are
indications (conditions or situations), at most {REVERSE_MAX}, the highest-yield first. The
contexts where this student's bank already uses it as first-line are listed: include those that
are genuine indications (merge near-duplicates), and add other high-yield indications if the
drug has them. One point per DISTINCT indication: never split one condition into sub-scenarios,
thresholds or populations (acetylcysteine is "paracetamol overdose", one point, not four). A drug
with one main use gets one point; don't pad toward the maximum. `id`
= a short slug of the drug."""

LIST_SOURCE_SYSTEM = f"""You fact-check drug recall cards (lists: ATHLETICS counselling points, or a
drug's indications) against published Australian sources, using web search. Search finds only
public Australian sites: TGA consumer medicine information and product information, NPS,
healthdirect, state health guidelines, RCH, RACGP and similar.

{LIST_RULES}

For EVERY card, search for current Australian information on that drug and that question, then:
- "ok": every point is accurate and supported, nothing important is missing. Return unchanged.
- "fixed": return the corrected card: remove or correct points that are wrong or not supported,
  and ADD classic high-yield points that are missing (keep the card's item limit). Say what
  changed in `reason`.
- "drop": wrong at its core, or you could find no source supporting it.
For "ok" and "fixed", `citations` must list 1-3 pages you actually retrieved, each with the exact
URL from the search result and a short verbatim quote supporting the card's key points. Never
cite a page you did not retrieve. Keep each card's id and cluster."""

_bank_lock = threading.Lock()


def _merge_into_bank(group: str, cards: list[dict], replace_ids: set[str]):
    """Adds cards to a group's bank file, replacing these ids (unless hand-reviewed)."""
    with _bank_lock:
        bank = load_bank(group)
        reviewed = {c["id"] for c in bank if c.get("reviewed")}
        keep = [c for c in bank if c["id"] not in replace_ids or c["id"] in reviewed]
        new = [c for c in cards if c["id"] not in reviewed]
        save_bank(group, keep + new)


# ---- ATHLETICS ----

def build_athletics(drug: str, group: str, note: str | None) -> tuple[list[dict], list[str]]:
    user = f"Drug: {drug}. Use exactly \"{drug}\" as each card's cluster."
    flashcards = athletics_cards(note) if note else None
    if flashcards:
        user += f"\n\nTHE STUDENT'S OWN ATHLETICS FLASHCARDS:\n{flashcards}"
    drafted = _call(ATHLETICS_SYSTEM, user, CARDS_OUTPUT)["cards"]
    by_key = {c["id"].strip().lower(): c for c in drafted}
    cards = []
    for key, letter, section, ask in LETTERS:
        c = by_key.get(key)
        if not c:
            continue
        c = {**c, "cluster": drug, "kind": "medication",
             "question": f"ATHLETICS {letter} · {section}: {ask}"}  # the drug is the card's title
        done = _finalise([c], group, "vault" if flashcards else "generated", LETTER_SCOPE[key][0])
        if done:
            cards.append({**done[0], "id": f"{_slug(drug)}--athletics-{key}", "format": "athletics",
                          "letter": letter, "drug": drug})
    missing = [k for k, *_ in LETTERS if k not in by_key]
    kept, log = source_check(cards, LIST_SOURCE_SYSTEM, ATHLETICS_MAX)
    if missing:
        log.append(f"MISSING {drug}: no card written for {missing}")
    return kept, log


# ---- Re-scope: put every ATHLETICS point under the letter it answers ----
#
# Cards built before LETTER_SCOPE padded short letters with other letters' points (an L card
# listing "never stop suddenly" and "TSH 6 weeks after a dose change"). This pass only MOVES or
# DROPS points: the model returns references to existing points, never text, so nothing the
# source check didn't see can get in. A point moved between cards brings its card's citations.

RESCOPE_OUTPUT = {
    "type": "object",
    "properties": {"cards": {"type": "array", "items": {
        "type": "object",
        "properties": {"key": {"type": "string"}, "points": {"type": "array", "items": {"type": "string"}}},
        "required": ["key", "points"], "additionalProperties": False}}},
    "required": ["cards"], "additionalProperties": False,
}

RESCOPE_SYSTEM = f"""You re-file a drug's ATHLETICS counselling points so each card answers only
its own question. You are given the drug's nine cards with every point referenced as
"<card key>:<number>". Return, for each card key, the references of the points that belong on
that card, most important first.

Card scopes and maximum points:
{chr(10).join(f"- {k}: at most {n}: {scope}" for k, (n, scope) in LETTER_SCOPE.items())}

Rules: each point goes on exactly one card, the one whose scope it answers (move it if it's on
the wrong card). If two points say the same thing, keep the better one only. Drop a point that
answers no card's scope. Over a card's maximum, keep the most important. Every card needs at
least one point. Return references only; never new text."""


def rescope_athletics(cards: list[dict]) -> tuple[list[dict], list[str]]:
    """`cards`: one drug's ATHLETICS cards. Returns (updated cards, log lines)."""
    by_key = {c["id"].rsplit("athletics-", 1)[-1]: c for c in cards}
    listing = "\n\n".join(
        f"CARD {k} ({next(sec for kk, _, sec, _ in LETTERS if kk == k)}):\n"
        + "\n".join(f"  {k}:{n} {it['short']} — {it['detail']}" for n, it in enumerate(c["items"], 1))
        for k, c in by_key.items())
    drug = cards[0].get("drug") or cards[0]["cluster"]
    out = _call(RESCOPE_SYSTEM, f"Drug: {drug}\n\n{listing}", RESCOPE_OUTPUT)
    used: set[str] = set()
    log = []
    plan = {row["key"]: row["points"] for row in out.get("cards", []) if row.get("key") in by_key}
    updated = []
    for key, card in by_key.items():
        cap = LETTER_SCOPE[key][0]
        items, moved_from = [], set()
        for ref in plan.get(key, []):
            src_key, _, num = ref.partition(":")
            if ref in used or src_key not in by_key or not num.isdigit():
                continue
            src_items = by_key[src_key]["items"]
            if not 1 <= int(num) <= len(src_items) or len(items) >= cap:
                continue
            used.add(ref)
            items.append(src_items[int(num) - 1])
            if src_key != key:
                moved_from.add(src_key)
        if not items:  # never leave a card empty: keep its own first point
            items = card["items"][:1]
            log.append(f"KEPT {drug} {key}: re-scope left it empty")
        sources = list(card.get("sources", []))
        for k in moved_from:
            for src in by_key[k].get("sources", []):
                if src["url"] not in {x["url"] for x in sources}:
                    sources.append(src)
        before = [it["short"] for it in card["items"]]
        after = [it["short"] for it in items]
        if before != after:
            log.append(f"RESCOPE {drug} {key}: {before} -> {after}")
        updated.append({**card, "items": items, "sources": sources[:4]})
    return updated, log


def fix_athletics_question(card: dict) -> dict:
    key = card["id"].rsplit("athletics-", 1)[-1]
    _, letter, section, ask = next(row for row in LETTERS if row[0] == key)
    return {**card, "question": f"ATHLETICS {letter} · {section}: {ask}"}


# ---- Consolidate reverse cards: one point per distinct indication ----
#
# REVERSE_MAX let a drug with one real use fill up with that use's sub-scenarios: acetylcysteine's
# card listed four paracetamol-overdose thresholds as four "indications", so answering
# "paracetamol overdose" scored 1/4. This pass groups points that are the same indication. A
# group's name may only use words from its points (checked in code), and the grouped points'
# own text becomes its detail, so nothing new is written.

CONSOLIDATE_OUTPUT = {
    "type": "object",
    "properties": {"groups": {"type": "array", "items": {
        "type": "object",
        "properties": {"points": {"type": "array", "items": {"type": "integer"}}, "name": {"type": "string"}},
        "required": ["points", "name"], "additionalProperties": False}}},
    "required": ["groups"], "additionalProperties": False,
}

CONSOLIDATE_SYSTEM = """A reverse drug card asks "what is this drug used for?" and is marked one point
per INDICATION. You are given its numbered points. Some cards split one indication into several
points (sub-scenarios, thresholds, severities, routes or populations of the SAME condition, e.g.
"paracetamol overdose above the nomogram line" and "modified-release paracetamol overdose"). A
student who says the indication should get the point.

Return `groups`: every point number exactly once, grouping points that are the same indication.
A point that is its own distinct indication is a group of one. `name`: what a student would say
for the group ("Paracetamol overdose"), using ONLY words that appear in the group's points. For
a group of one, repeat that point's text. Different conditions are different indications even if
related (anaphylaxis vs cardiac arrest)."""

_WORD_RE = __import__("re").compile(r"[a-z0-9]+")


def consolidate_reverse(card: dict) -> tuple[dict, str | None]:
    items = card["items"]
    listing = "\n".join(f"{n}. {it['short']} — {it['detail']}" for n, it in enumerate(items, 1))
    out = _call(CONSOLIDATE_SYSTEM, f"Drug: {card['cluster']}\n\n{listing}", CONSOLIDATE_OUTPUT)
    groups = out.get("groups", [])
    seen = [n for g in groups for n in g["points"]]
    if sorted(seen) != list(range(1, len(items) + 1)):
        return card, f"SKIP {card['cluster']}: grouping didn't cover every point exactly once"
    new_items = []
    for g in groups:
        members = [items[n - 1] for n in g["points"]]
        if len(members) == 1:
            new_items.append(members[0])
            continue
        allowed = {w for m in members for w in _WORD_RE.findall(m["short"].lower())}
        name = g["name"].strip()
        if not name or not set(_WORD_RE.findall(name.lower())) <= allowed:
            name = members[0]["short"]  # a name with words of its own: fall back to the first point
        new_items.append({
            "short": name,
            "detail": "Includes: " + "; ".join(m["short"] for m in members),
            "accept": [a for m in members for a in [m["short"], *m.get("accept", [])] if a != name][:6],
        })
    if len(new_items) == len(items):
        return card, None
    return ({**card, "items": new_items},
            f"CONSOLIDATE {card['cluster']}: {[i['short'] for i in items]} -> {[i['short'] for i in new_items]}")


# ---- Reverse ----

def reverse_drugs() -> dict[str, dict]:
    """{drug name: {"group", "contexts": [questions]}} for every drug the first-line bank names
    (an item with a dose is a drug; its alternatives are drugs too)."""
    out: dict[str, dict] = {}
    for path in sorted(RAPID_DIR.glob("*.json")):
        for c in json.loads(path.read_text())["cards"]:
            if c.get("format"):
                continue
            for it in c["items"]:
                names = ([it["short"]] if it.get("dose") else []) + [a["name"] for a in it.get("alternatives") or []]
                for name in names:
                    entry = out.setdefault(name, {"group": c["group"], "contexts": []})
                    entry["contexts"].append(c["question"])
    return out


CANON_OUTPUT = {
    "type": "object",
    "properties": {"names": {"type": "array", "items": {
        "type": "object",
        "properties": {"n": {"type": "integer"}, "drug": {"type": "string"}},
        "required": ["n", "drug"], "additionalProperties": False}}},
    "required": ["names"], "additionalProperties": False,
}

CANON_SYSTEM = """You normalise drug names from a drill bank's answers so each drug gets ONE card.
For each numbered name return `drug`: the plain generic drug (or drug class, if the answer is a
class) a student would be asked about, without route, dose or formulation words ("IV insulin
infusion" -> "Insulin"; "Glucagon IM" -> "Glucagon"; "High-dose IV PPI" and "Proton pump
inhibitor" -> "Proton pump inhibitors"; "Mesalazine suppository" -> "Mesalazine"). Use the same
string for the same drug every time. Return "" for anything that isn't a drug (food, fluids,
procedures, "fast-acting oral carbohydrate", oxygen)."""


def canonical_drugs(raw: dict[str, dict]) -> dict[str, dict]:
    names = sorted(raw)
    out = _call(CANON_SYSTEM, "\n".join(f"{i}. {n}" for i, n in enumerate(names, 1)), CANON_OUTPUT)
    merged: dict[str, dict] = {}
    for row in out.get("names", []):
        if not isinstance(row.get("n"), int) or not 1 <= row["n"] <= len(names) or not row["drug"].strip():
            continue
        info = raw[names[row["n"] - 1]]
        entry = merged.setdefault(row["drug"].strip(), {"group": info["group"], "contexts": []})
        entry["contexts"] += [q for q in info["contexts"] if q not in entry["contexts"]]
    return merged


def build_reverse(batch: list[tuple[str, dict]]) -> tuple[list[dict], list[str]]:
    user = "Write one reverse card per drug.\n\n" + "\n\n".join(
        f"DRUG: {name}\n  first-line contexts in the bank:\n" + "\n".join(f"  - {q}" for q in info["contexts"][:8])
        for name, info in batch)
    drafted = _call(REVERSE_SYSTEM, user, CARDS_OUTPUT)["cards"]
    groups = {name: info["group"] for name, info in batch}
    cards = []
    for c in drafted:
        if c["cluster"] not in groups:
            continue
        done = _finalise([{**c, "kind": "medication"}], groups[c["cluster"]], "generated", REVERSE_MAX)
        if done:
            cards.append({**done[0], "id": f"{_slug(c['cluster'])}--reverse", "format": "reverse",
                          "drug": c["cluster"]})
    return source_check(cards, LIST_SOURCE_SYSTEM, REVERSE_MAX)


def _existing_ids() -> set[str]:
    return {c["id"] for p in RAPID_DIR.glob("*.json") for c in json.loads(p.read_text())["cards"]}


def main():
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    for noisy in ("httpx", "httpcore", "anthropic"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--athletics", action="store_true")
    ap.add_argument("--reverse", action="store_true")
    ap.add_argument("--drug", help="only this drug")
    ap.add_argument("--rebuild", action="store_true", help="rebuild cards that already exist")
    ap.add_argument("--consolidate", action="store_true",
                    help="merge reverse-card points that are the same indication (groups/renames only)")
    ap.add_argument("--rescope", action="store_true",
                    help="re-file existing ATHLETICS points under the letter each answers (moves/drops only)")
    args = ap.parse_args()

    if args.consolidate:
        cards = [c for p in sorted(RAPID_DIR.glob("*.json")) for c in json.loads(p.read_text())["cards"]
                 if c.get("format") == "reverse" and not c.get("reviewed")
                 and (not args.drug or c.get("drug") == args.drug)]
        log_lines, changed = [], 0
        with ThreadPoolExecutor(max_workers=WORKERS) as pool:
            futures = {pool.submit(consolidate_reverse, c): c for c in cards}
            for fut in as_completed(futures):
                try:
                    card, note = fut.result()
                except Exception as e:
                    logger.error("FAILED %s: %s", futures[fut]["cluster"], e)
                    continue
                if note:
                    log_lines.append(note)
                if note and note.startswith("CONSOLIDATE"):
                    changed += 1
                    _merge_into_bank(card["group"], [card], {card["id"]})
        with open(RAPID_DIR / "_source_log.txt", "a") as f:
            f.write("\n".join(log_lines) + "\n")
        logger.info("%d of %d reverse cards consolidated", changed, len(cards))
        return

    if args.rescope:
        by_drug: dict[str, list[dict]] = {}
        for path in sorted(RAPID_DIR.glob("*.json")):
            for c in json.loads(path.read_text())["cards"]:
                if c.get("format") == "athletics" and not c.get("reviewed") and (not args.drug or c.get("drug") == args.drug):
                    by_drug.setdefault(c.get("drug") or c["cluster"], []).append(c)
        log_lines = []
        with ThreadPoolExecutor(max_workers=WORKERS) as pool:
            futures = {pool.submit(rescope_athletics, cs): d for d, cs in by_drug.items()}
            for fut in as_completed(futures):
                d = futures[fut]
                try:
                    cards, log = fut.result()
                except Exception as e:
                    logger.error("FAILED %s: %s", d, e)
                    continue
                cards = [fix_athletics_question(c) for c in cards]
                for g in {c["group"] for c in cards}:
                    _merge_into_bank(g, [c for c in cards if c["group"] == g], {c["id"] for c in cards})
                logger.info("%-50s %d cards changed", d[:50], sum(1 for l in log if l.startswith("RESCOPE")))
                log_lines.extend(log)
        with open(RAPID_DIR / "_source_log.txt", "a") as f:
            f.write("\n".join(log_lines) + "\n")
        return
    if not (args.athletics or args.reverse):
        ap.error("pick --athletics and/or --reverse (or --rescope)")

    existing = _existing_ids()
    jobs = []  # (label, group-of-each-card resolver, fn)
    if args.athletics:
        for drug, group, note in ATHLETICS_DRUGS:
            if args.drug and drug != args.drug:
                continue
            if not args.rebuild and f"{_slug(drug)}--athletics-a" in existing:
                continue
            jobs.append((f"ATHLETICS {drug}", lambda d=drug, g=group, n=note: build_athletics(d, g, n)))
    if args.reverse:
        drugs = [(n, i) for n, i in sorted(canonical_drugs(reverse_drugs()).items())
                 if (not args.drug or n == args.drug)
                 and (args.rebuild or f"{_slug(n)}--reverse" not in existing)]
        for k in range(0, len(drugs), REVERSE_BATCH):
            batch = drugs[k:k + REVERSE_BATCH]
            jobs.append((f"reverse {batch[0][0]}…{batch[-1][0]}", lambda b=batch: build_reverse(b)))

    logger.info("%d job(s)", len(jobs))
    log_lines = []
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futures = {pool.submit(fn): label for label, fn in jobs}
        for fut in as_completed(futures):
            label = futures[fut]
            try:
                cards, log = fut.result()
            except Exception as e:
                logger.error("FAILED %s: %s", label, e)
                log_lines.append(f"FAILED {label}: {e}")
                continue
            by_group: dict[str, list[dict]] = {}
            for c in cards:
                by_group.setdefault(c["group"], []).append(c)
            for g, cs in by_group.items():
                _merge_into_bank(g, cs, {c["id"] for c in cs})
            logger.info("%-60s %2d cards kept (%d notes)", label[:60], len(cards), len(log))
            log_lines.extend(f"[{label}] {l}" for l in log)
    with open(RAPID_DIR / "_source_log.txt", "a") as f:
        f.write("\n".join(log_lines) + "\n")
    logger.info("Done. Notes appended to rapidfire/_source_log.txt.")


if __name__ == "__main__":
    main()
