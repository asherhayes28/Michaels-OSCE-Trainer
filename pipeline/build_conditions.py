"""
Builds the 📚 Conditions bank (conditions/<group>.json): every condition on the MD2 EOY Clinical
Skills progression tracker (pipeline/inputs/exemplars/MD2 EOY Clinical Skills Exam - Progression
Tracker.pdf), as four recall cards each:

  presentation  the high-yield symptoms and signs
  ddx           a symptom-led stem (condition not named) → the condition and its top differentials
  ix            investigations, the diagnostic one first
  mx            first-line management

One Claude Opus 5.5 call per condition researches current Australian guidance with web search
(the Rx source check's guideline sites) and writes the four cards from it, following the lessons
learnt from flags. Every condition must cite pages its searches actually returned (verified in
code), or nothing is saved.

  python -m pipeline.build_conditions                     # conditions not built yet
  python -m pipeline.build_conditions --only "Gout,Pericarditis" --rebuild
  python -m pipeline.build_conditions --list              # the parsed tracker
"""
import argparse
import json
import logging
import re
import subprocess
import threading
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed

from pipeline.build_grilling import WORKERS, _finalise, _slug
from pipeline.build_rapidfire import SOURCE_DOMAINS, _norm_url, _source_call
from pipeline.pipeline_config import REPO_ROOT

logger = logging.getLogger("osce.build_conditions")

COND_DIR = REPO_ROOT / "conditions"
TRACKER = REPO_ROOT / "pipeline" / "inputs" / "exemplars" / "MD2 EOY Clinical Skills Exam - Progression Tracker.pdf"
FORMATS = ["presentation", "ddx", "ix", "mx"]
MAX_POINTS = {"presentation": 8, "ddx": 6, "ix": 8, "mx": 8}
SEARCHES = 8

# Tracker rows whose name alone is ambiguous: what the cards should be about.
RENAME = {
    "Urinary Tract": "Urinary tract infection (overview)",
    "Patellar": "Patellar tendinopathy / patellar tendon rupture",
    "Achilles": "Achilles tendinopathy / Achilles tendon rupture",
    "Rotator Cuff": "Rotator cuff tear / tendinopathy",
    "Epicondylitis": "Lateral and medial epicondylitis",
    "Compartment's Syndrome": "Compartment syndrome",
    "COMMON FRACTURES": "Common fractures (distal radius, scaphoid, neck of femur, ankle)",
}
WOMENS_HEALTH = re.compile(r"cervical|endometri|uterine|ovarian|pelvic inflammatory|ectopic|sexually", re.I)
ENDOCRINE = re.compile(r"graves|thyroid|diabetes|parathyroid|cushing|addison", re.I)


def _group(name: str, exam: str) -> str:
    """The tracker's exam column → the app's existing topic groups (so the topic filter works)."""
    if exam.startswith(("Respiratory", "Cardiovascular")):
        return "Cardiorespiratory"
    if exam.startswith("GIGU"):
        return "Women's health" if WOMENS_HEALTH.search(name) else "Abdominal & endocrine"
    if exam.startswith("MSK"):
        return "Abdominal & endocrine" if ENDOCRINE.search(name) else "Musculoskeletal"
    if exam.startswith("Neuro"):
        return "Neurology"
    return "Medicine"


def tracker_conditions() -> list[tuple[str, str, str]]:
    """[(condition as the cards name it, tracker exam column, drill group)] in tracker order."""
    text = subprocess.run(["pdftotext", "-layout", str(TRACKER), "-"], capture_output=True, text=True,
                          check=True).stdout
    out, seen = [], set()
    for line in text.splitlines():
        m = re.match(r"^\s*(\S.*?)\s{2,}((?:Respiratory|Cardiovascular|GIGU|MSK|Neuro)\b.*?)\s*$", line)
        if not m:
            continue
        raw, exam = m.group(1).strip(), m.group(2).strip()
        name = RENAME.get(raw, raw)
        # "INFECTIVE GASTROENTERITIS viral" → "Infective gastroenteritis viral"
        if name.isupper() or re.search(r"\b[A-Z]{5,}\b", name):
            name = re.sub(r"\b([A-Z])([A-Z]{4,})\b", lambda w: w.group(1) + w.group(2).lower(), name)
        if name.lower() not in seen:
            seen.add(name.lower())
            out.append((name, exam, _group(name, exam)))
    return out


