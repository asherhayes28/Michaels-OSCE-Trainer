"""
Convert an existing assessor rubric / marking template (PDF or text) directly into a case
JSON draft. This is the lowest-risk source of new cases since the checklist items are already
exam-calibrated by the peer group — run this before generate_cases.py for your first batch.

Usage:
    python pipeline/rubric_to_case.py path/to/rubric.pdf --id resp-smoking-cessation-01 \\
        --domain respiratory --station-type history_and_counselling

Writes a draft to pipeline/generated_cases/<id>.json for human review.
"""
import argparse
import json
import sys
from pathlib import Path

from anthropic import Anthropic

from app.checklist_match import find_checklists_for_case
from app.media_match import find_media_for_case
from pipeline.pdf_utils import extract_text
from pipeline.pipeline_config import (
    ANTHROPIC_API_KEY,
    CASE_SCHEMA_REFERENCE,
    DISCIPLINE_POOL,
    EXAM_DOMAIN_POOL,
    GENERATED_DIR,
    GENERATION_MODEL,
)

SYSTEM_PROMPT = f"""You convert an existing OSCE assessor rubric / marking template into the
case JSON schema used by a voice-first practice simulator. Extract, don't invent: the door stem,
patient facts, and checklist items should come directly from the rubric's content wherever
possible. Only fill gaps (like a plausible persona note, or reading/station time if not given)
with sensible defaults.

{CASE_SCHEMA_REFERENCE}

Pay special attention to `detection` strings: rewrite each rubric marking point into a strict,
plain-language, transcript-checkable detection criterion, since fuzzy detection strings produce
bad grading later. Preserve which items are safety-critical (mark `critical: true`).

You must respond by calling the `submit_case` tool exactly once.
"""

CASE_TOOL = {
    "name": "submit_case",
    "description": "Submit the converted case JSON.",
    "input_schema": {"type": "object", "properties": {"case": {"type": "object"}}, "required": ["case"]},
}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("rubric_path", type=str)
    parser.add_argument("--id", required=True)
    parser.add_argument("--domain", required=True)
    parser.add_argument(
        "--station-type",
        required=True,
        choices=["history", "history_and_counselling", "examiner_qa", "physical_exam"],
    )
    parser.add_argument("--discipline", required=True, choices=DISCIPLINE_POOL)
    parser.add_argument(
        "--exam-domains", required=True,
        help=f"comma-separated, exactly 3 of: {EXAM_DOMAIN_POOL}",
    )
    args = parser.parse_args()

    exam_domains = [d.strip() for d in args.exam_domains.split(",")]
    if len(exam_domains) != 3 or any(d not in EXAM_DOMAIN_POOL for d in exam_domains):
        print(f"--exam-domains must be exactly 3 of {EXAM_DOMAIN_POOL}, got {exam_domains}")
        sys.exit(1)

    path = Path(args.rubric_path)
    if not path.exists():
        print(f"File not found: {path}")
        sys.exit(1)

    rubric_text = extract_text(path)

    user_content = (
        f"case id to use: {args.id}\n"
        f"domain: {args.domain}\n"
        f"station_type: {args.station_type}\n"
        f"discipline: {args.discipline}\n"
        f"exam_domains (every checklist item's domain field must be one of these 3): {exam_domains}\n\n"
        f"RUBRIC / ASSESSOR TEMPLATE TEXT:\n{rubric_text}"
    )

    client = Anthropic(api_key=ANTHROPIC_API_KEY)
    resp = client.messages.create(
        model=GENERATION_MODEL,
        max_tokens=8000,
        system=SYSTEM_PROMPT,
        tools=[CASE_TOOL],
        tool_choice={"type": "tool", "name": "submit_case"},
        messages=[{"role": "user", "content": user_content}],
    )

    result = None
    for block in resp.content:
        if block.type == "tool_use" and block.name == "submit_case":
            result = block.input["case"]
            break
    if result is None:
        print("ERROR: model did not return a structured case")
        sys.exit(1)
    if isinstance(result, str):
        try:
            result = json.loads(result)
        except json.JSONDecodeError:
            hint = " (response was truncated — try again)" if resp.stop_reason == "max_tokens" else ""
            print(f"ERROR: model returned a malformed case{hint}")
            sys.exit(1)
    if not isinstance(result, dict):
        print(f"ERROR: model returned a case of unexpected type {type(result).__name__}")
        sys.exit(1)

    result.setdefault("discipline", args.discipline)
    result.setdefault("exam_domains", exam_domains)
    if not result.get("tasks"):
        result["tasks"] = [
            {"label": result["door_stem"][:120], "recommended_minutes": result.get("station_time_sec", 600) // 60}
        ]
    try:
        result["media"] = find_media_for_case(result)
    except Exception:
        result["media"] = []
    try:
        result["checklist_refs"] = find_checklists_for_case(result)
    except Exception:
        result["checklist_refs"] = []

    GENERATED_DIR.mkdir(parents=True, exist_ok=True)
    out_path = GENERATED_DIR / f"{args.id}.json"
    out_path.write_text(json.dumps(result, indent=2))
    print(f"Wrote {out_path}")
    print(
        "Review it for clinical accuracy and unambiguous detection strings, then run:\n"
        f"  python pipeline/import_case.py {out_path.name}"
    )


if __name__ == "__main__":
    main()
