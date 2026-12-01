"""
The Checklist Helper library: mnemonic and structured-approach checklists the candidate can flick
to mid-station (separate "Checklist Helper" tab, never shown to the roleplay model) as a
structure aid — the whole point being to stop dropping systems-review questions or a tiered
management approach under pressure.

Files under checklists/*.json are the source of truth (one file per checklist, editable directly
in an editor like VS Code) — the DB's checklist_library table is a queryable cache rebuilt from
disk on every startup, or on demand via POST /api/checklists/reload after a manual file edit.
Editing via the in-app UI writes back to the file too, so both paths stay in sync either way.

Two `type`s (purely a DISPLAY hint — both use the same recursive item schema below):
  - "mnemonic": top-level items render as big clickable letter tiles (click to reveal); the whole
    point is a compact memory-jogger you flick open only when stuck.
  - "structured": renders as an always-expanded, indented tree — no click-to-reveal — since a
    physical exam approach or a management ladder should be visible in full every time, not
    hidden behind a tap. Items can still carry a `letter` (e.g. a custom I-G-P sequence) without
    becoming a "mnemonic" checklist — `type` only controls the reveal behaviour, not whether
    letters exist.

Item schema — recursive, and each entry may be EITHER a plain string (shorthand for a leaf with
no letter/children) OR an object, to keep hand-editing terse for simple lists and expressive for
nested ones:
    Item = str | {"label": str, "letter"?: str, "items"?: [Item, ...]}
A physical exam checklist naturally nests: "Peripheries" -> "Hands" -> ["Clubbing", "Palmar
erythema", ...]. Depth is unlimited but keep it to 2-3 levels for the UI to stay legible.

Accuracy note: SIGECAPS is transcribed directly from the user's own Obsidian note. HEADSSS,
SOCRATES, AMPLE, the systems review, CXR approach, and the GINA-style asthma ladder are standard
enough to seed with real content. The user's personal variants (BINDS, ATHLETICS, SMOCC, SSSSS,
WWQQAAB) were seeded as skeletons (name + blank letters) rather than guessed content, since a
wrong mnemonic expansion silently memorized would be worse than an empty one — see
checklists/*.json to fill these in directly.
"""
import json
import logging

from app.config import CHECKLISTS_DIR
from app.db import all_checklists, get_conn, upsert_checklist

logger = logging.getLogger("osce.checklist_helper")

REQUIRED_FIELDS = ["id", "name", "type", "trigger_keywords", "items"]


def checklist_file_path(checklist_id: str):
    return CHECKLISTS_DIR / f"{checklist_id}.json"


def write_checklist_file(checklist: dict):
    CHECKLISTS_DIR.mkdir(parents=True, exist_ok=True)
    persisted = {k: checklist[k] for k in REQUIRED_FIELDS}
    checklist_file_path(checklist["id"]).write_text(
        json.dumps(persisted, indent=2, ensure_ascii=False) + "\n"
    )


def delete_checklist_file(checklist_id: str):
    path = checklist_file_path(checklist_id)
    if path.exists():
        path.unlink()


def load_checklists_from_disk() -> int:
    """Reads every checklists/*.json file into the DB, and removes any DB row whose id no
    longer has a file — unlike cases/ (which also has live-generated, non-file-backed rows),
    checklists are meant to be entirely file-backed, so disk is authoritative both ways."""
    CHECKLISTS_DIR.mkdir(parents=True, exist_ok=True)
    disk_ids = set()
    count = 0

    with get_conn() as conn:
        for path in sorted(CHECKLISTS_DIR.glob("*.json")):
            try:
                checklist = json.loads(path.read_text())
            except json.JSONDecodeError as e:
                logger.error("Skipping %s: invalid JSON (%s)", path.name, e)
                continue
            missing = [f for f in REQUIRED_FIELDS if f not in checklist]
            if missing:
                logger.error("Skipping %s: missing field(s) %s", path.name, missing)
                continue
            if checklist["type"] not in ("mnemonic", "structured"):
                logger.error("Skipping %s: type must be 'mnemonic' or 'structured'", path.name)
                continue
            upsert_checklist(checklist)
            disk_ids.add(checklist["id"])
            count += 1

        existing_ids = {r["id"] for r in conn.execute("SELECT id FROM checklist_library")}
        for stale_id in existing_ids - disk_ids:
            conn.execute("DELETE FROM checklist_library WHERE id = ?", (stale_id,))

    logger.info("Loaded %d checklist(s) from %s", count, CHECKLISTS_DIR)
    return count


def _keywords(text: str) -> set[str]:
    import re
    return set(re.findall(r"[a-z]{3,}", text.lower()))


def relevant_checklists(case: dict) -> list[dict]:
    """The DISTILLED set for the Checklist Helper tab — only checklists genuinely matched to this
    case, not the whole library dimmed. Showing the whole library (even dimmed) meant every
    checklist's items were live-ticked against the transcript regardless of relevance, so an
    unrelated checklist (e.g. an abdominal exam mnemonic during an AFib counselling station)
    could rack up bogus ticks from incidental word overlap — see the "wrong items ticking" bug
    report. The full library is still separately browsable via GET /api/checklists.

    Primary signal: `case["checklist_refs"]`, computed once at generation time by
    app/checklist_match.py's LLM matching call (see that module's docstring) — this is what
    "pre-selected with the generation of the case" means. Each matched checklist is returned
    with a `relevant_labels` list attached (top-level letters/labels flagged as specifically
    pertinent; empty means the whole checklist applies evenly).

    Falls back to keyword-trigger overlap (the original approach), distilled to only
    positive-overlap matches, for legacy cases generated before checklist_refs existed or where
    the match call failed and left it empty.
    """
    refs = case.get("checklist_refs") or []
    if refs:
        labels_by_id = {r["id"]: r.get("relevant_labels", []) for r in refs}
        library = {cl["id"]: cl for cl in all_checklists()}
        matched = []
        for ref in refs:
            cl = library.get(ref["id"])
            if cl is None:
                continue
            matched.append({**cl, "relevant_labels": labels_by_id.get(cl["id"], [])})
        return matched

    query_text = " ".join([
        case.get("domain", ""),
        case.get("door_stem", ""),
        " ".join(item.get("item", "") for sec in case.get("checklist", []) for item in sec.get("items", [])),
    ])
    query_words = _keywords(query_text)

    scored = []
    for cl in all_checklists():
        trigger_words = set()
        for kw in cl["trigger_keywords"]:
            trigger_words |= _keywords(kw)
        overlap = len(query_words & trigger_words)
        scored.append((overlap, {**cl, "relevant_labels": []}))

    scored.sort(key=lambda pair: pair[0], reverse=True)
    return [cl for overlap, cl in scored if overlap > 0]