ITEM = {
    "type": "object",
    "properties": {"short": {"type": "string"}, "detail": {"type": "string"},
                   "accept": {"type": "array", "items": {"type": "string"}}},
    "required": ["short", "detail", "accept"], "additionalProperties": False,
}
CARD = {
    "type": "object",
    "properties": {"question": {"type": "string"}, "items": {"type": "array", "items": ITEM},
                   "explanation": {"type": "string"}},
    "required": ["question", "items", "explanation"], "additionalProperties": False,
}
SPEC_OUTPUT = {
    "type": "object",
    "properties": {
        **{f: CARD for f in FORMATS},
        "citations": {"type": "array", "items": {
            "type": "object",
            "properties": {"url": {"type": "string"}, "title": {"type": "string"}, "quote": {"type": "string"}},
            "required": ["url", "title", "quote"], "additionalProperties": False}},
        "version_note": {"type": "string"},
    },
    "required": [*FORMATS, "citations", "version_note"],
    "additionalProperties": False,
}

SYSTEM = """You write four recall cards on ONE condition for a final-year Australian medical
student's OSCE (in under two weeks). They answer each card out loud and are marked point by
point, by meaning. Research current Australian guidance with web search first (eTG-aligned state
health guidelines, especially SA Health; RACGP; RCH; Heart Foundation; Lung Foundation/COPD-X;
Asthma Handbook; GESA; ASCIA; Stroke Foundation; Kidney Health Australia…), then write the cards
from what you found and standard Australian teaching.

THE FOUR CARDS:
- `presentation`: "<Condition>: what are the high-yield symptoms and signs?" (word it naturally).
  Points: the classic symptoms and examination signs an examiner expects, most discriminating
  first; risk factors only if they're the classic clue. 5-8 points.
- `ddx`: a SYMPTOM-LED stem that does NOT name the condition: a short patient (age, sex, the
  classic presentation, a key sign) ending "What are your top differential diagnoses?". Points:
  FIRST the condition itself (most likely), then the 3-5 differentials an examiner wants for that
  presentation, each `detail` = the one feature that separates it. 4-6 points.
- `ix`: "<Condition>: what investigations would you order, and which one is diagnostic?" Points:
  the DIAGNOSTIC/confirmatory investigation FIRST (its `detail` starts "Diagnostic:" and says the
  finding), then bedside, bloods and imaging that matter for this condition. 4-8 points.
- `mx`: "<Condition>: what is the first-line management?" Points: the first-line treatment as
  Australian guidance gives it (drug or procedure, non-pharmacological measures that are part of
  first-line care, the key referral/escalation). Exact drug name in `short`; dose, route and
  duration in `detail`. 3-8 points.
For a tracker row that's a symptom or a group ("Causes of haematemesis", "Common fractures"),
adapt: presentation = the features that point to each cause, ddx = the causes, etc.

Card rules (the student's flags taught these):
{lessons}
- Each question names the condition (except ddx) and says exactly what's wanted.
- One point = one thing the student would say. Parameters (dose, duration, threshold, the drugs
  of one regimen) go in that point's `detail`, not separate points.
- `short` 1-8 words as the student would say it; `detail` up to ~25 words with the exact
  numbers; `accept` 0-4 other ways to say it (abbreviations, lay terms, eponyms).
- `explanation`: the one thing worth remembering (a trap, the classic exam twist).
- Nothing from memory that a source you retrieved contradicts.
`citations`: 2-5 pages you actually retrieved, exact URLs from your searches, each with a short
verbatim quote. Never cite a page you didn't retrieve. `version_note`: what you followed."""

