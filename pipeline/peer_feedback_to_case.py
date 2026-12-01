"""
Reconstructs full case JSON specs from real peer-practice OSCE feedback sheets already parsed
into peer_feedback_sessions (app/peer_feedback.py) — topic, per-domain ratings with assessor
comments, ticked weaknesses/strengths, and free-text feedback. Unlike generate_cases.py (fresh
invented content) or rubric_to_case.py (a printed rubric PDF), the source here is a real station
the user actually sat, described secondhand through what the assessor wrote down — so the model
either reconstructs a faithful, specific case from that evidence, or explicitly flags it as too
thin to reconstruct rather than inventing clinical detail that was never actually assessed.

On success: inserts the case (source='peer_practice', saved=1 immediately — this is something
the user actually did, not a speculative draft awaiting review) plus a synthetic completed
session + grading_results row using the REAL score from the feedback sheet, so it's visible and
correctly ranked in the case browser's "worst performed" sort.

On skip: records the reason on the feedback row (so re-running doesn't re-attempt it) and reports
it to the user instead of guessing.

Usage:
    python pipeline/peer_feedback_to_case.py
"""
import json
import re
import sys

from anthropic import Anthropic

from app.checklist_match import find_checklists_for_case
from app.db import (
    get_conn,
    insert_peer_practice_case,
    insert_synthetic_completed_session,
    link_peer_feedback_case,
    skip_peer_feedback_reconstruction,
    unreconstructed_peer_feedback_sessions,
)
from app.media_match import find_media_for_case
from pipeline.pipeline_config import (
    ANTHROPIC_API_KEY,
    CASE_SCHEMA_REFERENCE,
    DISCIPLINE_POOL,
    EXAM_DOMAIN_POOL,
    GENERATION_MODEL,
)

SYSTEM_PROMPT = f"""You reconstruct an OSCE case JSON spec from a real peer-practice feedback
sheet's extracted content — NOT a printed rubric, NOT an invented scenario. You're given the
topic, per-domain ratings with the assessor's handwritten comments, ticked weaknesses/strengths,
and any free-text feedback from a station the user actually sat with a study partner.

{CASE_SCHEMA_REFERENCE}

Reconstruction rules specific to this source material:
- Weave in every SPECIFIC clinical detail the feedback mentions — named differentials, named
  criteria (e.g. "JONES criteria", "BINDS"), named investigations, named management steps,
  specific things the candidate did or missed — into the checklist's items and detection strings.
  These are real assessed points, not filler.
- The door_stem, persona and hidden_brief must be consistent with the topic and whatever clinical
  specifics the feedback implies (e.g. if feedback mentions a rash and joint pain for a paeds
  case, the hidden_brief's patient_facts must include those), but where the feedback doesn't
  specify a detail (exact age, exact vitals), invent a plausible one — the checklist content is
  what must stay faithful, not incidental scene-setting.
- `discipline` must be inferred from the feedback's discipline field (map loosely: "Paeds"/
  "Paediatrics" → childs_health, "Primary Care" → primary_care, "Women's health" → womens_health,
  "Surg."/"Surgery" → surgery, "General Skills" → generic_skills, "Medicine" → medicine) or, if
  blank/null, inferred from the clinical topic itself.
- `exam_domains`: if the feedback's domain_ratings name 3 or more distinct canonical domains, use
  those (or the most clinically relevant 3 if more were named). If fewer than 3 are named, fill
  the remainder with whichever other domains from {EXAM_DOMAIN_POOL} best fit how this station
  actually played out per the feedback.
- Every checklist item's `domain` field must be one of the case's 3 `exam_domains`.

Before writing a case, judge whether there's ENOUGH real signal to do this faithfully: a clear
clinical topic plus at least some concrete detail (specific comments, named criteria/differentials/
investigations, or specific weaknesses/strengths). If the topic is too vague, or the extracted
feedback has essentially no concrete clinical content to build a checklist from, do NOT invent a
station from nothing — call the tool with too_ambiguous=true and a one-sentence skip_reason
instead of a case.

You must respond by calling the `submit_reconstruction` tool exactly once.
"""

RECONSTRUCTION_TOOL = {
    "name": "submit_reconstruction",
    "description": "Submit either the reconstructed case JSON, or a too-ambiguous skip decision.",
    "input_schema": {
        "type": "object",
        "properties": {
            "too_ambiguous": {"type": "boolean"},
            "skip_reason": {
                "type": "string",
                "description": "Required if too_ambiguous is true: one sentence on why there's not enough signal to reconstruct a faithful station.",
            },
            "case": {
                "type": "object",
                "description": "Required if too_ambiguous is false: the reconstructed case JSON matching the schema in the system prompt.",
            },
        },
        "required": ["too_ambiguous"],
    },
}


def _client() -> Anthropic:
    return Anthropic(api_key=ANTHROPIC_API_KEY)


