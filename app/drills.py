"""
Checklist drills: a standalone recall-training mode, separate from the station scenarios, built
entirely from the Checklist Helper library (checklists/*.json) so it never drifts from what the
candidate actually uses mid-station.

A DRILL UNIT is any node in a checklist's item tree with >= MIN_UNIT_ITEMS direct children:
  - a checklist's root: a whole mnemonic (SIGECAPS, SMOCC) or a structured approach's outline
    (the top-level steps of the abdominal exam);
  - an inner section: "Abdominal exam -> Abdomen -> Palpation: Light", "SSSSS -> Social".
This keeps every drill to a recallable length — the full 60-item physical exams are drilled as
an outline, then one drill per section, then per sub-section (abdominal exam -> Abdomen ->
Percussion), rather than as one unmanageable list. Two-item sections count: "percussion = bladder
border + shifting dullness" is exactly the kind of small step that gets dropped under pressure.

Each unit gets a short context question ("A 34-year-old presents with two months of low mood —
which mnemonic would you use to screen for major depression, and what does each letter cover?"),
AI-generated once per checklist and cached in drill_prompts, keyed by a hash of the unit's
content so editing a checklist regenerates its questions. A deterministic template stands in if
generation fails, so the drill never blocks on the API.

Sequencing (pick_next_unit): related drills follow each other — units are grouped by topic
(DRILL_GROUPS) and the next drill usually stays in the current group (SSSSS -> SIGECAPS -> MSE)
before moving on. Within the candidate pool, sampling is weighted towards weak units by
recency-weighted accuracy; never-attempted units sit in the middle so new material still surfaces.

Scoring rule: needing a hint counts as a miss — per item. Anything named before the hint was
opened still scores; items named only after seeing the letters, or revealed outright, are misses. A skip shows the answers and counts every item not
yet recalled as missed, so a skipped drill comes back sooner rather than being quietly dodged.

Composite score (composite_score): every offence costs a fraction of one item, out of N items —
a miss 1, a guess (something said that isn't on the checklist) 0.5, or 0.25 if it's clinically
reasonable but just not listed, an item said out of order 0.25 (order-sensitive units only), and
slowness up to 0.2 (complete attempts only). So per incident a miss always outweighs a guess, a
guess an order slip, and an order slip any slowness. The same rules give a mastery band: not yet
(any miss) / shaky (complete, but guesses or order slips) / solid (clean but slow) / fluent.
static/app.js mirrors the formula for the results screen; the server recomputes what it stores.
"""
import hashlib
import json
import logging
import random
import re
import time
from datetime import datetime, timezone
from pathlib import Path

from anthropic import Anthropic

from app import srs
from app.config import ANTHROPIC_API_KEY, GRADING_MODEL, ROLEPLAY_MODEL
from app.db import (
    all_checklists,
    drill_attempt_history,
    get_drill_lessons,
    get_drill_prompts,
    get_item_parts,
    get_setting,
    upsert_drill_prompts,
    upsert_item_parts,
)

logger = logging.getLogger("osce.drills")

DRILL_MODEL = ROLEPLAY_MODEL  # fast/cheap — writing the context questions is simple
# Marking needs real clinical judgement (asterixis = hepatic flap, but capillary refill is NOT
# "distal neurovascular status") — the fast model was inconsistent at it inside run-on spoken
# answers. Only runs at speech pauses, so the extra ~0.5s is affordable.
MARKING_MODEL = GRADING_MODEL

MIN_UNIT_ITEMS = 2
MIN_ACRONYM_ITEMS = 3

# Marksheet bookkeeping rather than anything the candidate recalls and performs — left out of
# item lists as well as never drilled as a section.
EXCLUDED_SECTION_RE = re.compile(r"global rating|assessed domains|overall assessment", re.I)

# Marksheet groupings with no clinical meaning ("Category One" … "Category Four" on the CVS
# sheet): invisible to drills — their sections sit directly in the parent, so the outline drill
# asks for "General inspection, vital signs, hands…", never "Category One, Category Two".
GROUP_NODE_RE = re.compile(r"^(?:category|section|part|group)\s+(?:\d+|[a-z]+)$", re.I)

# Headings that only say HOW a set of tests is done (active vs passive, from the front vs side,
# standing vs lying). A section split this way isn't drilled as those headings ("Active, Passive"
# is no knowledge) — its drill is the tests themselves, listed once.
_MODIFIER_WORDS = {
    "active", "actively", "passive", "passively", "anteriorly", "anterior", "posteriorly",
    "posterior", "laterally", "lateral", "medially", "medial", "standing", "lying", "sitting",
    "supine", "prone", "left", "right",
}
_MODIFIER_FILLER = {"assesses", "assess", "movements", "movement", "the", "on", "in", "inspection",
                    "inspects", "bilateral", "and", "from"}

# Topic clusters for "related drills follow each other". A checklist not listed here (e.g. one
# added later in the UI) falls into "Other" — still drilled, just not sequenced with anything.
DRILL_GROUPS = {
    "History frameworks": ["generalhistoryapproach", "wwqqaab", "systems_review", "ample", "mjthreads", "splatt",
                           "snoop_headache", "tuna_fish"],
    "Psychiatry": ["sssss", "sigecaps", "physicalexam_mse", "digfast", "trauma_ptsd", "worry_warts", "scoff", "cage",
                   "plimpp", "negative_symptoms"],
    "Acute care & emergencies": ["ae_station", "four_hs_ts", "six_ps_ischaemia"],
    "Primary care & prevention": ["abcde_skin"],
    "Paediatrics & adolescents": ["binds", "headsss"],
    "Women's health": ["smocc", "physicalexam_pelvic_cervix_screening", "sexual_history_5ps", "palm_coein",
                       "triple_assessment"],
    "Communication & counselling": ["spikes", "athletics", "bran_consent"],
    "Cardiorespiratory": [
        "physicalexam_cardiovascular", "physicalexam_respiratory", "ecg_approach",
        "cxr_approach", "asthma_ladder",
    ],
    "Abdominal & endocrine": [
        "physicalexam_abdominal", "physicalexam_thyroid", "physicalexam_diabetic_foot",
    ],
    "Neurology": [
        "physicalexam_cranial_nerves", "physicalexam_upper_limb_neuro",
        "physicalexam_lower_limb_neurological",
    ],
    "Musculoskeletal": [
        "physicalexam_hand_msk_screen", "physicalexam_shoulder_elbow",
        "physicalexam_knee_ankle", "physicalexam_vertebral_column_hip",
    ],
}
_GROUP_BY_CHECKLIST = {cid: g for g, ids in DRILL_GROUPS.items() for cid in ids}

# The 📝 History mnemonics tab: the mnemonics you run through while taking a history (not
# communication frameworks like SPIKES/ATHLETICS, and not exam routines).
HISTORY_MNEMONICS = {
    "binds", "headsss", "sigecaps", "sssss", "smocc", "wwqqaab", "ample", "systems_review",
    "digfast", "trauma_ptsd", "worry_warts", "scoff", "cage", "splatt", "mjthreads", "snoop_headache",
    "tuna_fish", "sexual_history_5ps", "plimpp",
}

# 🏁 Final checklists tab: just these mnemonics' whole-list drills, the night before the exam.
FINAL_CHECKLISTS = [
    "sssss", "digfast", "sigecaps", "plimpp", "physicalexam_mse", "negative_symptoms", "trauma_ptsd", "binds",
    "headsss", "smocc", "sexual_history_5ps", "palm_coein", "abcde_skin", "cage", "six_ps_ischaemia", "ample",
    "athletics", "spikes", "bran_consent", "triple_assessment", "four_hs_ts", "ae_station",
]
OTHER_GROUP = "Other"

STAY_IN_GROUP_PROB = 0.75
SAME_CHECKLIST_BONUS = 1.5
UNSEEN_WEIGHT = 1.6
ACCURACY_DECAY = 0.6  # weight of each older attempt relative to the next-newer one
ACCURACY_WINDOW = 8   # attempts considered per unit
# How a topic's size counts when picking the topic: its weight is total unit weight / size**this.
# 1 = mean weight, so every topic gets an equal share whatever its size — the 5 paeds units each
# came up ~5x as often as the 50 MSK ones. 0 = plain total, so every unit's share is just its
# own weight (relevance x weakness).
GROUP_SIZE_EXPONENT = 0.5

# Composite scoring — see the module docstring. Mirrored in static/app.js (drillScore).
MISS_COST = 1.0
GUESS_COST = {"wrong": 0.5, "off_list": 0.25, "elsewhere": 0.0}  # elsewhere: right, wrong section
ORDER_COST = 0.25
MAX_SPEED_COST = 0.2      # reached at 2x the target pace
SPEED_TARGET_S = {"voice": 2.5, "typed": 6.0}  # seconds per item for "fluent"
# Checklists where every section is drilled as its individual tests: in the whole-exam drill each
# section (a cranial nerve) is a compound item whose parts are all the tests under it, so naming
# "facial nerve" alone doesn't tick it; each section's own drill asks for those tests as one flat
# list, and there are no deeper sub-section drills ("VII -> Movements" would just repeat them).
CHILDREN_AS_PARTS = {"physicalexam_cranial_nerves", "ae_station"}

# Order only counts where the sequence is the skill: structured approaches (exam routines, ECG/CXR
# reads, the history structure). Mnemonics, systems review and station extras are free order.
ORDERED_CHECKLIST_TYPES = {"structured"}

# The same, for a checklist's whole-list (root) drill.
ROOT_QUESTION_STYLE = {
    "systems_review": (
        "This is recall of the framework itself, not a plan for one patient: a systems review is "
        "tailored to the presenting problem, and no patient gets every system. Ask plainly which "
        "systems Talley's systems review covers (e.g. \"Which body systems are covered in a "
        "systems review?\"). NEVER set a patient scenario, and never imply all of them would be "
        "asked of one patient."
    ),
}

# Extra question-writing rules for one checklist's SECTION drills, given to both the writer and
# the checker (so the checker doesn't fail what the style asks for). Part of each unit's content
# hash — editing a style regenerates that checklist's questions.
QUESTION_STYLE = {
    "systems_review": (
        "Frame every question as a presenting complaint: \"A <age/sex> presents with <complaint>. "
        "What do you ask in your relevant systems review?\" The complaint must point clearly at "
        "THIS section's system and at no other, so the student can tell which system's review is "
        "wanted — you may name the system or leave it implied when the complaint is unmistakable. "
        "The complaint must NOT be one of the section's items or a synonym of one (no \"abdominal "
        "pain\" or \"diarrhoea\" for GI, no \"burning when passing urine\" for GU): use a reason "
        "for attending that isn't on the list — an abnormal test result, a referral reason, a sign "
        "someone else noticed, a vague worry (e.g. GI: iron-deficiency anaemia on bloods, deranged "
        "LFTs, a positive bowel-screening test; GU: raised PSA, a raised creatinine, a partner "
        "diagnosed with chlamydia). Vary the complaints across the 3 questions."
    ),
}

# Units that come with their own questions and flat items rather than being built from the
# checklist library: station extras and grilling cards. They skip question generation, item
# splitting and the library's "elsewhere" context, and are marked open-ended.
BANK_SOURCES = {"extra", "grill", "rapid", "frame", "cond", "abx", "img"}


def is_bank_unit(unit: dict) -> bool:
    return unit.get("source") in BANK_SOURCES


_client = None


def client() -> Anthropic:
    global _client
    if _client is None:
        _client = Anthropic(api_key=ANTHROPIC_API_KEY)
    return _client


# ---- Building units from the checklist library ----

def _label(node) -> str:
    return node if isinstance(node, str) else (node.get("label") or "")


def _children(node) -> list:
    return [] if isinstance(node, str) else (node.get("items") or [])


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:40] or "x"


def clean_name(name: str) -> str:
    """Strips authoring notes like "(VERIFY/EDIT — draft)" from a checklist name for display."""
    return re.sub(r"\s*\((?:VERIFY|EDIT)[^)]*\)", "", name).strip()


def _split_label(label: str) -> tuple[str, str]:
    """(short, detail): a long descriptive label like "Menstrual History: Establish the LMP..."
    splits into the recallable heading plus its explanation. Only split when the remainder is
    genuinely descriptive — "Palpation: Light" must stay whole, "Light" alone means nothing."""
    m = re.match(r"^(.{2,60}?)\s*(?::|\s-\s|\s—\s)\s*(.+)$", label)
    if m and len(m.group(2)) > 30:
        return m.group(1).strip(), m.group(2).strip()
    return label.strip(), ""


def _leaf_texts(nodes: list) -> list[str]:
    out = []
    for n in nodes:
        out.append(_label(n))
        out.extend(_leaf_texts(_children(n)))
    return [t for t in out if t]


def _leaf_nodes(nodes: list) -> list:
    """Every node with no children under `nodes`, depth-first — the actual tests/steps."""
    out = []
    for n in nodes:
        if not _label(n).strip():
            continue
        kids = _children(n)
        out.extend(_leaf_nodes(kids) if kids else [n])
    return out


def _expand_groups(nodes: list, prefix: list[str] | None = None) -> list[tuple]:
    """[(node, extra unit-id slugs)]: marksheet bookkeeping dropped, GROUP_NODE_RE groupings
    spliced into their parent. The grouping's slug stays in its sections' unit ids, so drill
    history recorded before groupings were made invisible still lines up."""
    out = []
    for n in nodes:
        label = _label(n).strip()
        if label and EXCLUDED_SECTION_RE.search(label):
            continue
        if label and _children(n) and GROUP_NODE_RE.match(label):
            out.extend(_expand_groups(_children(n), [*(prefix or []), _slug(label)]))
        else:
            out.append((n, prefix or []))
    return out


def _is_modifier_split(nodes: list) -> bool:
    """True when a section's entries are all sub-headings that only name a technique variant
    ("Active movements" / "Passive movements"), or whose lists largely repeat each other."""
    labelled = [n for n in nodes if _label(n).strip()]
    if len(labelled) < 2 or not all(_children(n) for n in labelled):
        return False

    def is_modifier(label: str) -> bool:
        words = [w for w in re.findall(r"[a-z]+", label.lower()) if w not in _MODIFIER_FILLER]
        return bool(words) and all(w in _MODIFIER_WORDS for w in words)

    if all(is_modifier(_label(n)) for n in labelled):
        return True
    lists = [{_norm(_label(x)) for x in _leaf_nodes(_children(n))} for n in labelled]
    return any(a and b and len(a & b) / min(len(a), len(b)) >= 0.6
               for i, a in enumerate(lists) for b in lists[i + 1:])


def _dedup_leaves(nodes: list) -> list:
    seen, out = set(), []
    for leaf in _leaf_nodes(nodes):
        key = _norm(_label(leaf))
        if key not in seen:
            seen.add(key)
            out.append(leaf)
    return out


