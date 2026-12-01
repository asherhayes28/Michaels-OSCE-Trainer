"""
Grilling: a third drill track of quick-fire OSCE "examiner grilling" questions — the assumed
knowledge an examiner probes once the routine is done ("What are the complications of
clozapine?", "First-line management of Ramsay Hunt?"). Medication-heavy by design.

The bank lives in grilling/*.json (one file per topic group, reviewable and hand-editable like
checklists/*.json) and is written offline by pipeline/build_grilling.py: the candidate's own
ATHLETICS drug-counselling flashcards from their vault, tidied into answer points, plus
generated cards grounded in their vault notes and checked by a second, independent pass.

Cards are served as drill units in the same shape app/drills.py uses, so selection, live
marking, scoring, stats and flagging all work unchanged — plus `source: "grill"`. A flagged card
is retired (it stays in the file; the flag is in drill_flags) until its question is edited by
hand — a flag retires that exact question, so rewording the card brings it back.

Breakouts: the drill screen interleaves short bursts of grilling with checklist drills. A burst
stays inside ONE grilling group, chosen from the group of the drill that triggered it
(BREAKOUT_GROUPS) — so psychiatry questions follow SIGECAPS, never ECG interpretation.
"""
import json
import logging
import random

from app.config import BASE_DIR
from app.db import flagged_questions
from app.drills import _slug, auto_letter

logger = logging.getLogger("osce.grilling")

GRILL_DIR = BASE_DIR / "grilling"
# Rx rapid-fire (pipeline/build_rapidfire.py): one-line first-line-management cards in the same
# shape, served as their own drill source with "r:" unit ids.
RAPID_DIR = BASE_DIR / "rapidfire"
COND_DIR = BASE_DIR / "conditions"  # 📚 Conditions (pipeline/build_conditions.py)
ABX_DIR = BASE_DIR / "antibiotics"  # 🦠 Antibiotics scenarios (pipeline/build_antibiotics.py)
IMG_CARD_DIR = BASE_DIR / "image_cards"  # 👶/🤰 image cards (pipeline/build_image_cards.py)
BANK_DIRS = {"grill": GRILL_DIR, "rapid": RAPID_DIR, "cond": COND_DIR, "abx": ABX_DIR, "img": IMG_CARD_DIR}  # editable

# Which grilling groups a checklist drill's group can break out into. A burst picks ONE of them
# and stays there. Groups not listed (station-extra groups like "Surgery") break out into
# themselves.
BREAKOUT_GROUPS = {
    "History frameworks": ["Acute care & emergencies", "Medicine", "Surgery", "Primary care & prevention"],
    "Psychiatry": ["Psychiatry"],
    "Paediatrics & adolescents": ["Paediatrics & adolescents"],
    "Women's health": ["Women's health"],
    "Communication & counselling": ["Communication & counselling"],
    "Cardiorespiratory": ["Cardiorespiratory"],
    "Abdominal & endocrine": ["Abdominal & endocrine", "Surgery"],
    "Neurology": ["Neurology"],
    "Musculoskeletal": ["Musculoskeletal"],
}

# Relevance multipliers (see app/drill_relevance.py): how often it's grilled, and medications
# up-weighted because they're the candidate's stated weak spot.
YIELD_WEIGHT = {"high": 1.5, "core": 1.0}
MEDICATION_WEIGHT = 1.25


def load_cards(directory=GRILL_DIR) -> list[dict]:
    """Every card in <directory>/*.json, in file order. A malformed file is skipped and logged —
    one bad hand edit shouldn't take the whole track down."""
    cards = []
    if not directory.is_dir():
        return cards
    for path in sorted(directory.glob("*.json")):
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            logger.exception("Skipping unreadable grilling file %s", path.name)
            continue
        for card in data.get("cards", []):
            if card.get("id") and card.get("question") and card.get("items"):
                cards.append(card)
    return cards