def _feedback_to_prompt(fb: dict) -> str:
    lines = [
        f"TOPIC: {fb.get('topic')}",
        f"DISCIPLINE (as written on the sheet): {fb.get('discipline') or '(blank)'}",
        f"SESSION DATE: {fb.get('session_date')}",
        f"GLOBAL RATING: {fb.get('global_rating')} (score {fb.get('global_rating_score')})",
    ]
    if fb.get("domain_ratings"):
        lines.append("DOMAIN RATINGS:")
        for dr in fb["domain_ratings"]:
            lines.append(
                f"  - {dr.get('original_label')} [{dr.get('domain')}] = {dr.get('rating')} "
                f"(score {dr.get('rating_score')}): {dr.get('comments') or ''}"
            )
    if fb.get("weaknesses"):
        lines.append("WEAKNESSES:\n  - " + "\n  - ".join(fb["weaknesses"]))
    if fb.get("strengths"):
        lines.append("STRENGTHS:\n  - " + "\n  - ".join(fb["strengths"]))
    if fb.get("free_text_feedback"):
        lines.append(f"FREE-TEXT FEEDBACK:\n{fb['free_text_feedback']}")
    return "\n".join(lines)


def _overall_pct(fb: dict) -> float | None:
    if fb.get("global_rating_score") is not None:
        return fb["global_rating_score"] / 3.0 * 100
    scored = [dr["rating_score"] for dr in fb.get("domain_ratings", []) if dr.get("rating_score") is not None]
    if scored:
        return sum(scored) / len(scored) / 3.0 * 100
    return None


def _per_domain_pct(fb: dict, exam_domains: list[str], fallback_pct: float) -> dict:
    by_domain: dict[str, list[float]] = {}
    for dr in fb.get("domain_ratings", []):
        if dr.get("rating_score") is None:
            continue
        by_domain.setdefault(dr["domain"], []).append(dr["rating_score"])
    if not by_domain:
        return {d: fallback_pct for d in exam_domains}
    return {d: (sum(v) / len(v) / 3.0 * 100) for d, v in by_domain.items()}


def reconstruct_one(fb: dict) -> dict:
    resp = _client().messages.create(
        model=GENERATION_MODEL,
        max_tokens=8000,
        system=SYSTEM_PROMPT,
        tools=[RECONSTRUCTION_TOOL],
        tool_choice={"type": "tool", "name": "submit_reconstruction"},
        messages=[{"role": "user", "content": _feedback_to_prompt(fb)}],
    )
    for block in resp.content:
        if block.type == "tool_use" and block.name == "submit_reconstruction":
            return block.input
    raise RuntimeError(f"Model did not return structured output for feedback id {fb['id']}")


def main():
    pending = unreconstructed_peer_feedback_sessions()
    if not pending:
        print("No unreconstructed peer feedback sessions.")
        return

    print(f"Reconstructing cases for {len(pending)} peer feedback session(s)...")
    built, skipped = [], []

    for fb in pending:
        print(f"[{fb['id']}] {fb['topic']} ...")
        try:
            result = reconstruct_one(fb)
        except Exception as e:
            print(f"  FAILED (model error, will retry next run): {e}")
            continue

        if result.get("too_ambiguous"):
            reason = result.get("skip_reason", "too ambiguous to reconstruct")
            skip_peer_feedback_reconstruction(fb["id"], reason)
            skipped.append((fb["topic"], reason))
            print(f"  SKIPPED: {reason}")
            continue

        case = result.get("case")
        if not isinstance(case, dict):
            print("  FAILED: model returned neither a case nor a skip decision")
            continue

        overall_pct = _overall_pct(fb)
        if overall_pct is None:
            reason = "no numeric score anywhere on the sheet (global and all domain ratings blank)"
            skip_peer_feedback_reconstruction(fb["id"], reason)
            skipped.append((fb["topic"], reason))
            print(f"  SKIPPED: {reason}")
            continue

        base_id = re.sub(r"[^a-z0-9-]", "", (case.get("id") or fb["topic"] or "peer-case").lower().replace(" ", "-"))
        case["id"] = f"peer-{base_id}"[:60]
        case.setdefault("exam_domains", EXAM_DOMAIN_POOL[:3])
        if case.get("discipline") not in DISCIPLINE_POOL:
            case["discipline"] = "generic_skills"

        try:
            case["media"] = find_media_for_case(case)
        except Exception:
            case["media"] = []
        try:
            case["checklist_refs"] = find_checklists_for_case(case)
        except Exception:
            case["checklist_refs"] = []

        per_domain = _per_domain_pct(fb, case["exam_domains"], overall_pct)

        with get_conn() as conn:
            insert_peer_practice_case(conn, case)
        insert_synthetic_completed_session(
            case_id=case["id"],
            session_date=fb["session_date"],
            overall_pct=overall_pct,
            per_domain_pct=per_domain,
            critical_missed=[],
            remember_list=fb.get("weaknesses", [])[:5],
        )
        link_peer_feedback_case(fb["id"], case["id"])
        built.append((fb["topic"], case["id"], round(overall_pct)))
        print(f"  Built {case['id']} (score {round(overall_pct)}%)")

    print(f"\nDone. Built {len(built)}, skipped {len(skipped)}.")
    if skipped:
        print("\nSkipped (too ambiguous):")
        for topic, reason in skipped:
            print(f"  - {topic}: {reason}")


if __name__ == "__main__":
    main()