def _letters_are_ordering(nodes: list) -> bool:
    """True when a unit's `letter`s are just step labels (A, B, C… or 1, 2, 3 — like the
    abdominal exam's palpation sub-steps) rather than mnemonic letters; those make useless hint
    tiles, so first letters of the labels are used instead."""
    letters = [str(n["letter"]) for n in nodes if isinstance(n, dict) and n.get("letter")]
    if not letters:
        return False
    if all(l.isdigit() for l in letters):
        return True
    codes = [ord(l.upper()) for l in letters if len(l) == 1 and l.isalpha()]
    return len(codes) == len(letters) and len(codes) >= 2 and all(b - a == 1 for a, b in zip(codes, codes[1:]))


# Leading words that say nothing about WHICH item this is — skipped when picking an automatic
# tile letter, so "Asks patient if there is pain" hints P(ain), not A(sks), and "General
# observations" hints O, the way the hand-set letters in checklists/*.json already do.
_FILLER_LEAD = {
    "asks", "ask", "mentions", "mention", "performs", "perform", "checks", "check", "screens",
    "screen", "explains", "explain", "describes", "describe", "states", "state", "lists", "list",
    "identifies", "identify", "demonstrates", "assesses", "assess", "examines", "examine",
    "obtains", "obtain", "confirms", "confirm", "considers", "consider", "discusses", "discuss",
    "offers", "offer", "arranges", "arrange", "works", "palpates", "palpate", "percusses",
    "auscultates", "inspects", "notes", "comments", "recommends", "recommend", "provides",
    "the", "a", "an", "of", "for", "to", "with", "any", "all", "patient", "patients", "general",
    "appropriate", "adequate", "specific", "relevant", "initial", "routine", "full", "if", "is",
    "there", "and", "on", "in", "about", "whether", "own", "their",
}


def auto_letter(short: str) -> str:
    """Tile letter for an item with no hand-set `letter`, in the same style as the hand-set
    ones: "Palpation: Light" -> "P:L", "Neck and chest" -> "N&C", otherwise the initial of the
    first word that actually identifies the item."""
    words = re.findall(r"[A-Za-z0-9]+", short)
    m = re.match(r"^\s*([A-Za-z]+)\s*:\s*([A-Za-z]+)", short)
    if m:
        return f"{m.group(1)[0].upper()}:{m.group(2)[0].upper()}"
    if 2 <= len(words) <= 4 and re.search(r"\s(?:and|&)\s", short):
        left, right = re.split(r"\s(?:and|&)\s", short, maxsplit=1)
        lw = [w for w in re.findall(r"[A-Za-z0-9]+", left) if w.lower() not in _FILLER_LEAD]
        rw = [w for w in re.findall(r"[A-Za-z0-9]+", right) if w.lower() not in _FILLER_LEAD]
        if lw and rw:
            return f"{lw[0][0].upper()}&{rw[0][0].upper()}"
    for w in words:
        if w.lower() not in _FILLER_LEAD:
            return w[0].upper()
    return words[0][0].upper() if words else "?"


def _dedupe_prefixed(letters: list[str], shorts: list[str]) -> list[str]:
    """Two "Palpation: L…" items would both be "P:L" — extend the clashing ones ("P:Li") so each
    tile is distinguishable. Only for the prefixed style; repeated plain letters are normal in a
    mnemonic (SSSSS, WWQQAAB)."""
    out = list(letters)
    for i, l in enumerate(letters):
        if ":" in l and letters.count(l) > 1:
            m = re.match(r"^\s*[A-Za-z]+\s*:\s*([A-Za-z]+)", shorts[i])
            if m:
                out[i] = l.split(":")[0] + ":" + m.group(1)[:2].capitalize()
    return out


def _tile_letter(node, short: str, use_letter: bool) -> str:
    letter = node.get("letter") if isinstance(node, dict) else None
    if use_letter and letter and len(str(letter)) <= 12:
        return str(letter)
    return auto_letter(short)


def _make_item(node, use_letter: bool) -> dict:
    short, detail = _split_label(_label(node))
    return {
        "short": short,
        "detail": detail,
        "full": _label(node),
        "letter": _tile_letter(node, short, use_letter),
        "sub": _leaf_texts(_children(node)),
    }


def _make_items(nodes: list, use_letters: bool) -> list[dict]:
    items = [_make_item(n, use_letters) for n in nodes if _label(n).strip()]
    auto = [i for i, n in enumerate(n for n in nodes if _label(n).strip())
            if not (use_letters and isinstance(n, dict) and n.get("letter"))]
    deduped = _dedupe_prefixed([it["letter"] for it in items], [it["short"] for it in items])
    for i in auto:  # never second-guess a hand-set letter
        items[i]["letter"] = deduped[i]
    for i, it in enumerate(items):
        it["letter_set"] = i not in auto
    return items


def _acronym(nodes: list) -> str | None:
    """A unit gets an extra "name the mnemonic" item when every top-level item carries a
    single-letter `letter` (SIGECAPS, SMOCC, ABCAPCIJR) — not for systems review's "Resp/CVS"
    tags or cranial nerve numerals, which aren't a word to recall."""
    letters = [n.get("letter") if isinstance(n, dict) else None for n in nodes]
    if len(letters) >= MIN_ACRONYM_ITEMS and all(l and len(l) == 1 and l.isalpha() for l in letters):
        return "".join(letters).upper()
    return None


def build_units(checklists: list[dict] | None = None) -> list[dict]:
    if checklists is None:
        checklists = all_checklists()
    units = []
    for cl in checklists:
        group = _GROUP_BY_CHECKLIST.get(cl["id"], OTHER_GROUP)
        name = clean_name(cl["name"])

        tests_as_parts = cl["id"] in CHILDREN_AS_PARTS

        def visit(raw_nodes, path_labels, path_slugs):
            is_root = not path_labels
            pairs = _expand_groups(raw_nodes)
            nodes = [n for n, _ in pairs]
            flatten = not is_root and (tests_as_parts or _is_modifier_split(nodes))
            if flatten:  # a section's drill = all its tests, flat and listed once
                nodes = _dedup_leaves(nodes)
            # Unfilled skeleton items (a mnemonic with letters but no labels yet, like a fresh
            # ATHLETICS) can't be drilled — there's nothing to recall or mark against.
            if sum(1 for n in nodes if _label(n).strip()) >= MIN_UNIT_ITEMS:
                acronym = _acronym(nodes) if is_root else None
                ordering = _letters_are_ordering(nodes)
                items = _make_items(nodes, not ordering)
                if tests_as_parts and is_root:
                    labelled = [n for n in nodes if _label(n).strip()]
                    for it, n in zip(items, labelled):
                        leaves = [_label(x).strip() for x in _leaf_nodes(_children(n))]
                        if _children(n) and leaves:  # even one test: naming the nerve isn't enough
                            it["heading"], it["parts"] = it["short"], leaves
                units.append({
                    "unit_id": "/".join([cl["id"], *path_slugs]),
                    "checklist_id": cl["id"],
                    "checklist_name": name,
                    "checklist_type": cl["type"],
                    "group": group,
                    "path": path_labels,
                    "title": " → ".join([name, *path_labels]),
                    "is_root": is_root,
                    "acronym": acronym,
                    "ordered": cl["type"] in ORDERED_CHECKLIST_TYPES,
                    "items": items,
                })
            if flatten:
                return
            for n, prefix in pairs:
                kids = _children(n)
                label = _label(n)
                if kids:
                    visit(kids, [*path_labels, label], [*path_slugs, *prefix, _slug(label)])

        visit(cl["items"], [], [])

    # Slug collisions within a checklist (two sections with the same heading at the same depth)
    # would merge their stats — disambiguate rather than silently conflate.
    seen: dict[str, int] = {}
    for u in units:
        n = seen.get(u["unit_id"], 0)
        seen[u["unit_id"]] = n + 1
        if n:
            u["unit_id"] = f"{u['unit_id']}~{n}"
    return units


# ---- Full exams: a whole physical exam, start to finish, as one drill ----
#
# The root drill of an exam checklist only asks for its outline (section names). A full-exam
# drill asks for every step: each section is a compound item whose parts are all its steps (the
# same shape as the cranial nerves' root drill), so tiles show progress per section and credit
# is the fraction of steps named. Served only from the "Full exams" source, never mixed into the
# ordinary sampler. Unit ids are "full:<checklist id>".

FULL_EXAM_PREFIX = "full:"
FULL_SECTION_MAX = 10  # a section with more steps than this is split into its sub-sections
FULL_EXAM_QUESTIONS = [
    "Perform a complete {exam}. Talk me through every step, start to finish.",
    "Take me through a full {exam}, from introduction to conclusion.",
    "You have the whole station for a {exam}. Run it step by step.",
]
# How each exam is named in its questions; a new exam checklist falls back to its cleaned name.
FULL_EXAM_NAMES = {
    "physicalexam_cardiovascular": "cardiovascular examination",
    "physicalexam_respiratory": "respiratory examination",
    "physicalexam_abdominal": "abdominal examination",
    "physicalexam_thyroid": "thyroid examination",
    "physicalexam_diabetic_foot": "diabetic foot examination",
    "physicalexam_cranial_nerves": "cranial nerve examination",
    "physicalexam_upper_limb_neuro": "upper limb neurological examination",
    "physicalexam_lower_limb_neurological": "lower limb neurological examination",
    "physicalexam_hand_msk_screen": "hand examination and GALS screen",
    "physicalexam_shoulder_elbow": "shoulder and elbow examination",
    "physicalexam_knee_ankle": "knee and ankle examination",
    "physicalexam_vertebral_column_hip": "spine and hip examination",
    "physicalexam_pelvic_cervix_screening": "pelvic examination with a cervical screening test",
    "physicalexam_mse": "mental state examination",
}


def is_full_exam_checklist(cl: dict) -> bool:
    return cl["id"].startswith("physicalexam_") and cl.get("type") in ORDERED_CHECKLIST_TYPES


def _labelled_leaves(nodes: list, label: str | None = None) -> list[tuple[str | None, str]]:
    """[(sub-heading or None, step)] under `nodes`, de-duplicated. The sub-heading ("Visual Fields",
    "Extraocular movements") is what a student says out loud, so a full exam keeps it on the step."""
    out, seen = [], set()
    for n, _ in _expand_groups(nodes):
        text = _label(n).strip()
        if not text:
            continue
        if _children(n):
            for lab, leaf in _labelled_leaves(_children(n), text):
                if _norm(leaf) not in seen:
                    seen.add(_norm(leaf))
                    out.append((lab, leaf))
        elif _norm(text) not in seen:
            seen.add(_norm(text))
            out.append((label, text))
    return out


def _full_exam_sections(nodes: list, path: list[str]) -> list[tuple[str, list[str], str | None]]:
    """[(section label, step texts, hand-set tile letter)] in exam order. A section with more than FULL_SECTION_MAX
    steps that has sub-sections becomes one entry per sub-section (its loose steps, like the
    abdomen's positioning and exposure, stay together under the section's own name)."""
    out = []
    for n, _ in _expand_groups(nodes):
        label = _label(n).strip()
        if not label:
            continue
        kids = _children(n)
        here = " → ".join([*path, label])
        letter = n.get("letter") if isinstance(n, dict) and n.get("letter") and len(str(n["letter"])) <= 12 else None
        if not kids:
            out.append((here, [], letter))
            continue
        steps = [(lab, leaf) for lab, leaf in _labelled_leaves(kids)]
        sub_sections = [k for k, _ in _expand_groups(kids) if _label(k).strip() and _children(k)]
        if len(steps) <= FULL_SECTION_MAX or len(sub_sections) < 2 or _is_modifier_split(sub_sections):
            out.append((here, steps, letter))
            continue
        loose: list[str] = []
        for k, _ in _expand_groups(kids):
            if not _label(k).strip():
                continue
            if _children(k):
                if loose:
                    out.append((here, loose, None))
                    loose = []
                out.extend(_full_exam_sections([k], [*path, label]))
            else:
                loose.append((None, _label(k).strip()))
        if loose:
            out.append((here, loose, None))
    return out


def _expand_exam_step(text: str, cache: dict[str, dict]) -> list[str]:
    """A full exam's steps are marked one by one, so a checklist line that bundles several things
    ("Introduces self, obtains consent, performs hand hygiene") must be its separate things, or
    saying any one ticks all of them. Uses the same splits as the section drills (hand overrides
    first, then the cached split), each labelled with its step so repeats like "flexion/extension"
    under wrist and thumb stay distinguishable. Unlike section drills, "Heading: list" lines are
    split too: in a full exam it's the list you have to say."""
    if text in PARTS_OVERRIDES:
        o = PARTS_OVERRIDES[text]
        return [f"{o[0]}: {p}" for p in o[1]] if o else [text]
    entry = cache.get(_item_hash(text))
    if entry and len(entry.get("parts") or []) >= 2:
        return [f"{entry['heading']}: {p}" for p in entry["parts"]]
    return [text]


def _sequential_items(nodes: list, parts_cache: dict) -> list[dict]:
    """A structured checklist's sections as full-exam items: each section is a compound item whose
    parts are all its steps (bundled steps split, sub-headings kept on their steps)."""
    def expand(lab, leaf):
        parts = _expand_exam_step(leaf, parts_cache)
        if not lab:
            return parts
        # Keep the sub-heading unless the step already says it.
        return [p if _norm(lab) in _norm(p) else f"{lab} — {p}" for p in parts]
    sections = [(label, [p for lab, leaf in steps for p in expand(lab, leaf)], letter)
                for label, steps, letter in _full_exam_sections(nodes, [])]
    if sum(len(steps) or 1 for _, steps, _ in sections) < MIN_UNIT_ITEMS:
        return []
    # Step-label letters (A, B, C… / 1, 2, 3) make useless hint tiles — same rule as build_units.
    ordering = _letters_are_ordering([{"letter": l} for _, _, l in sections if l])
    items = []
    for label, steps, letter in sections:
        last = label.split(" → ")[-1]
        hand = letter and not ordering
        it = {"short": label, "detail": "", "full": label,
              "letter": str(letter) if hand else auto_letter(last),
              "sub": steps, "letter_set": bool(hand)}
        if steps:  # naming the section alone earns nothing — the steps are the recall
            it["heading"], it["parts"] = label, steps
        items.append(it)
    deduped = _dedupe_prefixed([it["letter"] for it in items], [it["short"].split(" → ")[-1] for it in items])
    for it, letter in zip(items, deduped):
        if not it["letter_set"]:  # never second-guess a hand-set letter
            it["letter"] = letter
    return items


