"""
Applies the lessons learnt from the candidate's flags (drill_lessons: "bank:all", "extras:all",
per-group "grill:<group>") to EVERY existing card in the grilling bank (grilling/*.json) and the
station extras (drill_extras in the DB) — not just the flagged ones.

The flags all pointed at the same few faults: answer keys that cut one idea into several points
(a regimen's drugs, doses and duration scored separately; an LDL target scored apart from the
statin), questions too vague to say what's wanted ("How is X used?"), and station-extra questions
missing the patient context their answers depend on. So per card, Opus may only:

  - GROUP points that are parameters of another point (dose, duration, target, timing, the drugs
    of one regimen) into that point. A group's name may only use words from its points (checked in
    code), and the grouped points' text becomes its detail, so no new facts appear.
  - REWORD the question so it asks clearly for what the (regrouped) points are, and, for station
    extras, carries the patient context from the station's door stem.

Cards that were hand-reviewed, already repaired from a flag, or still retired by one are skipped.
Each processed card is stamped with LESSONS_VERSION, so a rerun only does what's new.

  python -m pipeline.apply_lessons                 # grilling + station extras
  python -m pipeline.apply_lessons --only grill
"""
import argparse
import json
import logging
import re
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed

from pipeline.build_grilling import GRILL_DIR, WORKERS, _call, load_bank, save_bank

logger = logging.getLogger("osce.apply_lessons")

LESSONS_VERSION = 1
BATCH = 10
_WORD_RE = re.compile(r"[a-z0-9]+")

OUTPUT = {
    "type": "object",
    "properties": {"cards": {"type": "array", "items": {
        "type": "object",
        "properties": {
            "n": {"type": "integer"},
            "verdict": {"type": "string", "enum": ["ok", "fix"]},
            "question": {"type": "string"},
            "groups": {"type": "array", "items": {
                "type": "object",
                "properties": {"points": {"type": "array", "items": {"type": "integer"}}, "name": {"type": "string"}},
                "required": ["points", "name"], "additionalProperties": False}},
            "why": {"type": "string"},
        },
        "required": ["n", "verdict", "question", "groups", "why"], "additionalProperties": False}}},
    "required": ["cards"], "additionalProperties": False,
}

SYSTEM = """You maintain a bank of OSCE recall cards that a medical student answers out loud and is
marked point by point. The student's flags have taught these rules, which EVERY card must follow:

{lessons}

For each card (numbered points), decide:
- "ok": it already follows the rules. Return question "" and groups [].
- "fix": return what to change, using ONLY these two tools:
  1. `groups`: every point number exactly once. Points that are parameters or sub-parts of ONE
     answer (a regimen's drugs, its dose, duration, target, timing, what follows it) go in one
     group; a point that's its own answer is a group of one. `name` = what the student would say
     for the group, using ONLY words that appear in its points (a group of one repeats its point).
     Don't group genuinely separate answers just because they're related.
  2. `question`: a reworded question ("" to keep it) that asks clearly for what the regrouped
     points are, naming the parts wanted when there are several kinds ("drug, target and next
     step"), and carrying any context the answers depend on. For STATION EXTRAS, take that context
     from the station's door stem (age, presentation, key history, findings, setting). Never put an
     answer point in the question, and don't add facts that aren't in the card or door stem.
`why`: one short line on what was wrong (empty for "ok")."""


def _lessons() -> list[str]:
    from app.db import get_drill_lessons
    return get_drill_lessons(["bank:all", "extras:all"], limit=30)


def _apply(card_items: list[dict], question: str, row: dict) -> tuple[list[dict], str, str | None]:
    """-> (items, question, note). Validates the grouping; an invalid one is ignored."""
    items, note = card_items, None
    groups = row.get("groups") or []
    seen = sorted(n for g in groups for n in g.get("points", []))
    if groups and seen == list(range(1, len(card_items) + 1)) and len(groups) < len(card_items):
        new = []
        for g in groups:
            members = [card_items[n - 1] for n in g["points"]]
            if len(members) == 1:
                new.append(members[0])
                continue
            allowed = {w for m in members for w in _WORD_RE.findall(m["short"].lower())}
            name = g["name"].strip()
            if not name or not set(_WORD_RE.findall(name.lower())) <= allowed:
                # A name with words of its own ("DAPT"): fall back to the members themselves.
                name = " + ".join(m["short"] for m in members)
            detail = "; ".join(m["short"] + (f" ({m['detail']})" if m.get("detail") and len(m["detail"]) <= 90 else "")
                               for m in members)
            merged = {
                "short": name,
                "detail": "Includes: " + detail,
                "accept": [a for m in members for a in [m["short"], *m.get("accept", [])] if a != name][:6],
            }
            ids = [i for m in members for i in m.get("source_ids", [])]
            if ids:
                merged["source_ids"] = ids
            new.append(merged)
        items = new
        note = f"{[m['short'] for m in card_items]} -> {[m['short'] for m in items]}"
    elif groups and seen != list(range(1, len(card_items) + 1)):
        note = "grouping ignored (didn't cover every point exactly once)"
    q = row.get("question", "").strip() or question
    return items, q, note