COND_DOMAINS = list(dict.fromkeys(SOURCE_DOMAINS + [
    "aci.health.nsw.gov.au", "copdx.org.au", "anzcor.org", "mja.com.au", "kemh.health.wa.gov.au",
    "clinicalexcellence.qld.gov.au", "gp.health.gov.au", "dermnetnz.org", "aoa.org.au",
    "physiotherapy.asn.au", "racs.edu.au", "sma.org.au"]))

_lock = threading.Lock()


def bank_path(group: str):
    return COND_DIR / f"{_slug(group)}.json"


def load_bank(group: str) -> list[dict]:
    p = bank_path(group)
    return json.loads(p.read_text())["cards"] if p.exists() else []


def save_bank(group: str, cards: list[dict]):
    COND_DIR.mkdir(exist_ok=True)
    tmp = bank_path(group).with_suffix(".json.tmp")
    tmp.write_text(json.dumps({"group": group, "cards": cards}, indent=2, ensure_ascii=False) + "\n")
    tmp.replace(bank_path(group))


def _lessons() -> str:
    from app.db import get_drill_lessons
    lessons = get_drill_lessons(["bank:all"], limit=20)
    return "\n".join(f"- {l}" for l in lessons) or "- (none yet)"


def build_condition(name: str, exam: str, group: str, lessons: str) -> list[dict]:
    out, seen, searches = _source_call(f"CONDITION: {name}\n(Tracker exam: {exam})", SYSTEM.replace("{lessons}", lessons),
                                       SPEC_OUTPUT, max_uses=SEARCHES, domains=COND_DOMAINS)
    host_ok = lambda u: any((urllib.parse.urlparse(u).hostname or "").lower().endswith(d) for d in COND_DOMAINS)
    cites = [c for c in out.get("citations", []) if host_ok(c["url"]) and _norm_url(c["url"]) in seen and c["quote"].strip()]
    if not cites:
        raise RuntimeError(f"{name}: no verifiable citation — nothing saved")
    key = _slug(name)
    cards = []
    for fmt in FORMATS:
        c = out[fmt]
        [card] = _finalise([{**c, "id": fmt, "cluster": name, "kind": "medication" if fmt == "mx" else "condition",
                             "yield": "high"}], group, "guideline", MAX_POINTS[fmt]) or [None]
        if card is None:
            continue
        card.update({"id": f"{key}--{fmt}", "format": fmt, "condition": name, "sources": cites[:4],
                     "source_checked": True, "searches": searches})
        cards.append(card)
    return cards


def main():
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    for noisy in ("httpx", "httpcore", "anthropic"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--only", help="condition names, comma-separated")
    ap.add_argument("--rebuild", action="store_true")
    ap.add_argument("--list", action="store_true")
    args = ap.parse_args()
    conds = tracker_conditions()
    if args.list:
        for name, exam, group in conds:
            print(f"{group:24} {exam:28} {name}")
        print(len(conds), "conditions")
        return
    only = {s.strip().lower() for s in args.only.split(",")} if args.only else None
    built = {c.get("condition") for p in COND_DIR.glob("*.json") for c in json.loads(p.read_text())["cards"]}
    jobs = [c for c in conds if (not only or c[0].lower() in only) and (args.rebuild or c[0] not in built)]
    lessons = _lessons()
    logger.info("%d condition(s) to build", len(jobs))
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futures = {pool.submit(build_condition, *c, lessons): c for c in jobs}
        for fut in as_completed(futures):
            name, _, group = futures[fut]
            try:
                cards = fut.result()
            except Exception as e:
                logger.error("FAILED %s: %s", name, e)
                continue
            with _lock:  # one bank file per group, shared by many conditions
                bank = [c for c in load_bank(group) if c.get("condition") != name or c.get("reviewed")]
                save_bank(group, bank + cards)
            logger.info("%-45s %s", name, " ".join(f"{c['format']}:{len(c['items'])}" for c in cards))


if __name__ == "__main__":
    main()