def build_full_exam_units(checklists: list[dict] | None = None) -> list[dict]:
    if checklists is None:
        checklists = all_checklists()
    parts_cache = get_item_parts()
    units = []
    for cl in checklists:
        if not is_full_exam_checklist(cl):
            continue
        name = clean_name(cl["name"])
        exam = re.sub(r"^Physical Examination\s*[—–-]\s*", "", name)
        items = _sequential_items(cl["items"], parts_cache)
        if not items:
            continue
        exam_name = FULL_EXAM_NAMES.get(cl["id"]) or f"{exam[:1].lower()}{exam[1:]} examination"
        units.append({
            "unit_id": FULL_EXAM_PREFIX + cl["id"],
            "checklist_id": cl["id"],
            "checklist_name": name,
            "checklist_type": cl["type"],
            "group": _GROUP_BY_CHECKLIST.get(cl["id"], OTHER_GROUP),
            "path": [],
            "title": f"Full exam — {exam}",
            "is_root": True,
            "acronym": None,
            "ordered": True,
            "items": items,
            "source": "full",
            "questions": [q.format(exam=exam_name) for q in FULL_EXAM_QUESTIONS],
        })
    return units


# ---- Emergencies: an acute emergency's A–E approach + specific management, run like a full exam ----
#
# emergencies/<key>.json (pipeline/build_emergencies.py): fixed sections Call for help → Airway →
# … → Specific management → Disposition, drilled section by section (the same sequential marking
# as a full exam). Unit ids are "emerg:<key>"; the question is one of the door stems.

EMERG_PREFIX = "emerg:"
EMERG_DIR = Path(__file__).resolve().parent.parent / "emergencies"
SEQUENTIAL_SOURCES = {"full", "emerg"}
# Tile letters: the A–E letters themselves (auto letters gave "C" to both Call for help and Circulation).
EMERG_LETTERS = {"Call for help": "Help", "Catastrophic haemorrhage": "<C>", "Airway": "A", "Breathing": "B",
                 "Circulation": "C", "Disability": "D", "Exposure": "E", "Specific management": "Rx",
                 "Disposition": "Dispo"}


def build_emergency_units() -> list[dict]:
    parts_cache = get_item_parts()
    units = []
    for path in sorted(EMERG_DIR.glob("*.json")):
        try:
            spec = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        items = _sequential_items(spec["items"], parts_cache)
        if not items:
            continue
        for it in items:
            it["letter"] = EMERG_LETTERS.get(it["short"], it["letter"])
        units.append({
            "unit_id": EMERG_PREFIX + spec["key"],
            "checklist_id": spec["id"],
            "checklist_name": spec["name"],
            "checklist_type": "structured",
            "group": spec.get("group") or OTHER_GROUP,
            "path": [],
            "title": f"Emergency — {spec['name']}",
            "is_root": True,
            "acronym": None,
            "ordered": True,
            "items": items,
            "source": "emerg",
            "questions": spec.get("stems") or [f"Assess and manage {spec['name'].lower()} using an A–E approach."],
            "explanation": "\n".join(spec.get("pearls") or []) or None,
            "sources": spec.get("sources") or [],
            "provenance": "guideline",
        })
    return units


def is_full_exam_unit(unit: dict) -> bool:
    """Full exams and emergencies: whole sequential checklists, marked section by section."""
    return unit.get("source") in SEQUENTIAL_SOURCES


def search_units(units: list[dict], query: str, prompts: dict[str, dict] | None = None,
                 limit: int = 40) -> list[dict]:
    """Free-text search over drills — title, questions and the whole answer (items, their
    details, parts, accepted phrasings, explanations). Every query word must appear somewhere.
    Ranked: title hits, then drills whose answer itself contains the words (over an outline drill
    that only has them in a section's nested steps), then the most focused (fewest items)."""
    terms = [t for t in re.findall(r"[a-z0-9]+", query.lower()) if t]
    if not terms:
        return []
    prompts = prompts or {}
    hits = []
    for u in units:
        questions = list(u.get("questions") or (prompts.get(u["unit_id"]) or {}).get("prompts") or [])
        answer, nested = [], []
        for it in u["items"]:
            answer.append(it["full"])
            answer.extend(it.get("parts") or [])
            answer.extend(it.get("accept") or [])
            if it.get("detail"):
                answer.append(it["detail"])
            if not it.get("parts"):
                nested.extend(it.get("sub") or [])
        if u.get("explanation"):
            answer.append(u["explanation"])
        title = u["title"].lower()
        direct = " \n".join([title, *questions, *answer]).lower()
        everything = direct + " \n" + " \n".join(nested).lower()
        if not all(t in everything for t in terms):
            continue
        in_title = sum(t in title for t in terms)
        is_direct = all(t in direct for t in terms)
        # The answer lines that contain a query word — shown as the match context.
        matched = [line for line in answer + nested if any(t in line.lower() for t in terms)]
        question = next((q for q in questions if any(t in q.lower() for t in terms)), None)
        hits.append(((-in_title, not is_direct, len(u["items"])), u, matched[:4], question))
    hits.sort(key=lambda h: h[0])
    return [{"unit": u, "matched": m, "matched_question": q} for _, u, m, q in hits[:limit]]


def unit_lessons(unit: dict) -> list[str]:
    """Rules distilled from the candidate's flags (app/drill_feedback.py) that apply to this
    unit's questions: its checklist's own, plus the ones meant for every checklist."""
    if is_bank_unit(unit):
        return []
    return get_drill_lessons([f"checklist:{unit['checklist_id']}", "all_checklists"], limit=15)


# A mnemonic's whole-list drill: the recall IS the mnemonic and its letters, so the checker mustn't
# fail "what does each letter stand for?" as abstract.
MNEMONIC_ROOT_STYLE = (
    "This drill is recall of the mnemonic itself, as if jotting it in the 2.5-minute OSCE reading "
    "time. Write the question as the door-stem a student reads before a station — the setting, "
    "who the patient is, the referral reason or working diagnosis, and the task (\"GP referral for "
    "?bipolar disorder: take a focused history\", \"a 6-year-old's first clinic visit\") — WITHOUT "
    "describing any of its items (no symptom, risk or question that's on the list). Then ask which "
    "mnemonic/checklist you'd jot down and what each part stands for. Naming the mnemonic and its "
    "parts is the concrete ask here: don't fail a question for asking for them."
)


def _question_style(unit: dict) -> str | None:
    if is_bank_unit(unit):
        return None
    if unit["is_root"]:
        if unit["checklist_id"] in ROOT_QUESTION_STYLE:
            return ROOT_QUESTION_STYLE[unit["checklist_id"]]
        if unit["acronym"] or unit["checklist_id"] in HISTORY_MNEMONICS or unit["checklist_id"] in FINAL_CHECKLISTS:
            return MNEMONIC_ROOT_STYLE
        return None
    return QUESTION_STYLE.get(unit["checklist_id"])


# Bump to regenerate every cached question when the question-writing rules change.
PROMPT_RULES_VERSION = "5"


def unit_content_hash(unit: dict) -> str:
    payload = PROMPT_RULES_VERSION + "|" + unit["title"] + "|" + "|".join(
        i["full"] + ("[" + ";".join(i["parts"]) + "]" if i.get("parts") else "") for i in unit["items"])
    style = _question_style(unit)
    if style:
        payload += "|" + style
    return hashlib.sha1(payload.encode()).hexdigest()[:16]


# ---- Accuracy + weakness-weighted sequencing ----

def speed_cost(sec_per_item: float | None, mode: str | None) -> float:
    """0 at or under the target pace, rising linearly to MAX_SPEED_COST at twice it. Unknown
    pace (no timings — e.g. every item ticked by hand) costs nothing but can't earn "fluent"."""
    target = SPEED_TARGET_S.get(mode or "", None)
    if sec_per_item is None or target is None:
        return 0.0
    return MAX_SPEED_COST * min(1.0, max(0.0, (sec_per_item - target) / target))


def composite_score(total: int, correct: float, guesses_wrong: int = 0, guesses_off_list: int = 0,
                    out_of_order: int = 0, n_timed_items: int = 0, duration_ms: int | None = None,
                    mode: str | None = None, open_ended: bool = False) -> dict:
    """-> {"score": 0-1, "band": str, "sec_per_item": float | None}. `total`/`correct` include
    the mnemonic's name when there is one; pace is per checklist item (`n_timed_items`).
    `open_ended` (station extras): the answer list is one station's marksheet for a question with
    many valid answers, so sensible content that isn't on it costs nothing — only clinically wrong
    claims do."""
    if open_ended:
        guesses_off_list = 0
    if not total:
        return {"score": 0.0, "band": "not_yet", "sec_per_item": None}
    misses = max(0.0, total - correct)
    complete = misses < 1e-6
    spi = duration_ms / 1000 / n_timed_items if complete and duration_ms is not None and n_timed_items else None
    slow = speed_cost(spi, mode) if complete else 0.0
    lost = (MISS_COST * misses + GUESS_COST["wrong"] * guesses_wrong
            + GUESS_COST["off_list"] * guesses_off_list + ORDER_COST * out_of_order + slow)
    if not complete:
        band = "not_yet"
    elif guesses_wrong or guesses_off_list or out_of_order:
        band = "shaky"
    elif spi is None or slow > 0:
        band = "solid"
    else:
        band = "fluent"
    return {"score": round(max(0.0, (total - lost) / total), 4), "band": band,
            "sec_per_item": None if spi is None else round(spi, 2)}


def _attempt_accuracy(a: dict) -> float:
    if a.get("score") is not None:
        return a["score"]
    if not a["total_items"]:  # attempts from before composite scoring: plain recall
        return 0.0
    return a["correct_items"] / a["total_items"]


def unit_accuracy(attempts: list[dict]) -> float | None:
    """Recency-weighted accuracy over the last ACCURACY_WINDOW attempts (newest first), so a
    unit you've since nailed stops being upsampled quickly, but one lucky run doesn't erase a
    long history of misses either."""
    recent = attempts[:ACCURACY_WINDOW]
    if not recent:
        return None
    weights = [ACCURACY_DECAY ** k for k in range(len(recent))]
    return sum(w * _attempt_accuracy(a) for w, a in zip(weights, recent)) / sum(weights)


def _sampling_weight(acc: float | None) -> float:
    if acc is None:
        return UNSEEN_WEIGHT
    return 0.2 + 2.8 * (1.0 - acc)


def pick_next_unit(units: list[dict], recent_ids: list[str], prev_unit_id: str | None,
                   group_filter: str | None, history: dict[str, list[dict]],
                   priors: dict[str, float] | None = None, all_units: list[dict] | None = None,
                   relevance: dict[str, float] | None = None, tz: str | None = None,
                   exam_date: str | None = None) -> dict | None:
    """Spaced repetition (app/srs.py): due reviews first, most overdue first; never-seen units fed
    in at a daily quota that gets through all of them before the exam; and when nothing's due and
    the quota's met, unseen units still beat reviewing early. Within a bucket, weighted by exam
    relevance (drill_relevance.unit_relevance), with related drills following each other.
    `priors`: starting accuracy for never-drilled units (station extras built from items you
    missed in a graded station) — a weak prior moves an unseen unit up the new-card queue.
    `all_units`: the full set `prev_unit_id` may belong to (it can be from the other track)."""
    pool = [u for u in units if not group_filter or u["group"] == group_filter]
    if not pool:
        return None
    recent = set(recent_ids)
    fresh = [u for u in pool if u["unit_id"] not in recent] or pool
    prev = next((u for u in (all_units or units) if u["unit_id"] == prev_unit_id), None)
    if exam_date is None:
        exam_date = get_setting("drill_exam_date", srs.DEFAULT_EXAM_DATE)
    p = srs.plan(fresh, history, exam_date, tz)

    def rel(u):
        return (relevance or {}).get(u["unit_id"], 1.0)

    def related(u):
        return SAME_CHECKLIST_BONUS if prev is not None and u["checklist_id"] == prev["checklist_id"] else 1.0

    def prior_boost(u):
        pr = (priors or {}).get(u["unit_id"])
        return 1.0 if pr is None else 2.0 - pr

    remaining_new = max(0, p["new_quota"] - p["new_today"])
    if p["due"] and p["new"] and remaining_new:
        use = "new" if random.random() < remaining_new / (remaining_new + len(p["due"])) else "due"
    elif p["due"]:
        use = "due"
    elif p["new"]:
        use = "new"  # nothing due: an unseen card beats reviewing one early
    else:
        use = "later"

    if use == "new":
        cands = [(u, rel(u) * prior_boost(u) * related(u)) for u in p["new"]]
    elif use == "due":
        cands = [(u, rel(u) * (1 + min(ratio, 3.0)) * (1 + 0.3 * st["lapses"]) * related(u))
                 for u, st, ratio in p["due"]]
    else:
        now = datetime.now(timezone.utc)
        cands = [(u, rel(u) * related(u) / (1 + (st["due"] - now).total_seconds() / 86400))
                 for u, st in p["later"]]
    if prev is not None and not group_filter and random.random() < STAY_IN_GROUP_PROB:
        same = [c for c in cands if c[0]["group"] == prev["group"]]
        if same:
            cands = same
    return random.choices([u for u, _ in cands], weights=[max(w, 1e-6) for _, w in cands], k=1)[0]


def stats_summary(units: list[dict] | None = None) -> dict:
    units = units if units is not None else build_units()
    history = drill_attempt_history()
    rows = []
    for u in units:
        attempts = history.get(u["unit_id"], [])
        acc = unit_accuracy(attempts)
        rows.append({
            "unit_id": u["unit_id"],
            "title": u["title"],
            "group": u["group"],
            "source": u.get("source", "core"),
            "attempts": len(attempts),
            "accuracy": None if acc is None else round(100 * acc),
            "band": attempts[0].get("band") if attempts else None,  # latest attempt's
        })
    attempted = [r for r in rows if r["accuracy"] is not None]
    attempted.sort(key=lambda r: (r["accuracy"], -r["attempts"]))
    total_attempts = sum(r["attempts"] for r in rows)
    overall = round(sum(r["accuracy"] for r in attempted) / len(attempted)) if attempted else None
    return {
        "units_total": len(rows),
        "units_attempted": len(attempted),
        "total_attempts": total_attempts,
        "overall_accuracy": overall,
        "weakest": attempted,
        "groups": sorted({u["group"] for u in units}),
    }


# ---- Context questions (AI-generated, cached) ----

PROMPT_TOOL = {
    "name": "submit_drill_questions",
    "description": "Submit context questions for each drill unit.",
    "input_schema": {
        "type": "object",
        "properties": {
            "units": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "unit_id": {"type": "string"},
                        "questions": {"type": "array", "items": {"type": "string"}},
                    },
                    "required": ["unit_id", "questions"],
                },
            }
        },
        "required": ["units"],
    },
}