def _run_batch(cards: list[dict], door_stems: dict[str, str] | None = None) -> list[tuple[dict, list, str, str | None]]:
    """cards: [{"key", "question", "items", "case_id"?}] -> [(card, items, question, note)]."""
    lessons = "\n".join(f"- {l}" for l in _lessons())
    blocks = []
    for n, c in enumerate(cards, 1):
        b = f"CARD {n}{' (STATION EXTRA)' if c.get('case_id') else ''}\nQUESTION: {c['question']}\n"
        b += "\n".join(f"  {k}. {it['short']}" + (f" — {it['detail']}" if it.get("detail") else "")
                       for k, it in enumerate(c["items"], 1))
        if c.get("case_id") and door_stems:
            b += f"\nSTATION DOOR STEM: {door_stems.get(c['case_id'], '')[:1500]}"
        blocks.append(b)
    out = _call(SYSTEM.format(lessons=lessons), "\n\n".join(blocks), OUTPUT)
    rows = {r["n"]: r for r in out.get("cards", []) if isinstance(r.get("n"), int)}
    results = []
    for n, c in enumerate(cards, 1):
        r = rows.get(n)
        if not r or r["verdict"] == "ok":
            results.append((c, c["items"], c["question"], None))
            continue
        items, q, note = _apply(c["items"], c["question"], r)
        if q != c["question"]:
            note = (note + " | " if note else "") + f"Q: {q}"
        results.append((c, items, q, (note + f" — {r.get('why', '')}") if note else None))
    return results


# ---- Grilling bank ----

def apply_grilling(log: list[str]) -> int:
    from app.db import flagged_questions
    retired = flagged_questions(prefix="g:")
    groups = sorted(json.loads(p.read_text())["group"] for p in GRILL_DIR.glob("*.json"))
    changed = 0
    lock = threading.Lock()

    def one_group(group: str) -> int:
        bank = load_bank(group)
        todo = [c for c in bank if not c.get("reviewed") and not c.get("revised_from_flag")
                and c.get("lessons_v", 0) < LESSONS_VERSION and (f"g:{c['id']}", c["question"]) not in retired]
        n_changed = 0
        for k in range(0, len(todo), BATCH):
            batch = todo[k:k + BATCH]
            for card, items, q, note in _run_batch([{"key": c["id"], "question": c["question"], "items": c["items"]} for c in batch]):
                target = next(c for c in bank if c["id"] == card["key"])
                target["lessons_v"] = LESSONS_VERSION
                if note:
                    target["items"], target["question"] = items, q
                    n_changed += 1
                    with lock:
                        log.append(f"[grill {group}] {target['id']}: {note}")
            save_bank(group, bank)  # after every batch, so an interrupted run keeps its work
        return n_changed

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futures = {pool.submit(one_group, g): g for g in groups}
        for fut in as_completed(futures):
            g = futures[fut]
            try:
                n = fut.result()
            except Exception as e:
                logger.error("FAILED grill %s: %s", g, e)
                continue
            changed += n
            logger.info("grill %-30s %d cards changed", g, n)
    return changed


# ---- Station extras ----

def apply_extras(log: list[str]) -> int:
    from app.db import flagged_questions, get_conn, get_drill_extras, row_to_case, upsert_drill_extras
    from app.drills import _slug
    flagged = {uid for uid, _ in flagged_questions(prefix="x:")}
    entries = get_drill_extras()
    with get_conn() as conn:
        stems = {r["id"]: row_to_case(r)["door_stem"] for r in conn.execute("SELECT * FROM cases")}
    changed = 0
    lock = threading.Lock()

    def one_case(case_id: str) -> int:
        entry = entries[case_id]
        todo = [u for u in entry["units"] if u.get("lessons_v", 0) < LESSONS_VERSION and u.get("questions")
                and f"x:{case_id}/{_slug(u['title'])}" not in flagged]
        n_changed = 0
        for k in range(0, len(todo), BATCH):
            batch = todo[k:k + BATCH]
            cards = [{"key": u["title"], "question": u["questions"][0], "items": u["items"], "case_id": case_id} for u in batch]
            for card, items, q, note in _run_batch(cards, stems):
                u = next(x for x in entry["units"] if x["title"] == card["key"])
                u["lessons_v"] = LESSONS_VERSION
                if note:
                    u["items"] = items
                    if q != card["question"]:
                        # The reworded question replaces all of the unit's old wordings: they
                        # share the fault it fixes.
                        u["questions"] = [q]
                    n_changed += 1
                    with lock:
                        log.append(f"[extra {case_id}] {u['title']}: {note}")
        upsert_drill_extras(case_id, entry["content_hash"], entry["units"])
        return n_changed

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futures = {pool.submit(one_case, cid): cid for cid in entries}
        for fut in as_completed(futures):
            cid = futures[fut]
            try:
                changed += fut.result()
            except Exception as e:
                logger.error("FAILED extras %s: %s", cid, e)
    logger.info("extras: %d units changed", changed)
    return changed


def main():
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    for noisy in ("httpx", "httpcore", "anthropic"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--only", choices=["grill", "extras"])
    args = ap.parse_args()
    log: list[str] = []
    try:
        if args.only in (None, "grill"):
            logger.info("grilling: %d cards changed", apply_grilling(log))
        if args.only in (None, "extras"):
            apply_extras(log)
    finally:
        (GRILL_DIR / "_lessons_log.txt").open("a").write("\n".join(log) + "\n")
    logger.info("Done. Changes logged to grilling/_lessons_log.txt.")


if __name__ == "__main__":
    main()