def build_grill_units(directory=GRILL_DIR, prefix: str = "g", source: str = "grill",
                      require_checked: bool = False, include_retired: bool = False) -> list[dict]:
    # include_retired: a flag retires its card the moment it's recorded, so the repair (and any
    # lookup by id) must still be able to find it.
    retired = set() if include_retired else flagged_questions(prefix=f"{prefix}:")
    units = []
    for card in load_cards(directory):
        unit_id = f"{prefix}:{card['id']}"
        if (unit_id, card["question"]) in retired:
            continue
        if require_checked and not (card.get("source_checked") or card.get("reviewed")):
            continue
        items = [{
            "short": it["short"],
            "detail": it.get("detail", ""),
            "full": it["short"] + (f" — {it['detail']}" if it.get("detail") else ""),
            "letter": auto_letter(it["short"]),
            "sub": [],
            "accept": it.get("accept", []),  # other phrasings that name it (see the tidy pass)
            # Rx: equally first-line alternative drugs, each [{name, accept, dose}] — the marker
            # reports which one you named, and the board and dose question follow it.
            "alternatives": it.get("alternatives") or [],
        } for it in card["items"]]
        # Rx rapid-fire: each drug with a checked dose gets a linked second answer, asked once the
        # drug is named (pipeline/build_rapidfire.py: extract_doses). Marked like any item.
        for i, it in enumerate(card["items"]):
            dose = it.get("dose") if source in ("rapid", "abx") else None
            if dose and dose.get("text"):
                items.append({
                    "short": dose["text"],
                    "detail": f"Dose of {it['short']}",
                    "full": f"Dose of {it['short']}: {dose['text']}",
                    "letter": "℞",  # a hint letter from the dose would give the number away
                    "sub": [],
                    "accept": dose.get("accept", []),
                    "dose_of": i,
                    # The regimen to mark instead when you chose an alternative (None: no checked
                    # dose for it, so the dose is waived rather than marked against the wrong drug).
                    "alt_doses": [(a.get("dose") or {}).get("text") for a in it.get("alternatives") or []],
                })
        units.append({
            "unit_id": unit_id,
            # The cluster (one drug or condition) plays the checklist's role: consecutive cards
            # from the same cluster get the sampler's same-checklist bonus.
            "checklist_id": f"{source}:{_slug(card['cluster'])}",
            "checklist_name": card["cluster"],
            "checklist_type": "grill",
            "group": card["group"],
            "path": [],
            "title": f"{card['cluster']} — {card['question']}",
            "is_root": False,
            "acronym": None,
            "items": items,
            "source": source,
            "questions": [card["question"]],
            "cluster": card["cluster"],
            "kind": card.get("kind", "condition"),
            "yield": card.get("yield", "core"),
            "explanation": card.get("explanation", ""),
            "provenance": card.get("provenance", "generated"),
            "reviewed": bool(card.get("reviewed")),
            # Rx list cards (pipeline/build_rx_extras.py): "athletics" (one per letter) or
            # "reverse" (a drug's indications); None for first-line cards.
            "format": card.get("format"),
            "letter": card.get("letter"),
            # Rapid-fire: the web citations the source check verified ([{url, title, quote}]).
            "sources": [x for x in card.get("sources", []) if isinstance(x, dict) and x.get("url")],
            "user_edited": bool(card.get("user_edited")),
            "image": card.get("image"),  # image cards: {file, credit, finding}
            "tab": card.get("tab"),
        })
    return units


def build_rapid_units(include_retired: bool = False) -> list[dict]:
    # Only cards a web source check confirmed (pipeline/build_rapidfire.py), or that you reviewed.
    return build_grill_units(RAPID_DIR, prefix="r", source="rapid", require_checked=True,
                             include_retired=include_retired)


def build_cond_units(include_retired: bool = False) -> list[dict]:
    # Four cards per tracker condition (format: presentation / ddx / ix / mx), all source-checked.
    return build_grill_units(COND_DIR, prefix="c", source="cond", require_checked=True,
                             include_retired=include_retired)


def build_abx_units(include_retired: bool = False) -> list[dict]:
    # Scenario cards: drug(s) then dose, like Rx rapid-fire. Only source-checked (or your edits).
    return build_grill_units(ABX_DIR, prefix="a", source="abx", require_checked=True,
                             include_retired=include_retired)


def build_image_units(include_retired: bool = False) -> list[dict]:
    # A stem, a clinical image under it, then diagnosis → differential → investigation → management.
    return build_grill_units(IMG_CARD_DIR, prefix="i", source="img", require_checked=True,
                             include_retired=include_retired)


def relevance(unit: dict) -> float:
    w = YIELD_WEIGHT.get(unit.get("yield"), 1.0)
    if unit.get("kind") == "medication":
        w *= MEDICATION_WEIGHT
    return w


def group_counts(units: list[dict] | None = None) -> dict[str, int]:
    out: dict[str, int] = {}
    for u in units if units is not None else build_grill_units():
        out[u["group"]] = out.get(u["group"], 0) + 1
    return out


def breakout_group(from_group: str, units: list[dict], weight) -> str | None:
    """The grilling group a burst triggered by a `from_group` drill should use — one of its
    BREAKOUT_GROUPS that has cards, weighted by the mean sampling weight of their cards (so the
    weaker, higher-yield group wins more often). None if there's nothing to break out into."""
    candidates = BREAKOUT_GROUPS.get(from_group, [from_group])
    by_group: dict[str, list[dict]] = {}
    for u in units:
        if u["group"] in candidates:
            by_group.setdefault(u["group"], []).append(u)
    if not by_group:
        return None
    groups = list(by_group)
    weights = [sum(weight(u) for u in by_group[g]) / len(by_group[g]) for g in groups]
    return random.choices(groups, weights=weights, k=1)[0]