PROMPT_SYSTEM = """You write quick-fire recall questions for a medical student drilling OSCE
checklists and mnemonics, so they can pull them out under exam pressure.

For each drill unit you're given, write 3 different short questions (1-2 sentences each) that
put the checklist in a brief clinical context and ask the student to recall the full list.

Rules:
- Anchor the question to a concrete moment in the station — who the patient is and what the
  student has just done or is about to do — and ask for what they DO or ASK: the tests,
  manoeuvres, signs, questions. Never ask for "categories", "types", "broad areas", "components"
  or "aspects": the answer list is concrete, so the ask must be too. BAD: "What categories of
  movement does your hand exam cover?" GOOD: "You've finished palpating the hands of a woman with
  rheumatoid arthritis. Which movements do you test?"
- Don't use a word that points at a DIFFERENT section of the same checklist (each unit lists its
  "other sections"). BAD for a movements section, when grip testing is its own section: "...to
  assess hand function, what do you test?" — "function" sends the student to the grip tests.
- Keep it straightforward. A one-line scenario or setting, then the ask. No convoluted vignettes,
  no diagnostic puzzles, no "what might the examiner ask" — the student should know immediately
  which checklist is wanted.
- NEVER give away any part of the answer. Don't state the mnemonic's name/acronym, and don't
  name any item, body region, technique or sign that appears in the item list. BAD: "what signs
  in the hands, face and eyes would you look for?" (names the items), "outline your inspection,
  palpation, percussion and auscultation" (names the items), "how would you assess the liver,
  including its span?" (names an item). GOOD: "Before examining the abdomen itself, what do you
  look for in the peripheries?" (names only the section heading, which is the question).
- Don't set a scenario that presents some of the items and asks for "the others". BAD: "A
  patient reports hearing voices and feeling persecuted — what other positive symptoms would you
  explore?" (gives away hallucinations and delusions). Ask for the whole list every time.
- The ask must cover EVERY item in the list — a complete answer to your question should naturally
  include all of them. Never ask about a subset. When a section mixes different kinds of item
  (things to test + technique + how to report), use an umbrella ask about the whole section.
  BAD for [biceps, triceps, brachioradialis, augments as needed, reports findings as normal/
  hyper/hypo]: "Which upper limb reflexes would you test?" (doesn't ask for augmentation or
  reporting); "What manoeuvre might you use to enhance a response?" (subset, and gives it away).
  GOOD: "A 65-year-old with suspected cervical myelopathy — walk me through how you assess the
  upper limb reflexes, from start to finish."
- Never state how many items there are — the app shows the count.
- Avoid a scenario that is itself one of the items (e.g. don't set a SMOCC question at a cervical
  screening appointment).
- If the unit has an acronym ("name the mnemonic" applies), ask which mnemonic they'd use AND
  what each part covers, e.g. "A 34-year-old reports two months of low mood. Which mnemonic
  would you use to screen for a major depressive episode, and what does each letter stand for?"
- For a whole structured approach (root unit, no acronym), ask for the overall sequence/steps,
  e.g. "You're asked to examine the abdomen of a man with suspected liver disease. Outline the
  main stages of your examination in order."
- For a section within a larger checklist, ALWAYS name the parent context and the section
  heading — the heading is what's being asked, never a give-away, even when it names a technique
  ("abdominal palpation", "speculum examination") and even when that word also appears inside
  the items. Say "speculum", not "the instrument that lets you view the cervix". Never describe the step obliquely ("this very
  first step", "the initial moment of contact"): the student can't tell which step you mean and
  will answer a different one. Make it unambiguous, e.g. "During your abdominal examination, what do you cover on light
  palpation?"
- Vary the scenarios across the 3 questions (different patients/settings), same ask.

Respond by calling `submit_drill_questions` once, covering every unit_id you were given."""


def template_prompt(unit: dict) -> str:
    if is_bank_unit(unit):
        return f"{unit['title']} — list everything you'd cover."
    if unit["is_root"] and unit["acronym"]:
        topic = unit["checklist_name"].split("—", 1)[-1].strip()
        return f"Which mnemonic do you use for: {topic}? Name it and list what each letter covers."
    if unit["is_root"]:
        return f"Outline the steps of: {unit['checklist_name']}."
    return f"{unit['checklist_name']} — list everything you cover under \"{unit['path'][-1]}\"."


_COUNT_WORD_RE = re.compile(r"\b(two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)\b", re.I)


def _prompt_leaks(prompt: str, unit: dict) -> bool:
    """Deterministic backstop for the two leaks the model still occasionally commits despite the
    system prompt: naming the acronym, or stating an item count (often wrongly — "the nine areas
    of SIGECAPS" — and the UI already shows the real count)."""
    if unit["acronym"] and re.search(rf"\b{re.escape(unit['acronym'])}\b", prompt, re.I):
        return True
    return _COUNT_WORD_RE.search(prompt) is not None


VERIFY_TOOL = {
    "name": "submit_question_checks",
    "description": "Report which questions pass.",
    "input_schema": {
        "type": "object",
        "properties": {
            "passing": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Keys (e.g. 'u3.q2') of the questions that pass ALL checks.",
            },
            "failures": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "key": {"type": "string"},
                        "reason": {"type": "string", "description": "Which check failed and why, in one sentence."},
                    },
                    "required": ["key", "reason"],
                },
                "description": "One entry per failing question.",
            },
        },
        "required": ["passing", "failures"],
    },
}

VERIFY_SYSTEM = """You check recall-drill questions against the answer list they're marked
against. For each question, it PASSES only if both hold:
1. Coverage: answer it yourself as a well-prepared student would, then check the list — every
   item must be something that complete answer naturally includes. Fail it if it asks only for a
   subset ("which reflexes would you test?" when the list also has reinforcement and reporting),
   or if the list holds items the question doesn't ask about (a question about "his foot
   symptoms" marked against GI, bladder and vision items).
2. No give-away: the question doesn't name or hint at any item (or the mnemonic), doesn't
   present some items and ask for "the others", and doesn't state an item as a fact of the
   scenario — "reports burning pain and numbness in both feet" gives away the items "burning,
   tingling, numbness" and "bilateral distribution", which the student then won't repeat.
3. Concrete: it's set at a clear moment in the station and asks for things the student does or
   asks (tests, manoeuvres, signs, questions) — not for "categories", "types", "broad areas" or
   "components". Fail anything a student could reasonably answer with abstract labels.
4. Points at the right section: it makes clear which step/section is meant — for a section of
   a larger checklist, by naming it — and nothing in it ("function", "screening", "the very first
   step", "before anything else") would steer a student towards one of the unit's OTHER sections.
   Fail circumlocutions for the section's own name ("the first hands-on step", "this initial
   step", "the instrument that lets you view the cervix") — the heading should simply be named.
Be strict — a failing question is rewritten or dropped. For each failure, say which check failed. Respond by calling `submit_question_checks` once
with the keys of the passing questions."""


def verify_questions(batch: list[dict]) -> tuple[dict[str, list[str]], dict[str, list[tuple[str, str]]]]:
    """batch: [{"id", "items": [str], "questions": [str], "others": [str], "style"?}] ->
    ({id: [questions that pass]}, {id: [(failing question, reason)]}). An independent check on
    generated questions: the writer drifted on WHAT it asked for (a subset, abstract categories,
    another section), so a drill could mark you against items the question never asked about."""
    keyed: dict[str, tuple[str, str]] = {}
    lines = []
    for ui, entry in enumerate(batch):
        lines.append(f"UNIT u{ui}: answer list = " + "; ".join(entry["items"]))
        if entry.get("others"):
            lines.append(f"  other sections: " + "; ".join(entry["others"]))
        if entry.get("style"):
            lines.append("  required question style (a question following it is not a failure "
                         "for doing so): " + entry["style"])
        for lesson in entry.get("lessons") or []:
            lines.append("  RULE learnt from the student's flags (breaking it is a failure): " + lesson)
        for qi, q in enumerate(entry["questions"]):
            key = f"u{ui}.q{qi}"
            keyed[key] = (entry["id"], q)
            lines.append(f"  {key}: {q}")
    passing: dict[str, list[str]] = {e["id"]: [] for e in batch}
    failures: dict[str, list[tuple[str, str]]] = {}
    if not keyed:
        return passing, failures
    resp = client().messages.create(
        model=MARKING_MODEL,
        max_tokens=4000,
        system=VERIFY_SYSTEM,
        tools=[VERIFY_TOOL],
        tool_choice={"type": "tool", "name": "submit_question_checks"},
        messages=[{"role": "user", "content": "\n".join(lines)}],
    )
    for block in resp.content:
        if block.type == "tool_use" and block.name == "submit_question_checks":
            for key in block.input.get("passing", []):
                if key in keyed:
                    uid, q = keyed[key]
                    passing[uid].append(q)
            for f in block.input.get("failures", []):
                if isinstance(f, dict) and f.get("key") in keyed:
                    uid, q = keyed[f["key"]]
                    failures.setdefault(uid, []).append((q, str(f.get("reason", ""))))
    return passing, failures


def _other_sections(unit: dict, all_units: list[dict]) -> list[str]:
    """Sibling sections of the same checklist (same parent) — what a question must not point at."""
    if unit["is_root"]:
        return []
    parent = unit["path"][:-1]
    return [u["path"][-1] for u in all_units
            if u["checklist_id"] == unit["checklist_id"] and not u["is_root"]
            and u["path"][:-1] == parent and u["unit_id"] != unit["unit_id"]]


def _write_questions(units: list[dict], all_units: list[dict],
                     feedback: dict[str, list[tuple[str, str]]] | None = None) -> dict[str, list[str]]:
    """One model call covering `units` -> {unit_id: [questions]} (leaky ones already removed).
    `feedback`: {unit_id: [(rejected question, why)]} from the checker, for a rewrite."""
    lines = []
    for u in units:
        # An item with build-time parts must be answered with its tests, not just its name.
        items = "; ".join(i["short"] + (f" (tests: {', '.join(i['parts'])})" if i.get("parts") else "")
                          for i in u["items"])
        kind = "root (whole checklist)" if u["is_root"] else "section"
        acr = f" | acronym (DO NOT REVEAL): {u['acronym']}" if u["acronym"] else ""
        line = f"- unit_id: {u['unit_id']}\n  {kind}: {u['title']}{acr}\n  items (DO NOT REVEAL): {items}"
        others = _other_sections(u, all_units)
        if others:
            line += "\n  other sections (don't steer towards): " + "; ".join(others)
        style = _question_style(u)
        if style:
            line += "\n  question style (follow this): " + style
        for lesson in unit_lessons(u):
            line += "\n  RULE learnt from the student's flags (follow it): " + lesson
        for q, why in (feedback or {}).get(u["unit_id"], []):
            line += f"\n  REJECTED earlier: \"{q}\" — {why}"
        lines.append(line)
    user_content = "DRILL UNITS:\n" + "\n".join(lines)
    if feedback:
        user_content += "\n\nThese are rewrites: avoid what got each REJECTED question rejected."
    resp = client().messages.create(
        model=MARKING_MODEL,
        max_tokens=6000,
        system=PROMPT_SYSTEM,
        tools=[PROMPT_TOOL],
        tool_choice={"type": "tool", "name": "submit_drill_questions"},
        messages=[{"role": "user", "content": user_content}],
    )
    by_id = {u["unit_id"]: u for u in units}
    out: dict[str, list[str]] = {}
    for block in resp.content:
        if block.type == "tool_use" and block.name == "submit_drill_questions":
            for row in block.input.get("units", []):
                if not isinstance(row, dict) or row.get("unit_id") not in by_id:
                    continue
                unit = by_id[row["unit_id"]]
                questions = [q.strip() for q in row.get("questions", []) if isinstance(q, str) and q.strip()]
                out[unit["unit_id"]] = [q for q in questions if not _prompt_leaks(q, unit)]
    return out


def generate_prompts_for_checklist(units: list[dict], all_units: list[dict] | None = None) -> list[dict]:
    """Write questions for `units` (one call per checklist), have an independent checker test each
    against its answer list, and give units with no passing question one rewrite using the
    checker's reasons — the check runs here, once per unit, not every time a drill is served.
    Returns cache entries; a unit still with no passing question gets none, so it falls back to
    the plain template question rather than a mismatched one."""
    if not units:
        return []
    all_units = all_units or units
    by_id = {u["unit_id"]: u for u in units}

    def check(written: dict[str, list[str]]):
        return verify_questions([
            {"id": uid, "items": [i["full"] for i in by_id[uid]["items"]], "questions": qs,
             "others": _other_sections(by_id[uid], all_units), "style": _question_style(by_id[uid]),
             "lessons": unit_lessons(by_id[uid])}
            for uid, qs in written.items() if qs
        ])

    written = _write_questions(units, all_units)
    passing, failures = check(written)
    retry = {uid: failures.get(uid, []) or [(q, "failed the checks") for q in written.get(uid, [])]
             for uid in by_id if not passing.get(uid)}
    if retry:
        logger.info("Drill questions: rewriting %d unit(s) with checker feedback", len(retry))
        try:
            rewritten = _write_questions([by_id[uid] for uid in retry], all_units, feedback=retry)
            again, _ = check(rewritten)
            for uid, qs in again.items():
                passing[uid] = qs
        except Exception:
            logger.exception("Drill question rewrite failed")
    entries = []
    for uid, u in by_id.items():
        if uid not in passing and not written.get(uid):
            logger.info("Drill questions: no question for %s — using the template", uid)
        entries.append({"unit_id": uid, "content_hash": unit_content_hash(u), "prompts": passing.get(uid, [])})
    return entries


_GENERATION_RETRY_SEC = 600
_generation_failed_at: dict[str, float] = {}


def ensure_prompts(units: list[dict], checklist_ids: set[str] | None = None) -> dict[str, dict]:
    """Generates (and caches) questions for any unit whose cache entry is missing or stale,
    batched per checklist. Restrict to `checklist_ids` to only pay for what's about to be shown."""
    cache = get_drill_prompts()
    stale_by_checklist: dict[str, list[dict]] = {}
    for u in units:
        if checklist_ids is not None and u["checklist_id"] not in checklist_ids:
            continue
        cached = cache.get(u["unit_id"])
        if cached is None or cached["content_hash"] != unit_content_hash(u):
            stale_by_checklist.setdefault(u["checklist_id"], []).append(u)

    for cid, stale in stale_by_checklist.items():
        # A failing checklist falls back to template questions — don't make every drill from it
        # wait on another doomed model call until the cooldown passes.
        if time.monotonic() - _generation_failed_at.get(cid, -_GENERATION_RETRY_SEC) < _GENERATION_RETRY_SEC:
            continue
        try:
            entries = generate_prompts_for_checklist(stale, [u for u in units if u["checklist_id"] == cid])
        except Exception:
            logger.exception("Drill question generation failed for checklist %s", cid)
            _generation_failed_at[cid] = time.monotonic()
            continue
        upsert_drill_prompts(entries)
        for e in entries:
            cache[e["unit_id"]] = {"content_hash": e["content_hash"], "prompts": e["prompts"]}
    return cache


# ---- Compound items -> parts (partial credit) ----
#
# Rubric-derived items often bundle several separately-recallable things into one line ("Assesses
# hip flexion, abduction, adduction, internal rotation, external rotation passively"). Marked as
# one item, naming any one movement either ticks the whole line (too lenient) or nothing (too
# harsh). So each such item is split once, by the model, into a non-revealing heading plus parts;
# each part is marked separately and the item earns the fraction named. Atomic items — including
# "Step name — elaboration" ones like "Axis — normal, left or right deviation", where the step
# name IS the recall target — are left whole. Cached per item text in drill_item_parts.

