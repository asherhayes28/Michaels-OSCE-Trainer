"""
Post-generation Checklist Helper matching — same pattern as app/media_match.py. Runs AFTER a
case's content is generated, so a cheap model call decides which library checklists genuinely
apply — whole-checklist granularity only.

This replaces pure runtime keyword-trigger matching as the primary signal (which gets messy as
the library grows — the same word can trigger unrelated checklists). Keyword matching in
app.checklist_helper.relevant_checklists is kept only as a fallback for cases generated before
this existed (no checklist_refs stored).

Stores case["checklist_refs"]: [{"id": str, "relevant_labels": []}] — relevant_labels is always
empty; sub-filtering within a matched checklist was tried and deliberately removed. The explicit
call: for training, a matched checklist should be practiced in FULL every time, even when this
particular case's rubric only tests part of it — the point of a personal checklist (like a
consistent history-taking scaffold, or SNAPIIT) is to build the habit of always covering it, not
to be narrowed down to whatever a specific station happens to grade. Only whole-checklist
inclusion/exclusion is worth being precise about (an abdominal exam checklist genuinely has no
place in an AFib counselling station); once a checklist is in, show all of it.
"""
from anthropic import Anthropic

from app.db import all_checklists
from pipeline.pipeline_config import ANTHROPIC_API_KEY, GENERATION_MODEL

_client = None


def client() -> Anthropic:
    global _client
    if _client is None:
        _client = Anthropic(api_key=ANTHROPIC_API_KEY)
    return _client


MATCH_TOOL = {
    "name": "submit_checklist_matches",
    "description": "Decide which Checklist Helper library entries apply to this case.",
    "input_schema": {
        "type": "object",
        "properties": {
            "matches": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string", "description": "the checklist's id"},
                    },
                    "required": ["id"],
                },
            }
        },
        "required": ["matches"],
    },
}

SYSTEM_PROMPT = """You decide which entries from a Checklist Helper library apply to an OSCE case
— these are structure aids (history mnemonics, physical exam approaches, management ladders) a
candidate can flick to mid-station, and practices in FULL every time it's matched, as a deliberate
training habit — not narrowed down to whatever this specific station's rubric happens to test.

Only include a checklist if it's genuinely applicable to this case's presentation/task (e.g. a
pain mnemonic for a pain history, an abdominal exam checklist for an abdominal exam station, a
depression mnemonic for a mood-related station, a general history scaffold for any station that
involves eliciting history from the patient — including a follow-up/counselling station where the
candidate should still explore ideas/concerns/expectations even if a full symptom history isn't
being retaken). Do not include checklists that are genuinely unrelated to this case's clinical
content (e.g. a cardiovascular exam checklist for a pure dermatology station) — precision matters
for INCLUSION, since an irrelevant checklist is just noise. But once you decide a checklist
applies, include it as a whole; do not try to guess which parts of it matter less.

MANDATORY for physical exam content: if this case's station_type is "physical_exam", OR any task
requires performing/narrating a physical examination even within a mixed station, you MUST
include the single best-matching `physicalexam_*` checklist from the library — pick the closest
available match by body system/region even if it's not a perfect fit (e.g. a general limb
complaint with no dedicated checklist should still get the closest joint/neuro exam checklist
available). Leaving a physical-exam station with zero physicalexam_* checklist attached is only
acceptable if the library genuinely has nothing in the right body system at all.

You must respond by calling the `submit_checklist_matches` tool exactly once. It's fine to return
an empty `matches` list if nothing in the library applies.
"""

# Deterministic safety net for mappings that should never depend on the LLM call's judgement
# being consistent run-to-run — applied AFTER the model call, on top of whatever it returned.
# Each rule: (predicate(case) -> bool, checklist ids to force-include if present in the library).
def _mentions_any(text: str, keywords: list[str]) -> bool:
    text = (text or "").lower()
    return any(kw in text for kw in keywords)


def _case_text_blob(case: dict) -> str:
    parts = [case.get("domain", ""), case.get("door_stem", "")]
    for section in case.get("checklist", []):
        for item in section.get("items", []):
            parts.append(item.get("item", ""))
    return " ".join(parts)


DETERMINISTIC_RULES = [
    # case["domain"] is freeform model output, not a strict enum (confirmed values in the wild:
    # "psychiatry", "obstetrics", "obstetric", "gynaecology") — match by substring, not equality.
    (lambda case, blob: "psychiat" in (case.get("domain") or "").lower(), ["sssss"]),
    (
        lambda case, blob: any(
            kw in (case.get("domain") or "").lower() for kw in ["obstetric", "gynaecolog", "gynecolog"]
        ),
        ["smocc"],
    ),
    (
        lambda case, blob: _mentions_any(blob, ["major depressive", "depression", " mdd ", "low mood"]),
        ["sigecaps"],
    ),
]


def _apply_deterministic_rules(case: dict, matched_ids: set[str], valid_ids: set[str]) -> set[str]:
    blob = _case_text_blob(case)
    for predicate, force_ids in DETERMINISTIC_RULES:
        if predicate(case, blob):
            for fid in force_ids:
                if fid in valid_ids:
                    matched_ids.add(fid)
    return matched_ids


def _top_level_summary(item) -> str:
    if isinstance(item, str):
        return item
    tag = item.get("letter") or item.get("label", "")
    return f"{tag}: {item.get('label', '')}" if item.get("letter") else tag


def find_checklists_for_case(case: dict) -> list[dict]:
    library = all_checklists()
    if not library:
        return []

    lines = []
    for cl in library:
        top_items = ", ".join(_top_level_summary(i) for i in cl["items"])
        lines.append(f"- id=\"{cl['id']}\" name=\"{cl['name']}\" type={cl['type']}\n  top-level items: {top_items}")
    library_block = "\n".join(lines)

    task_labels = "; ".join(t.get("label", "") for t in case.get("tasks", []))
    user_content = (
        f"CASE DOMAIN: {case.get('domain')}\n"
        f"STATION TYPE: {case.get('station_type')}\n"
        f"DISCIPLINE: {case.get('discipline')}\n"
        f"TASKS: {task_labels}\n"
        f"CASE DOOR STEM: {case.get('door_stem')}\n\n"
        f"CHECKLIST HELPER LIBRARY:\n{library_block}\n\n"
        "Which of these apply to this case?"
    )

    valid_ids = {cl["id"] for cl in library}
    matched_ids: set[str] = set()
    try:
        resp = client().messages.create(
            model=GENERATION_MODEL,
            max_tokens=1500,
            system=SYSTEM_PROMPT,
            tools=[MATCH_TOOL],
            tool_choice={"type": "tool", "name": "submit_checklist_matches"},
            messages=[{"role": "user", "content": user_content}],
        )
        for block in resp.content:
            if block.type == "tool_use" and block.name == "submit_checklist_matches":
                matches = block.input.get("matches", [])
                matched_ids = {m["id"] for m in matches if m.get("id") in valid_ids}
                break
    except Exception:
        pass  # deterministic rules below still apply even if the model call fails

    matched_ids = _apply_deterministic_rules(case, matched_ids, valid_ids)
    return [{"id": mid, "relevant_labels": []} for mid in matched_ids]