PARTS_TOOL = {
    "name": "submit_item_parts",
    "description": "For each numbered checklist item, give its parts (or none if atomic).",
    "input_schema": {
        "type": "object",
        "properties": {
            "items": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "n": {"type": "integer"},
                        "heading": {"type": "string", "description": "Short label for the item that does NOT name any of its parts (e.g. 'Passive hip ROM'). For atomic items, the item's own short form."},
                        "parts": {"type": "array", "items": {"type": "string"}, "description": "1-4 word names of each separately-recallable part; empty if atomic."},
                    },
                    "required": ["n", "heading", "parts"],
                },
            }
        },
        "required": ["items"],
    },
}

PARTS_SYSTEM = """You prepare OSCE checklist items for recall drills. Some items bundle several
separately-recallable things into one line; those get split into parts so each can be credited on
its own. Decide for each numbered item:

SPLIT (2-8 parts) when the line itself IS a list of distinct actions, movements, signs, tests or
questions the candidate is expected to name one by one, and there's no standalone step name that
captures them:
  "Assesses hip flexion, abduction, adduction, internal rotation, external rotation passively with
  patient supine" -> heading "Passive hip ROM (supine)", parts [flexion, abduction, adduction,
  internal rotation, external rotation]
  "Inspects for scars, deformity, erythema and swelling" -> heading "Skin and soft tissue
  inspection", parts [scars, deformity, erythema, swelling]

DON'T SPLIT (parts = []) when:
  - it's one concept with qualifiers/technique ("Palpates starting in RIF moving towards RUQ");
  - it starts with a heading followed by what it covers, where naming the heading is the point
    ("Rhythm — regular vs irregular, sinus vs non-sinus"; "Hands - clubbing, palmar erythema";
    "Breathing — lung fields for consolidation, effusion..."; "Peripheries");
  - examples are given with "e.g." or as illustration;
  - the list is of possible FINDINGS, outcomes or classifications rather than things to do
    ("Reports findings as normal, hyper-reflexic or hypo-reflexic"; "present or absent"; "mild,
    moderate or severe"; "comments on presence, symmetry") — reporting the finding is one action;
  - the words are directions, regions, levels or sides of ONE manoeuvre, which a candidate names
    as a single test: "Tests for horizontal and vertical nystagmus" (one test: nystagmus);
    "Percussion of upper and lower lobes posterior chest" (one sweep); "Palpates cervical and
    thoracic spinous processes"; "(L&R)"; "bilaterally". Split by these only when each one is
    genuinely a separate test a marker ticks on its own (anterior vs posterior cruciate — two
    different drawer tests; the five hip movements).

Parts must each name the thing actually examined or done — never drop the main subject of the
line. BAD: "Posterior tibial and dorsalis pedis pulses and comments on presence, symmetry" ->
[presence, symmetry] (loses the pulses). If split at all it's [posterior tibial pulse, dorsalis
pedis pulse]. BAD: "Introduces self; identifies patient name and age" -> [patient name, patient
age] (drops the introduction).

The heading must never name any of the parts (it's shown before they're recalled). Parts are
1-4 words each, in the order written. Respond by calling `submit_item_parts` once, covering every
item number."""


# Bump to re-split every item when the splitting rules change.
PARTS_RULES_VERSION = "2"


def _item_hash(text: str) -> str:
    return hashlib.sha1(f"{PARTS_RULES_VERSION}|{text}".encode()).hexdigest()[:16]


def ensure_parts(units: list[dict], checklist_ids: set[str] | None = None) -> dict[str, dict]:
    """Splits (and caches) any not-yet-seen item texts, one model call per checklist."""
    cache = get_item_parts()
    todo: dict[str, dict[str, str]] = {}
    for u in units:
        if is_bank_unit(u) or (checklist_ids is not None and u["checklist_id"] not in checklist_ids):
            continue
        for it in u["items"]:
            if it.get("parts"):  # split at build time (CHILDREN_AS_PARTS)
                continue
            h = _item_hash(it["full"])
            if h not in cache:
                todo.setdefault(u["checklist_id"], {})[h] = it["full"]
    for cid, texts in todo.items():
        if time.monotonic() - _parts_failed_at.get(cid, -_GENERATION_RETRY_SEC) < _GENERATION_RETRY_SEC:
            continue
        hashes = list(texts)
        try:
            resp = client().messages.create(
                model=MARKING_MODEL,
                max_tokens=6000,
                system=PARTS_SYSTEM,
                tools=[PARTS_TOOL],
                tool_choice={"type": "tool", "name": "submit_item_parts"},
                messages=[{"role": "user", "content": "ITEMS:\n" + "\n".join(f"{i + 1}. {texts[h]}" for i, h in enumerate(hashes))}],
            )
        except Exception:
            logger.exception("Item part-splitting failed for checklist %s", cid)
            _parts_failed_at[cid] = time.monotonic()
            continue
        entries = []
        for block in resp.content:
            if block.type == "tool_use" and block.name == "submit_item_parts":
                for row in block.input.get("items", []):
                    if not isinstance(row, dict) or not isinstance(row.get("n"), int) or not 1 <= row["n"] <= len(hashes):
                        continue
                    parts = [p.strip() for p in row.get("parts", []) if isinstance(p, str) and p.strip()][:8]
                    heading = (row.get("heading") or "").strip()
                    if len(parts) < 2 or not heading or any(p.lower() in heading.lower() for p in parts):
                        parts = []  # atomic — or a heading that would give the parts away
                    entries.append({"text_hash": hashes[row["n"] - 1], "heading": heading, "parts": parts})
        upsert_item_parts(entries)
        for e in entries:
            cache[e["text_hash"]] = {"heading": e["heading"], "parts": e["parts"]}
    return cache


_parts_failed_at: dict[str, float] = {}


# "Rhythm — regular vs irregular…", "Hands - clubbing, palmar erythema", "Eyes - …": a heading
# then what it covers. The heading is itself the recall target (and anything listed after it
# credits it too), so these always stay whole — only lines that are nothing but a list
# ("Assesses hip flexion, abduction, adduction…") get split. Enforced here rather than trusted to
# the splitting model, which was inconsistent about it.
_HEADED_LINE_RE = re.compile(r"^[^:—\-]{1,40}?\s*(?::|\s-\s|\s—\s|—)\s*\S")


# Hand corrections to the model's splits, by exact item text: (heading, parts), or None to keep
# the item whole. Fixed here rather than by re-running the splitter, which is inconsistent enough
# that a full re-split broke as many good splits as it repaired. Mostly directions/regions of one
# test split into "parts" (saying "nystagmus" credited nothing), or a split that dropped the
# subject of the line (the foot pulses became [presence, symmetry]).
PARTS_OVERRIDES: dict[str, tuple[str, list[str]] | None] = {
    # History mnemonics: each letter is one idea; the bracketed examples are reminders, not parts.
    "Thrombosis (coronary or pulmonary)": None,
    "Imaging (mammogram ± ultrasound)": None,
    "Impulsivity / irresponsibility (reckless spending, sex, driving)": None,
    "Activity increased (goal-directed) or psychomotor agitation": None,
    "Past history of STIs and last STI/HIV test": None,
    "Any ongoing conditions (asthma, eczema, epilepsy)?": None,
    "Systemic symptoms or illness (fever, weight loss, cancer, immunosuppression)": None,
    "Neurological symptoms or signs (focal deficit, confusion, reduced consciousness)": None,
    "Pattern change, positional, precipitated by Valsalva, papilloedema, progressive": None,
    "Symptoms before/during the fall (dizziness, palpitations, chest pain, LOC)": None,
    "Re-experiencing (flashbacks, nightmares, intrusive memories)": None,
    "Arousal increased (hypervigilance, startle, poor sleep, irritability)": None,
    "Neurological symptoms (saddle anaesthesia, bladder/bowel change, leg weakness)": None,
    "Tests for horizontal and vertical nystagmus": None,
    "Percussion of upper and lower lobes posterior chest": None,
    "Auscultation of upper and lower lobes posterior chest": None,
    "Palpates cervical and thoracic spinous processes": None,
    "Appropriately assesses tone bilaterally through elbow flexion and extension": None,
    "Assesses tone through pronation and supination": None,
    "Assesses tone through wrist flexion and extension": None,
    # GALS screen: the manoeuvre IS the test — naming it shouldn't need what it's testing too.
    "Performs Hands on head (shoulder abduction/external rotation)": None,
    "Performs Arms out forward and straight (testing supination and pronation)": None,
    "Performs Squat (hip, knee, ankle ROM and lower limb strength)": None,
    "Performs Standing up on toes (calf strength/ankle plantarflexion)": None,
    "Posterior tibial and dorsalis pedis pulses and comments on presence, symmetry":
        ("Foot pulses", ["posterior tibial pulse", "dorsalis pedis pulse"]),
    # Full exams: "the carpal bones" is the step; naming all eight isn't what's marked.
    "Carpals: palpates the region of the 8 carpal bones (scaphoid, lunate, triquetrum, pisiform, hamate, capitate, trapezoid, trapezium)": None,
    "Inspects for scars and swelling/erythema": ("Inspection for scars and swelling", ["scars", "swelling/erythema"]),
    "Introduces self and identifies patient name and age":
        ("Introduction and ID", ["introduces self", "identifies patient (name and age)"]),
    "Introduces self; identifies patient name and age":
        ("Introduction and ID", ["introduces self", "identifies patient (name and age)"]),
    # CVS face: each sign is separately examined and marked — naming "dentition" mustn't tick
    # central cyanosis, the sign that matters most here.
    "Eyes - conjunctival pallor, xanthelasma of lids":
        ("Eyes", ["conjunctival pallor", "xanthelasma"]),
    "Mouth: central cyanosis, dentition, arch of palate":
        ("Mouth", ["central cyanosis", "dentition", "high-arched palate"]),
}


def with_parts(unit: dict, cache: dict[str, dict] | None = None) -> dict:
    """Copy of `unit` whose compound items carry `heading` + `parts`."""
    if is_bank_unit(unit):
        return unit
    cache = cache if cache is not None else get_item_parts()
    items = []
    for it in unit["items"]:
        if it.get("parts"):  # split at build time (CHILDREN_AS_PARTS)
            items.append(it)
            continue
        overridden = it["full"] in PARTS_OVERRIDES
        if overridden:
            override = PARTS_OVERRIDES[it["full"]]
            entry = {"heading": override[0], "parts": override[1]} if override else None
        else:
            entry = cache.get(_item_hash(it["full"]))
        # A hand override wins even over the "Heading: …" rule below — it's a deliberate call.
        if entry and len(entry["parts"]) >= 2 and (overridden or not _HEADED_LINE_RE.match(it["full"])):
            it = {**it, "heading": entry["heading"], "parts": entry["parts"]}
            if not it.get("letter_set"):
                it["letter"] = auto_letter(entry["heading"])
        items.append(it)
    return {**unit, "items": items}


_KEYTERM_SPLIT_RE = re.compile(r"\s*(?:/|,|;|\(|\)|&|\+|—|\s-\s|\band\b|\bvs\b)\s*", re.I)
# Everyday words aren't worth biasing towards — and biasing towards them makes the recogniser
# more likely to "hear" an answer word in something that only sounds similar.
_GENERIC_KEYTERM_WORDS = {
    "compare", "typical", "sites", "signs", "status", "joint", "joints", "distal", "review",
    "history", "symptoms", "symptom", "examination", "assessment", "inspection", "findings",
    "normal", "general", "specific", "explain", "explains", "discuss", "offer", "refer", "plan",
    "risk", "risks", "factors", "before", "after", "during", "including", "concerns", "explore",
    "screen", "screens", "check", "checks", "ensure", "consider", "relevant", "appropriate",
    "systematically", "bilaterally", "patient", "regions", "assessed", "mentions", "describes",
    "other", "level", "change", "changes", "impact", "using", "within", "differentiate",
}
MAX_KEYTERMS = 50       # ElevenLabs realtime STT limits
MAX_KEYTERM_LEN = 20


_WORD_DF: dict[str, int] | None = None


def _word_df() -> dict[str, int]:
    """How many checklist lines across the whole library each word appears in. Rare words
    ("Snellen", "pterygoid", "Rinne") are what speech recognition gets wrong and what a keyterm
    fixes; words in every other line ("tests", "assesses", "right") waste the 50-term budget."""
    global _WORD_DF
    if _WORD_DF is None:
        df: dict[str, int] = {}
        for cl in all_checklists():
            for leaf in _leaf_texts(cl["items"]):
                for w in set(re.findall(r"[a-z][a-z'-]{2,}", leaf.lower())):
                    df[w] = df.get(w, 0) + 1
        _WORD_DF = df
    return _WORD_DF


def keyterms_for(unit: dict) -> list[str]:
    """Vocabulary to bias speech-to-text towards for this drill — the item headings themselves
    (split into phrases short enough for the realtime API) plus the mnemonic. Biasing towards
    exactly the words the candidate is about to say is what turns "industrial history" back into
    "menstrual history" and "smock" into "SMOCC"."""
    terms: list[str] = []
    if unit["acronym"]:
        terms.append(unit["acronym"])
    for item in unit["items"]:
        for phrase in [*_KEYTERM_SPLIT_RE.split(item["short"]), *item.get("parts", [])]:
            phrase = re.sub(r"^(?:[IVX]+|\d+)\.?\s+", "", phrase.strip(" .:'\""))  # "VI. Oculomotor"
            if len(phrase) < 3 or not re.search(r"[A-Za-z]{3,}", phrase) or re.fullmatch(r"[IVX]+", phrase):
                continue
            if len(phrase) <= MAX_KEYTERM_LEN:
                terms.append(phrase)
            else:  # too long for one term — keep only its distinctive words
                terms += [w for w in re.findall(r"[A-Za-z][A-Za-z'-]{4,}", phrase)
                          if w.lower() not in _STOPWORDS and w.lower() not in _GENERIC_KEYTERM_WORDS]
    seen, out = set(), []
    for t in terms:
        if t.lower() not in seen and len(t) <= MAX_KEYTERM_LEN:
            seen.add(t.lower())
            out.append(t)
    if len(out) <= MAX_KEYTERMS:
        return out
    # Over budget (full exams, long sections): keep the most distinctive terms, in drill order.
    df = _word_df()
    def rarity(term: str) -> int:
        words = re.findall(r"[a-z][a-z'-]{2,}", term.lower())
        return min((df.get(w, 0) for w in words), default=0)
    keep = set(sorted(range(len(out)), key=lambda k: (rarity(out[k]), k))[:MAX_KEYTERMS])
    return [t for k, t in enumerate(out) if k in keep]


def stt_context(unit: dict) -> str:
    """Context for speech recognition's first audio chunk (the realtime API's previous_text):
    what the drill is about, so ambiguous sounds resolve to the clinical word."""
    scope = drill_scope(unit) or unit.get("title", "")
    return f"OSCE recall drill. {scope}. Medical terms likely."[:300]


def checklist_context(unit: dict, limit: int = 200) -> list[tuple[str, str]]:
    """[(section, item)] for everything in the unit's checklist OUTSIDE the unit — so a guess that
    is really content from another section ("pincer grip" in the movements drill, when grip is
    under Special tests) is recognised as right-but-elsewhere rather than penalised."""
    if is_bank_unit(unit) or unit["is_root"]:
        return []
    cl = next((c for c in all_checklists() if c["id"] == unit["checklist_id"]), None)
    if cl is None:
        return []
    inside = unit["path"]
    out: list[tuple[str, str]] = []

    def walk(nodes, path):
        for n, _ in _expand_groups(nodes):
            label = _label(n).strip()
            if not label:
                continue
            here = [*path, label]
            if here[:len(inside)] == inside:
                continue
            if _children(n):
                walk(_children(n), here)
            else:
                out.append((" → ".join(path) or unit["checklist_name"], label))

    walk(cl["items"], [])
    return out[:limit]


def recall_targets(unit: dict) -> int:
    """How many separate things the drill asks for — a compound item counts each part. Pace
    (seconds per item) is normalised by this, so a nerve with five tests isn't "slow" for
    taking longer than one with a single test."""
    return sum(len(it["parts"]) if it.get("parts") else 1 for it in unit["items"])


def drill_scope(unit: dict) -> str:
    """Which checklist/section is being asked, shown on the card above the question — so the
    question's wording can never leave you answering a different step. The mnemonic's own name is
    left out (it's one of the things being recalled)."""
    if unit.get("source") == "img":
        return "Image"  # the cluster is the diagnosis
    if unit.get("source") == "cond" and unit.get("format") == "ddx":
        return "Differential diagnosis"  # the stem's condition is the first answer — don't name it
    if unit.get("source") in ("grill", "rapid", "frame", "cond", "abx"):
        return unit["cluster"]
    if unit.get("source") == "extra":
        return unit["title"]
    if is_full_exam_unit(unit):  # without a trailing mnemonic (MSE's ABCAPCIJR) — that's a hint
        return re.sub(r"\s*[—–-]\s*[A-Z]{4,}$", "", unit["title"])
    name = re.sub(r"^Physical Examination\s*[—–-]\s*", "", unit["checklist_name"])
    if unit["acronym"]:
        name = re.sub(rf"\b{re.escape(unit['acronym'])}\b\s*[—–-]?\s*", "", name, flags=re.I).strip(" —–-") or "Mnemonic"
        name = name[:1].upper() + name[1:]
    return " → ".join([name, *unit["path"]])


def drill_payload(unit: dict, cache: dict[str, dict]) -> dict:
    cached = cache.get(unit["unit_id"])
    if is_bank_unit(unit) or is_full_exam_unit(unit):  # these come with their own questions
        prompts = unit.get("questions") or []
    else:
        prompts = cached["prompts"] if cached and cached["content_hash"] == unit_content_hash(unit) else []
    prompt = random.choice(prompts) if prompts else template_prompt(unit)
    return {
        "unit_id": unit["unit_id"],
        "checklist_id": unit["checklist_id"],
        "group": unit["group"],
        "title": unit["title"],
        "prompt": prompt,
        "scope": drill_scope(unit),
        "acronym": unit["acronym"],
        "items": unit["items"],
        "keyterms": keyterms_for(unit),
        "stt_context": stt_context(unit),
        # Full exams change recognition vocabulary per section (each section gets the whole
        # 50-term budget, plus the next section's name so you can open it).
        "section_keyterms": ([keyterms_for({"items": [it] + unit["items"][k + 1:k + 2], "acronym": None})
                              for k, it in enumerate(unit["items"])] if is_full_exam_unit(unit) else None),
        "source": unit.get("source", "core"),
        "case_label": unit.get("case_label"),
        "explanation": unit.get("explanation"),
        "provenance": unit.get("provenance"),
        "reviewed": unit.get("reviewed"),
        "sources": unit.get("sources") or [],
        "user_edited": bool(unit.get("user_edited")),
        # Bank cards stored in an editable file (✏️ on the answer screen: PUT /api/drills/card).
        "editable": unit.get("source") in ("grill", "rapid", "cond", "abx", "img"),
        # Shown under the stem; served under a hash so the URL never names the condition.
        "image": ({"url": f"drill-images/{unit['image']['file']}", "credit": unit["image"].get("credit") or {}}
                  if unit.get("image") else None),
        "format": unit.get("format"),
        "letter": unit.get("letter"),
        "ordered": bool(unit.get("ordered")),
        "scoring": {
            "miss": MISS_COST, "order": ORDER_COST,
            "max_speed": MAX_SPEED_COST, "speed_target_s": SPEED_TARGET_S,
            # Extras, grilling and full exams: off-list content is "also reasonable", not a guess
            # (composite_score). In a whole-exam recital, extra sensible signs (Heberden's nodes in
            # a hand exam) cost nothing; only clinically wrong claims do.
            "open_ended": is_bank_unit(unit) or is_full_exam_unit(unit),
            "guess": {**GUESS_COST, "off_list": 0.0} if (is_bank_unit(unit) or is_full_exam_unit(unit)) else GUESS_COST,
        },
    }


# ---- Marking free-text recall ----

GRADE_TOOL = {
    "name": "submit_recalled_items",
    "description": "Report which checklist items the student's answer recalled, with evidence.",
    "input_schema": {
        "type": "object",
        "properties": {
            "matches": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "item": {"type": "integer", "description": "The checklist item number."},
                        "part": {"type": "string", "description": "For items listed with lettered parts: the part letter named (one entry per part). Omit for items without parts."},
                        "quote": {"type": "string", "description": "The exact words from the student's answer that name (or, for 'implied', entail) this item/part, copied verbatim."},
                        "strength": {"type": "string", "enum": ["named", "implied"], "description": "'named' (full credit) unless the answer only entails the item without stating it — see IMPLIED. Parts are always 'named'."},
                    },
                    "required": ["item", "quote", "strength"],
                },
                "description": "One entry per credited item. Leave an item out if no words in the answer name or entail it.",
            },
            "extras": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "quote": {"type": "string", "description": "The exact words from the student's answer, copied verbatim."},
                        "kind": {"type": "string", "enum": ["off_list", "wrong", "elsewhere"]},
                        "where": {"type": "string", "description": "Required for kind 'elsewhere': the OTHER SECTION it belongs to, copied as listed."},
                    },
                    "required": ["quote", "kind"],
                },
                "description": "Things the student offered as part of the list that name NO checklist item. Empty if none.",
            },
        },
        "required": ["matches", "extras"],
    },
}

GRADE_SYSTEM = """You mark a medical student's free-recall answer against a numbered OSCE
checklist. They said or typed, from memory and under time pressure, everything they could recall.

Credit an item ONLY when the answer actually names it:
- its heading/short form, or a genuine synonym or standard abbreviation of it ("LMP, cycle" for
  "Menstrual History"; "CRT" for "capillary refill"); or
- one of the specific things written in that item's own text (if the item reads "Hands —
  clubbing, palmar erythema", saying "clubbing" credits it).
The descriptive detail is not required, and ordering, shorthand and misspellings don't matter.

Do NOT credit by inference or association. Naming a sign, test or component that is merely
related to an item, or would fall under it, but is not written in its text, does not credit it:
"capillary refill" does NOT credit "Distal neurovascular status"; "pulse" does NOT credit
"Compare to contralateral joint". Vague catch-alls ("examine everything", "ask about history")
credit nothing. When in doubt, don't credit — the student can override a missed tick, but a false
tick teaches them something they didn't recall.

IMPLIED (half credit, strength "implied"): the answer doesn't state the item, but states something
that by definition ENTAILS it, so the student evidently knows it and just didn't say it. The test:
could a student who said those words be wrong about the item? If not, it's implied. "Complete AV
dissociation" implies "variable PR interval" (dissociation means the PR never repeats); "PR
prolongs until a beat drops" implies "dropped QRS". It is NOT implied when the answer is merely
related, plausible, in the same area, or a cause or consequence that doesn't follow necessarily —
those are misses. Quote the words that entail it — the same words may name one item AND imply
others (one concept can carry several points). Never mark something implied when it is named.

The MARKING MODE line says what kind of list this is:
- "knowledge" (an examiner's question with its answer points): credit the MEANING of the point
  itself. Text in [explanation, not creditable: …] says why the point matters (the diagnosis it
  suggests, the reason it's done): naming that explanation does NOT credit the point. Asking
  about "cataracts" does not name "night vision, glare, haloes" just because they suggest
  cataract. A clinically
  equivalent statement in other words names the point — lay or technical, broader phrasing that
  means the same thing: "bradycardia" names "slow escape rhythm"; "P waves march through at their
  own rate" names "regular P–P interval"; "kidney damage over years" names "chronic kidney
  disease". Items may list "also accept" phrasings — those name it too.
  NUMBERS ARE THE ANSWER: when a point is a threshold, dose, duration or count, credit it only if
  the student's number matches. Equivalent expressions count ("<90" = "89 or less" = "below 90";
  "over 30" = "31 or more"; "0.5 mg" = "500 micrograms"), but a different number is a miss: "under
  80" does NOT name "systolic <90". When a point has two bounds ("SBP ≥200 or <90"), both must be
  right; if only one is, it's a miss (the student can see what they got wrong).
- "checklist" (steps of an examination or history routine): stay strict. A step is named only by
  its words, a synonym, or something written in its text — the student must say the step, so
  "implied" is only for a stated action that necessarily performs the step ("listen at all four
  valve areas" implies "auscultates the mitral area").
  QUALIFIERS ARE THE ITEM: when an item's name carries a qualifier (exertional, on exercise,
  without warning, at night, lying flat, at rest, unilateral…), the answer must state that
  qualifier or a synonym of it. The bare symptom does not name it: "syncope" does NOT name
  "exertional syncope" or "syncope without warning"; "shortness of breath" does NOT name
  "exertional dyspnoea", "orthopnoea" or "PND"; "ankle" does NOT name "ankle swelling".
  ONE QUOTE, ONE ITEM: in checklist mode the same words can NAME only one item — pick the item
  they actually say. "Any ankle claudication?" names claudication, not ankle swelling too.
  SECTIONS: when the same step appears under several sections (inspection, palpation,
  percussion, auscultation under both "Posterior Chest" and "Anterior Chest"; general vs local
  inspection), credit it ONLY under the section the student was in when they said it — the one
  they named ("now the back", "anteriorly", "on the front") or were clearly working through. If
  they never indicated a section, credit the general/first one only; never credit a section they
  never mentioned. "General inspection… scars, deformities" is not posterior chest inspection.

The answer may be a speech-to-text transcript: run-on text, filler words, and mis-heard medical
terms ("pal mar a thema" for palmar erythema) — credit what was clearly SAID, not what might have
been meant.

The student trained in Australia: Australian abbreviations are standard and name what they stand
for — EUC/UEC/E&U = U&E (electrolytes, urea, creatinine); FBE = FBC; CMP = calcium, magnesium,
phosphate; LFTs, TFTs, CRP, ESR, BSL (blood sugar level), VBG/ABG, CTPA, MSU.

Work through the checklist item by item. For each one, look for words in the answer that name it
— remembering the student can name anything anywhere, in any order, buried in a run-on sentence
("…then asterixis and then the arms…" names "Hepatic flap"). Synonyms and eponyms count: asterixis
= hepatic/metabolic flap, CRT = capillary refill. An item's "includes:" list is part of its own
text — naming something from it credits the item.

Then a second pass: go back over every item you did NOT credit and apply the IMPLIED test to the
whole answer. Report each one that passes as strength "implied", quoting the entailing words.

Some items are listed with lettered parts (7a, 7b, ...). Credit those PART BY PART — one match
per part actually named, with its letter in `part`. Naming only the item's heading, or one part,
does not credit the others: "passive hip flexion" credits only the flexion part of "Passive hip
ROM".

Patient instructions that perform an item credit it, like naming the item: "make a fist" = finger
(MCP/IP) flexion; "wrinkle your forehead" = frontalis; "push up against my hand" = that movement's
power. Likewise an item phrased as an AIM is credited by a concrete way of achieving it: "ask if
she's nervous about anything" credits "gauge how relaxed the client is"; "tell her she can stop
me at any time" credits "reassure / give the client control".

Then list the EXTRAS: each distinct thing the student put forward as part of the list that you did
not credit to any numbered item — a guess. Quote each verbatim, one entry per distinct claim, and
classify it by asking these in order:
1. Is it detail of a numbered item — something in its text or "includes:" list, or a natural
   sub-step of that heading ("confirm the patient's name and date of birth" under "Preparation /
   Communication"; "clubbing" under "Hands")? Or technique, method or narration about how they do
   the listed items ("then the same passively", "compare both sides", "first I'd ask about pain"),
   filler, a repeat, the mnemonic's name, or garbled speech-to-text? -> NOT an extra; leave it out.
   An outline answer that fleshes out its headings is a good answer, not a list of guesses.
2. Only when OTHER SECTIONS OF THIS CHECKLIST are listed below the checklist: does it name, or is
   it a synonym or example of, an item there? ("pincer grip" = precision grip; "warmth" = palpates for warmth) -> "elsewhere",
   with that section's name copied into `where`. Correct content, just a different section.
3. Is it a sensible thing to do or ask in this examination/history, just not on this checklist?
   ("temperature" in a peripheral signs list that doesn't include it) -> "off_list".
4. Only if it is clinically WRONG — a sign, test or question that doesn't belong in this kind of
   assessment at all, or a wrong expansion of a mnemonic letter ("S for smoking" in SIGECAPS) ->
   "wrong". In "knowledge" mode, "wrong" is only for a claim that is clinically incorrect or
   unsafe (a test for the wrong condition, a false statement); a reasonable but non-standard
   answer — a test some guidelines include, a sensible extra — is "off_list".
When in doubt between two, pick the milder (later steps are harsher) — a false guess penalises the
student for something they didn't do wrong.

Respond by calling `submit_recalled_items` once. For every credited item or part, copy the exact
words from the answer that name it into `quote` (verbatim, as they appear). If you can't quote
words that name it, don't credit it."""

_STOPWORDS = {
    "with", "that", "this", "from", "have", "assess", "assesses", "patient", "appropriate",
    "examination", "exam", "asks", "about", "their", "other", "including", "check", "checks",
    "performs", "any", "and", "the", "for",
}


def _norm(text: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", text.lower()))


def _tokens(text: str) -> list[re.Match]:
    return list(re.finditer(r"[a-z0-9]+", text.lower()))


def locate_quote(quote: str, answer: str) -> tuple[int, int] | None:
    """(start, end) character span in the RAW answer of the first place `quote` was said — the
    order and timing of each item come from here. Tolerates the same small copying differences
    as _quote_in_answer by falling back to the best-overlapping window of words."""
    q = _norm(quote).split()
    toks = _tokens(answer)
    if not q or not toks:
        return None
    words = [t.group() for t in toks]
    n = len(q)
    for i in range(len(words) - n + 1):
        if words[i:i + n] == q:
            return toks[i].start(), toks[i + n - 1].end()
    best, best_i = 0, None
    for i in range(max(1, len(words) - n + 1)):
        hit = sum(w in q for w in words[i:i + n])
        if hit > best:
            best, best_i = hit, i
    if best_i is None or best / n < 0.8:
        return None
    window = toks[best_i:best_i + n]
    return window[0].start(), window[-1].end()


def _quote_in_answer(quote: str, answer_norm: str) -> bool:
    """The model must point at words actually in the answer — this rejects a credit it can only
    justify by inference (a quote that isn't there) while tolerating small copying differences
    (punctuation, a dropped filler word)."""
    q = _norm(quote)
    if not q:
        return False
    if q in answer_norm:
        return True
    words = q.split()
    answer_words = set(answer_norm.split())
    return len(words) >= 2 and sum(w in answer_words for w in words) / len(words) >= 0.8


# Live marking: output (one quoted match per credited item/part) is what makes a call slow, so
# the client says what it has already credited and the model reports only what's new — output
# stays the size of the latest segment instead of the whole answer (a 40-step exam was hitting
# 10s and the token cap near the end). No SDK retries: a retried timeout triples the stall, and
# the next segment (or Done) re-marks anyway.
GRADE_MAX_TOKENS = 4096
GRADE_TIMEOUT_S = 15.0


def grade_answer(items: list[dict], answer: str, acronym: str | None = None,
                 elsewhere: list[tuple[str, str]] | None = None, title: str | None = None,
                 mode: str = "checklist", known: dict | None = None) -> dict:
    """`mode`: "knowledge" for grilling cards and station extras (credit the meaning), else
    "checklist" (strict — see GRADE_SYSTEM).
    Returns {"recalled": [fully recalled item indices], "implied": [item indices entailed but not
    stated — half credit], "parts": {item index: [part indices]}
    (compound items only), "acronym": bool, "spans": {item index: [start, end]} (where in the
    answer it was first named — a compound item spans its first to its last named part),
    "extras": [{"quote", "kind", "start"}] (guesses), "graded_by": str}. Called repeatedly as the answer
    grows (each finalised spoken segment / typing pause), so it's always given the FULL answer
    so far. The mnemonic's name rides along as item 0 so a spoken "smock" (STT's take on SMOCC)
    can still credit it. Every credit must come with a verbatim quote from the answer, checked
    here.
    `known`: {"items": [item indices], "parts": {item index: [part indices]}, "acronym": bool} —
    already credited by the client, which merges marks additively; they're left out of the
    model's output (and so out of the returned credits/spans)."""
    empty = {"recalled": [], "implied": [], "parts": {}, "acronym": False, "spans": {}, "extras": [],
             "graded_by": "empty"}
    if not answer.strip():
        return empty
    known = known or {}
    known_items = {int(i) for i in known.get("items") or [] if 0 <= int(i) < len(items)}
    known_parts = {int(i): {int(k) for k in ks} for i, ks in (known.get("parts") or {}).items()
                   if 0 <= int(i) < len(items) and items[int(i)].get("parts")}
    known_acronym = bool(known.get("acronym") and acronym)
    # Tagged inline rather than listed separately: given "1a-1d already credited" the model
    # treated all of item 1 as done and skipped 1e.
    TAG = "[CREDITED] "
    lines = []
    if acronym:
        lines.append(f"0. {TAG if known_acronym else ''}Names the mnemonic \"{acronym}\" (accept it spelled out letter by letter, "
                     f"or a phonetic speech-to-text rendering of it)")
    for i, it in enumerate(items):
        if it.get("parts"):
            done = known_parts.get(i, set())
            parts = "; ".join(f"{i + 1}{chr(97 + k)} {TAG if k in done else ''}{p}" for k, p in enumerate(it["parts"]))
            lines.append(f"{i + 1}. {it['heading']} — parts: {parts}")
            continue
        line = f"{i + 1}. {TAG if i in known_items else ''}{it['short']}"
        if it["detail"]:
            if mode == "knowledge" and not it["detail"].startswith("Includes:"):
                # On examiner/bank cards the detail is the WHY ("Suggests cataract"): naming it
                # must not credit the item, or saying "cataracts" ticks "night vision, glare".
                line += f" [explanation, not creditable: {it['detail']}]"
            else:
                line += f" — {it['detail']}"
        if it.get("accept"):
            line += " (also accept: " + "; ".join(it["accept"]) + ")"
        if it.get("alternatives"):
            line += (" (equally correct ALTERNATIVES — credit this item if the student names any: "
                     + "; ".join(a["name"] + (f" [also: {', '.join(a['accept'])}]" if a.get("accept") else "")
                                 for a in it["alternatives"]) + ")")
        if it.get("dose_of") is not None and any(it.get("alt_doses") or []):
            drug_alts = items[it["dose_of"]].get("alternatives") or []
            line += "".join(f" (if the student chose {a['name']} instead, credit ITS dose: {d})"
                            for a, d in zip(drug_alts, it["alt_doses"]) if d)
        if it.get("sub"):
            line += " (includes: " + "; ".join(it["sub"][:12]) + ")"
        lines.append(line)
    user_content = f"MARKING MODE: {mode}\n" + (f"SECTION BEING DRILLED: {title}\n(Technique it names — e.g. 'active and passive' — is "
                    "method, never an extra.)\n\n" if title else "") + "CHECKLIST:\n" + "\n".join(lines)
    if elsewhere:
        user_content += ("\n\nOTHER SECTIONS OF THIS CHECKLIST (not asked for now — only for "
                         "classifying extras):\n" + "\n".join(f"- {sec}: {lab}" for sec, lab in elsewhere))
    if known_acronym or known_items or known_parts:
        user_content += ("\n\nItems/parts tagged [CREDITED] were already credited earlier in this "
                         "answer: do NOT report them again. Every UNTAGGED item or part is still "
                         "open — including untagged parts of an item whose other parts are tagged — "
                         "so report each one the answer names, exactly as usual.")
    user_content += f"\n\nSTUDENT'S ANSWER:\n{answer}"
    try:
        resp = client().with_options(max_retries=0).messages.create(
            model=MARKING_MODEL,
            max_tokens=GRADE_MAX_TOKENS,
            timeout=GRADE_TIMEOUT_S,  # a hung call would otherwise stall every tick queued behind it
            system=GRADE_SYSTEM,
            tools=[GRADE_TOOL],
            tool_choice={"type": "tool", "name": "submit_recalled_items"},
            messages=[{"role": "user", "content": user_content}],
        )
        if resp.stop_reason == "max_tokens":
            # The tool call is cut off mid-JSON — treat as a failed mark, never as "nothing said"
            # (in replace mode that would wipe every tick).
            logger.warning("Drill marking hit max_tokens (%d chars of answer) — treating as failed", len(answer))
            raise RuntimeError("marking output truncated")
        answer_norm = _norm(answer)
        for block in resp.content:
            if block.type != "tool_use" or block.name != "submit_recalled_items":
                continue
            whole: set[int] = set()
            implied: set[int] = set()
            parts: dict[int, set[int]] = {}
            spans: dict[int, list[int]] = {}
            chosen: dict[int, int] = {}  # item index -> which alternative the quote named
            matched_quotes: list[str] = []
            named = False
            matches = block.input.get("matches", [])
            if mode == "checklist":
                matches = _one_item_per_quote(_section_guard(matches, items, answer), items)
            for m in matches:
                if not isinstance(m, dict) or not isinstance(m.get("item"), int):
                    continue
                quote = str(m.get("quote", ""))
                if not _quote_in_answer(quote, answer_norm):
                    logger.info("Drill marking: dropped item %s — quote %r not in answer", m["item"], m.get("quote"))
                    continue
                if (mode == "checklist" and m.get("strength") != "implied" and 1 <= m["item"] <= len(items)
                        and not _lexically_supported(quote, _match_text(m, items))):
                    logger.info("Drill marking: dropped item %s%s — quote %r shares no word with it",
                                m["item"], m.get("part") or "", quote)
                    continue
                matched_quotes.append(_norm(quote))
                n = m["item"]
                if n == 0:
                    named = bool(acronym)
                    continue
                if not 1 <= n <= len(items):
                    continue
                item_parts = items[n - 1].get("parts")
                if item_parts:
                    letter = str(m.get("part") or "").strip().lower()[-1:]
                    k = ord(letter) - 97 if letter else -1
                    if not 0 <= k < len(item_parts):
                        continue
                    parts.setdefault(n - 1, set()).add(k)
                elif m.get("strength") == "implied":
                    implied.add(n - 1)
                else:
                    whole.add(n - 1)
                alt = _named_alternative(items[n - 1], quote)
                if alt is not None:
                    chosen[n - 1] = alt
                span = locate_quote(quote, answer)
                if span:
                    old = spans.get(n - 1)
                    if old is None:
                        spans[n - 1] = list(span)
                    elif item_parts:  # first part named .. last part named
                        spans[n - 1] = [min(old[0], span[0]), max(old[1], span[1])]
                    elif span[0] < old[0]:
                        spans[n - 1] = list(span)
            for i, got in parts.items():
                if len(got | known_parts.get(i, set())) == len(items[i]["parts"]):
                    whole.add(i)
            return {
                "recalled": sorted(whole),
                "implied": sorted(implied - whole),
                "parts": {i: sorted(got) for i, got in parts.items()},
                "acronym": named,
                "spans": spans,
                "extras": _fill_where(_clean_extras(block.input.get("extras", []), answer, answer_norm,
                                                    matched_quotes, title), elsewhere or []),
                "chosen": chosen,
                "graded_by": "llm",
            }
    except Exception:
        logger.exception("Drill marking call failed")
    # No keyword-matching fallback: a crude match ticks things you didn't say, which is worse than
    # a delayed tick — the next segment re-marks the whole answer anyway, and Done retries.
    return {**empty, "acronym": acronym_correct(acronym, answer), "graded_by": "failed"}


# A spoken or typed dose: a number with a unit ("50 milligrams", "1.2 g", "600 mcg", "25 mg/kg").
DOSE_RE = re.compile(r"\d+(?:\.\d+)?\s*(?:mg|milligrams?|micrograms?|mcg|µg|g\b|grams?|units?|iu\b|ml\b|millilitres?|mmol)",
                     re.I)


def _item_affinity(quote: str, item: dict) -> float:
    """How directly a quote says an item: shared words, longer words counting more — so
    "ankle claudication" sits closer to "Claudication" than to "Ankle swelling"."""
    words = set(_norm(quote).split())
    text = " ".join([item.get("short", ""), item.get("heading") or "", *item.get("accept", [])])
    return sum(len(w) for w in set(_norm(text).split()) & words)


def _match_text(m: dict, items: list[dict]) -> str:
    """The checklist text a match claims to name: the part's own text for a compound item's part,
    else the item (with its heading, detail, accept list and nested steps)."""
    it = items[m["item"] - 1]
    if it.get("parts"):
        letter = str(m.get("part") or "").strip().lower()[-1:]
        k = ord(letter) - 97 if letter else -1
        # The part's own text only: naming a section's heading ("general inspection") doesn't name
        # any one of its steps ("looks well/unwell").
        return it["parts"][k] if 0 <= k < len(it["parts"]) else ""
    return " ".join([it.get("short", ""), it.get("heading") or "", it.get("detail", ""), it.get("full", ""),
                     *it.get("accept", []), *it.get("sub", [])])


# Spoken words that name an exam step without sharing its written words.
_OVERLAP_SYNONYMS = {
    "asterixis": "flap", "crt": "capillary refill", "cap": "capillary", "sats": "oximetry saturation oxygen",
    "spo2": "oximetry saturation oxygen", "99": "resonance", "ninety": "resonance", "hpoa": "osteoarthropathy",
    "bp": "blood pressure", "rr": "respiratory rate", "hr": "pulse", "temp": "temperature", "o2": "oxygen",
    "jvp": "jugular venous", "cannula": "iv access", "cannulas": "iv access", "cannulate": "iv access",
    "catheter": "urine output", "vbg": "blood gas", "abg": "blood gas", "cxr": "chest x-ray", "bgl": "blood glucose",
    "bsl": "blood glucose", "bm": "blood glucose", "sugar": "glucose", "obs": "observations", "sanitise": "hygiene", "sanitize": "hygiene", "sanitisation": "hygiene",
    "sanitization": "hygiene", "wash": "hygiene", "gel": "hygiene", "introduce": "identified self",
    "introduction": "identified self", "name": "identified", "undress": "exposed exposure", "top": "exposed exposure",
    "shirt": "exposed exposure", "expose": "exposed exposure", "listen": "auscultation auscultate breath sounds",
    "stethoscope": "auscultation auscultate", "tap": "percussion percuss", "feel": "palpation palpate palpates",
    "look": "inspection inspect inspects", "observe": "inspection inspect inspects", "back": "posterior",
    "front": "anterior", "thank": "thanks", "breathless": "dyspnoea", "breathlessness": "dyspnoea",
    "dyspnea": "dyspnoea", "lymph": "nodes", "glands": "nodes", "pupils": "pupil", "tremor": "tremor",
    "resonance": "99 ninety", "fremitus": "99 ninety",
    "id": "identify identifies identified identification", "ids": "identify identifies identified",
    "bilateral": "both together", "bilaterally": "both together", "binocular": "both together",
    "together": "both bilateral", "fields": "quadrants", "quadrants": "fields", "field": "quadrants",
    "rapd": "relative afferent pupillary swinging torch", "diplopia": "double vision", "neglect": "inattention",
    "smell": "olfactory", "accommodation": "convergence", "eom": "extraocular movements", "expansion": "expansion", "rise": "expansion",
    "sounds": "breath auscultation", "entry": "breath auscultation", "trachea": "tracheal", "lungs": "breath",
}


# Words too generic to show a phrase names a step (nearly every step mentions the patient). "ID the
# patient" meets "identified patient" through the ID synonym.
_OVERLAP_STOPWORDS = {"patient", "patients", "with", "that", "this", "from", "have", "about", "their", "other", "including", "check",
                      "checks", "checking", "performs", "perform", "any", "and", "the", "for", "assess", "assesses",
                      "appropriate", "appropriately", "examination", "exam", "make", "sure", "want", "going", "would"}


# Everyday 3-letter words don't count as overlap; other 3-letter words are mostly clinical
# abbreviations ("JVP", "ECG", "GCS", "CXR") and must be able to match themselves.
_COMMON_3 = {"the", "and", "for", "any", "are", "ask", "not", "you", "has", "had", "its", "his", "her", "see",
             "use", "get", "put", "per", "off", "out", "all", "can", "how", "why", "who", "new", "old", "one",
             "two", "day", "way", "etc", "yes", "may", "now", "own", "too", "did", "but", "was", "our", "she"}


def _stems(text: str) -> set[str]:
    # "pre-emptively" must meet "preemptively": join hyphenated words before splitting.
    text = re.sub(r"(?<=[a-z])-(?=[a-z])", "", text.lower())
    words = [w for w in re.findall(r"[a-z0-9]+", text) if w not in _OVERLAP_STOPWORDS
             and (len(w) >= 4 or w.isdigit() or (len(w) == 3 and w not in _COMMON_3))]
    # Plurals first ("nails" must meet "nail"), then a 5-letter stem (palpate/palpation).
    return {(w[:-1] if len(w) > 4 and w.endswith("s") and not w.endswith("ss") else w)[:5] for w in words}


def _lexically_supported(quote: str, target: str) -> bool:
    """A full checklist credit must share a real word (or a standard spoken synonym) with what it
    credits. Catches the marker's unrelated ticks: "Osler's nodes or Janeway lesions" ticking
    "clubbing and HPOA", "general inspection" ticking "looks well/unwell"."""
    q = " ".join([quote, *(_OVERLAP_SYNONYMS.get(w, "") for w in re.findall(r"[a-z0-9]+", quote.lower()))])
    return bool(_stems(q) & _stems(target))


# Sections that repeat the same steps (inspection, palpation, percussion, auscultation…) and the
# words that tell you which one the student is in.
_SECTION_CUES = {
    "posterior": ["posterior", "back", "behind", "scapula", "scapulae"],
    "anterior": ["anterior", "front", "anteriorly"],
}


def _section_of(item: dict) -> str | None:
    head = (item.get("heading") or item.get("short") or "").lower()
    return next((key for key in _SECTION_CUES if key in head), None)


def _section_guard(matches: list, items: list[dict], answer: str) -> list:
    """The marker credits "observe for any scars" to whichever chest section comes first, even
    when the student said they were examining the front. For parts of a sectioned item, find the
    section the student was in (the nearest cue word before the quote, or shortly after it, like
    "…it's gonna be on the anterior chest"): if it's a different section, move the credit to the
    matching step of that section; if no section was ever said, drop it."""
    low = answer.lower()
    cues = sorted((m.start(), key) for key, words in _SECTION_CUES.items()
                  for w in words for m in re.finditer(rf"\b{w}\b", low))
    out = []
    for m in matches:
        if not isinstance(m, dict) or not isinstance(m.get("item"), int) or not 1 <= m["item"] <= len(items):
            out.append(m); continue
        it = items[m["item"] - 1]
        sec = _section_of(it)
        span = locate_quote(str(m.get("quote", "")), answer)
        if not it.get("parts") or sec is None or span is None:
            out.append(m); continue
        near = [(span[0] - pos, key) for pos, key in cues if pos <= span[0]] + \
               [(0, key) for pos, key in cues if span[0] < pos < span[1]] + \
               [(pos - span[1], key) for pos, key in cues if span[1] <= pos <= span[1] + 150]
        if not near:
            logger.info("Drill marking: dropped %s%s — no section said for %r", m["item"], m.get("part"), m.get("quote"))
            continue
        here = min(near)[1]
        if here == sec:
            out.append(m); continue
        # Move it to the same step in the section they were actually in.
        target = next((k for k, x in enumerate(items) if _section_of(x) == here and x.get("parts")), None)
        if target is None:
            continue
        letter = str(m.get("part") or "").strip().lower()[-1:]
        k = ord(letter) - 97 if letter else -1
        src = it["parts"][k] if 0 <= k < len(it["parts"]) else ""
        best = max(range(len(items[target]["parts"])),
                   key=lambda j: _item_affinity(src, {"short": items[target]["parts"][j]}))
        logger.info("Drill marking: moved %r from %s to the %s section", m.get("quote"), it.get("heading"), here)
        out.append({**m, "item": target + 1, "part": chr(97 + best)})
    return out


def _one_item_per_quote(matches: list, items: list[dict]) -> list:
    """Checklist mode: the same words can NAME only one item or part (the marker credited "Any
    pre-syncope or syncope?" to two syncope items, and "observe for any scars" to both the
    posterior and the anterior chest inspection). Among full-credit matches sharing an identical
    quote, keep the one the quote says most directly. Implied matches are left alone."""
    groups: dict[str, list[int]] = {}
    for k, m in enumerate(matches):
        if not isinstance(m, dict) or not isinstance(m.get("item"), int) or m.get("strength") == "implied":
            continue
        if not 1 <= m["item"] <= len(items):
            continue
        groups.setdefault(_norm(str(m.get("quote", ""))), []).append(k)
    drop = set()
    for quote, ks in groups.items():
        if len(ks) < 2 or not quote:
            continue
        # A phrase that names several things ("direct and consensual") credits each one it names:
        # keep every match whose DISTINGUISHING words are in the quote. Only when none are (one
        # generic phrase, "syncope", claimed by two specific items) does it fall to the best one.
        q = _stems(quote)
        targets = {k: _stems(_match_text(matches[k], items)) for k in ks}
        named = [k for k in ks if (targets[k] - set().union(*(targets[j] for j in ks if j != k))) & q]
        if named:
            drop |= {k for k in ks if k not in named}
            continue
        best = max(ks, key=lambda k: (_item_affinity(quote, {"short": _match_text(matches[k], items)}), -k))
        drop |= {k for k in ks if k != best}
        logger.info("Drill marking: quote %r credited %d items; kept item %s", quote, len(ks), matches[best]["item"])
    return [m for k, m in enumerate(matches) if k not in drop]


def _named_alternative(item: dict, quote: str) -> int | None:
    """Which of an item's alternatives (if any) the credited quote names — None means the usual
    answer (or a synonym of it) was said."""
    q = _norm(quote)
    for k, alt in enumerate(item.get("alternatives") or []):
        if any(_norm(name) and _norm(name) in q for name in [alt["name"], *alt.get("accept", [])]):
            return k
    return None


def marking_mode(unit: dict) -> str:
    """Grilling cards and station extras are examiner questions — credit the meaning. Checklist
    sections are steps the student must actually say — stay strict."""
    return "knowledge" if is_bank_unit(unit) else "checklist"


REVIEW_TOOL = {
    "name": "submit_review",
    "description": "Coaching for the items the student missed or only implied, and a verdict on each guess.",
    "input_schema": {
        "type": "object",
        "properties": {
            "coaching": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "item": {"type": "integer", "description": "The item number."},
                        "note": {"type": "string", "description": "One sentence, at most ~25 words."},
                    },
                    "required": ["item", "note"],
                },
            },
            "guesses": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "quote": {"type": "string", "description": "The guess, copied as given."},
                        "verdict": {"type": "string", "enum": ["correct", "conditional", "incorrect"]},
                        "note": {"type": "string", "description": "One short sentence."},
                    },
                    "required": ["quote", "verdict", "note"],
                },
            },
        },
        "required": ["coaching", "guesses"],
    },
}

REVIEW_SYSTEM = """You are an OSCE examiner giving a medical student quick feedback after they
answered from memory (often by voice, so expect run-on speech-to-text). The marking is already
done; you explain it so the next attempt is better. Be specific, brief, and fair.

For each item marked MISSED or IMPLIED, write one sentence (at most ~25 words):
- If something they ACTUALLY said was heading towards it, connect the two, quoting their exact
  words in double quotes. Only quote or paraphrase what appears between <<< and >>> — the
  marking key's wording is not theirs, so never write "you said/mentioned/noted" about it.
  (Shape: You said "<their words>" — <how that leads to the item>.)
- If it was IMPLIED, say what to state explicitly next time.
- If nothing they said relates, don't pretend it did: give the fact as a memorable hook.
Don't repeat the item's own text back verbatim; add the link or the hook.

For each GUESS (something they said that isn't on the list), give a verdict:
- "correct": true and relevant, just not one of the expected points;
- "conditional": true only in some cases — say when;
- "incorrect": wrong here — say what it actually belongs to, if anything.
Respond by calling `submit_review` once."""


def review_answer(unit: dict, answer: str, results: list[str], guesses: list[str]) -> dict:
    """{"coaching": {item index: note}, "guesses": {quote: {verdict, note}}} — empty if there's
    nothing to say or the call fails (feedback is a bonus; never block the results on it)."""
    out = {"coaching": {}, "guesses": {}}
    todo = [i for i, r in enumerate(results[:len(unit["items"])]) if r in ("missed", "implied")]
    if not answer.strip() or not (todo or guesses):
        return out
    lines = [f"MARKING MODE: {marking_mode(unit)}", f"QUESTION / SECTION: {unit['title']}"]
    if unit.get("questions"):
        lines.append(f"QUESTION ASKED: {unit['questions'][0]}")
    lines.append("MARKING KEY (the student never saw this — its wording is NOT what they said):")
    for i, it in enumerate(unit["items"]):
        status = (results[i] if i < len(results) else "missed").upper()
        text = it.get("heading") and f"{it['heading']} — {', '.join(it.get('parts') or [])}" or it["full"]
        lines.append(f"{i + 1}. [{status}] {text}")
    if guesses:
        lines.append("GUESSES: " + " | ".join(guesses))
    lines.append("EVERYTHING THE STUDENT SAID (the only words you may attribute to them):\n"
                 f"<<<\n{answer[:6000]}\n>>>")
    try:
        resp = client().messages.create(
            model=MARKING_MODEL,
            max_tokens=1500,
            timeout=20.0,
            system=REVIEW_SYSTEM,
            tools=[REVIEW_TOOL],
            tool_choice={"type": "tool", "name": "submit_review"},
            messages=[{"role": "user", "content": "\n".join(lines)}],
        )
    except Exception:
        logger.exception("Drill review call failed")
        return out
    wanted = set(todo)
    by_norm = {_norm(g): g for g in guesses}
    answer_norm = _norm(answer)
    for block in resp.content:
        if block.type != "tool_use" or block.name != "submit_review":
            continue
        for c in block.input.get("coaching", []):
            if not (isinstance(c, dict) and isinstance(c.get("item"), int) and c["item"] - 1 in wanted):
                continue
            note = str(c.get("note", "")).strip()
            # A note "quoting" words the student never said is worse than no note.
            quoted = (re.findall(r'["“]([^"”]{3,})["”]', note)
                      + re.findall(r"(?<![A-Za-z])['‘]([^'’]{3,}?)['’](?![A-Za-z])", note))
            if any(not _quote_in_answer(q, answer_norm) for q in quoted):
                logger.info("Drill review: dropped coaching with a misquote: %r", note)
                continue
            out["coaching"][c["item"] - 1] = note
        for g in block.input.get("guesses", []):
            if not isinstance(g, dict) or g.get("verdict") not in ("correct", "conditional", "incorrect"):
                continue
            quote = by_norm.get(_norm(str(g.get("quote", ""))))
            if quote:
                out["guesses"][quote] = {"verdict": g["verdict"], "note": str(g.get("note", "")).strip()}
    return out


_TECHNIQUE_WORDS = _MODIFIER_WORDS | {
    "then", "first", "next", "same", "again", "repeat", "repeated", "compare", "comparing", "both",
    "sides", "side", "bilaterally", "bilateral", "each", "do", "would", "i", "id", "the", "and",
    "a", "it", "them", "this", "that", "with", "also", "check", "checking", "look", "at", "for",
    "movements", "movement", "joints", "joint", "test", "testing", "assess", "assessing", "on",
    "other", "too", "as", "well",
}


def _technique_only(quote: str, title: str | None) -> bool:
    """'then the same passively', 'compare both sides': how the listed items are done, not a
    claim of something extra. Enforced here because the marker doesn't reliably leave these out."""
    title_stems = {w[:5] for w in _norm(title or "").split() if len(w) > 3}
    words = _norm(quote).split()
    return bool(words) and all(w in _TECHNIQUE_WORDS or w[:5] in title_stems for w in words)


def _clean_extras(raw, answer: str, answer_norm: str, matched_quotes: list[str],
                  title: str | None = None) -> list[dict]:
    """Guesses the marker listed, kept only if they're really in the answer, don't overlap words
    it credited to an item (the same words can't be both right and a guess), and aren't repeats."""
    out, seen = [], set()
    for e in raw if isinstance(raw, list) else []:
        if not isinstance(e, dict) or e.get("kind") not in GUESS_COST:
            continue
        quote = str(e.get("quote", "")).strip()
        q = _norm(quote)
        if not q or q in seen or not _quote_in_answer(quote, answer_norm) or _technique_only(quote, title):
            continue
        if any(f" {q} " in f" {mq} " or f" {mq} " in f" {q} " for mq in matched_quotes if mq):
            continue
        seen.add(q)
        span = locate_quote(quote, answer)
        entry = {"quote": quote, "kind": e["kind"], "start": span[0] if span else None}
        if e["kind"] == "elsewhere":
            entry["where"] = str(e.get("where") or "").strip()
        out.append(entry)
    return out


def _fill_where(extras: list[dict], elsewhere: list[tuple[str, str]]) -> list[dict]:
    """An "elsewhere" guess the marker didn't name a section for gets the section of the other
    item sharing the most words with it — or is downgraded to off-list if nothing matches, since
    "right, but elsewhere" is only a fair verdict when there's an actual item it matches."""
    if not elsewhere:  # nothing else on this checklist/card — "right, but elsewhere" can't apply
        for e in extras:
            if e["kind"] == "elsewhere":
                e["kind"] = "off_list"
                e.pop("where", None)
        return extras
    sections = sorted({sec for sec, _ in elsewhere}, key=len, reverse=True)
    for e in extras:
        if e["kind"] != "elsewhere":
            continue
        if e.get("where"):  # the marker often copies the whole "section: item" line — keep the section
            e["where"] = next((sec for sec in sections if e["where"].startswith(sec)), e["where"])
            continue
        words = set(_norm(e["quote"]).split())
        best = max(elsewhere, key=lambda se: len(words & set(_norm(se[1]).split())), default=None)
        if best and words & set(_norm(best[1]).split()):
            e["where"] = best[0]
        else:
            e["kind"] = "off_list"
    return extras


def acronym_correct(acronym: str | None, typed: str) -> bool:
    """Exact match on the typed mnemonic box — or, for free text, the acronym appearing as a
    word (or spelled out "S M O C C") anywhere in it."""
    if not acronym:
        return False
    if re.sub(r"[^A-Za-z]", "", typed).upper() == acronym:
        return True
    # Runs of one letter are said as counts: "the 5 S's", "six Ps", "five As".
    runs = [(m.group(0)[0], len(m.group(0))) for m in re.finditer(r"(.)\1*", acronym)]
    if any(n > 1 for _, n in runs):
        words = {1: "one", 2: "two", 3: "three", 4: "four", 5: "five", 6: "six", 7: "seven", 8: "eight"}
        said = r".{0,20}?".join(rf"\b(?:{n}|{words.get(n, n)})\s*{l}'?s?\b" for l, n in runs)
        if re.search(said, typed, re.I):
            return True
    spaced = r"[\s.,-]*".join(acronym)
    return re.search(rf"\b(?:{acronym}|{spaced})\b", typed, re.I) is not None
