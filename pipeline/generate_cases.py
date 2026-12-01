"""
Generate new OSCE case JSON files from exemplar cases + weighted weakness analysis (peer
feedback sheets + in-app history — see app/analytics.py), for human review before entering the
live case bank.

Usage:
    python pipeline/generate_cases.py --count 5
    python pipeline/generate_cases.py --count 3 --domain endocrine --station-type physical_exam
    python pipeline/generate_cases.py --count 5 --skip-guidance

Reads:
  - pipeline/inputs/exemplars/  (*.json case files, and/or *.pdf/*.txt rubric material)
  - app/analytics.py's generation_guidance_text() (peer feedback sheets in pipeline/inputs/feedback/
    parsed via app/peer_feedback.py, blended with in-app session history)

Writes draft case JSON files to pipeline/generated_cases/ — NOT into cases/. Every generated
case must be manually reviewed (clinical accuracy + unambiguous detection strings) and then
copied into cases/ with pipeline/import_case.py before it enters the live bank.
"""
import argparse
import json
import random
import sys

from anthropic import Anthropic

from app.analytics import generation_guidance_text, weighted_exam_domains
from app.checklist_match import find_checklists_for_case
from app.media_match import find_media_for_case
from pipeline.pdf_utils import extract_text, load_all_texts
from pipeline.pipeline_config import (
    ANTHROPIC_API_KEY,
    CASE_SCHEMA_REFERENCE,
    DISCIPLINE_POOL,
    EXAM_DOMAIN_POOL,
    EXEMPLARS_DIR,
    GENERATED_DIR,
    GENERATION_MODEL,
)

SYSTEM_PROMPT = f"""You generate new OSCE (clinical exam) practice case specs for a voice-first
simulator. You will be given exemplar cases and/or reference rubric material.

CRITICAL: the exemplar material tells you HOW RIGOROUS the checklist hierarchy should be — how
many tasks, how many sections per task, how many graded bullets per section, how strict and
specific the `detection` wording is. It is a calibration reference for FORMAT AND RIGOR ONLY.

It is NOT content to reuse. Do not reuse the exemplar's clinical scenario, presenting complaint,
patient demographics, domain, procedure, or task structure. If the exemplar is a lumbar puncture
consent station, your generated case must NOT also be about a lumbar puncture, meningitis, or
procedural consent unless the caller explicitly asked for that domain/station_type. Treat every
generation request as an opportunity to draw from the full breadth of real OSCE case topics
(cardiology, respiratory, endocrine, gastroenterology, neurology, renal, rheumatology,
haematology, infectious diseases, psychiatry, dermatology, ENT, ophthalmology, obstetrics and
gynaecology, paediatrics, geriatrics, toxicology, orthopaedics, urology, ethics/communication,
breaking bad news, procedural consent for a variety of procedures, medication counselling, acute
deterioration/triage reasoning, examiner-led data interpretation) — a real OSCE bank spans all of
these, and a generation tool that keeps returning the same scenario is useless for practice.

If a "cases already seen recently" list is provided, the new case(s) must be clearly different
in domain, presenting complaint, and task from every case on that list — no near-duplicates.

{CASE_SCHEMA_REFERENCE}

If a "priority guidance" section is provided, bias the domain/station_type/technique choices of
the generated cases toward it, but every case must still be clinically coherent on its own.

You must respond by calling the `submit_cases` tool exactly once with ALL requested cases.
"""

CASES_TOOL = {
    "name": "submit_cases",
    "description": "Submit the generated OSCE case specs.",
    "input_schema": {
        "type": "object",
        "properties": {
            "cases": {
                "type": "array",
                "items": {"type": "object"},
                "description": "Array of complete case JSON objects following the schema exactly.",
            }
        },
        "required": ["cases"],
    },
}


def load_exemplars() -> tuple[list[dict], str]:
    json_cases = []
    other_text_parts = []
    if not EXEMPLARS_DIR.exists():
        return json_cases, ""
    for path in sorted(EXEMPLARS_DIR.iterdir()):
        if path.suffix.lower() == ".json":
            try:
                json_cases.append(json.loads(path.read_text()))
            except json.JSONDecodeError as e:
                print(f"WARNING: skipping invalid exemplar JSON {path.name}: {e}")
        elif path.suffix.lower() in (".pdf", ".txt", ".md"):
            other_text_parts.append(f"=== {path.name} ===\n{extract_text(path)}")
    return json_cases, "\n\n".join(other_text_parts)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--count", type=int, default=3)
    parser.add_argument("--domain", type=str, default=None)
    parser.add_argument("--station-type", type=str, default=None)
    parser.add_argument("--discipline", type=str, default=None, choices=DISCIPLINE_POOL)
    parser.add_argument(
        "--exam-domains", type=str, default=None,
        help=f"comma-separated, exactly 3 of: {EXAM_DOMAIN_POOL}",
    )
    parser.add_argument("--skip-guidance", action="store_true", help="ignore weakness-analysis guidance for this run")
    args = parser.parse_args()

    discipline = args.discipline or random.choice(DISCIPLINE_POOL)
    exam_domains = (
        [d.strip() for d in args.exam_domains.split(",")]
        if args.exam_domains
        else weighted_exam_domains(3)
    )

    json_exemplars, exemplar_text = load_exemplars()
    if not json_exemplars and not exemplar_text:
        print(
            f"No exemplar material found in {EXEMPLARS_DIR}. Add example case JSON files "
            "and/or rubric PDFs/text there, then re-run."
        )
        sys.exit(1)

    print(f"Loaded {len(json_exemplars)} JSON exemplar case(s).")

    prompt_parts = [f"Generate {args.count} new case(s)."]
    if args.domain:
        prompt_parts.append(f"Target domain: {args.domain}.")
    if args.station_type:
        prompt_parts.append(f"Target station_type: {args.station_type}.")
    prompt_parts.append(f"Target discipline (one of the 8 exam rooms): {discipline}.")
    prompt_parts.append(
        f"Target exam_domains (exactly these 3, every checklist item's domain field must be one "
        f"of these): {exam_domains}."
    )
    if args.count > 1:
        prompt_parts.append(
            "Each of the requested cases should still use the same discipline/exam_domains "
            "above, but must be clearly different from each other in clinical domain, "
            "presenting complaint, and task."
        )

    if json_exemplars:
        prompt_parts.append(
            "EXEMPLAR CASES (match this style/difficulty/checklist granularity):\n"
            + json.dumps(json_exemplars, indent=2)
        )
    if exemplar_text:
        prompt_parts.append(f"REFERENCE RUBRIC MATERIAL:\n{exemplar_text}")

    if not args.skip_guidance:
        guidance = generation_guidance_text()
        if guidance:
            prompt_parts.append(guidance)
        else:
            print("(No weakness-analysis guidance available yet — no peer feedback/in-app sessions parsed. Continuing without it.)")

    existing_ids = [c["id"] for c in json_exemplars if "id" in c]
    prompt_parts.append(
        f"Do not reuse these existing ids: {existing_ids}. Use the naming pattern "
        "'<domain>-<shortname>-<NN>'."
    )

    client = Anthropic(api_key=ANTHROPIC_API_KEY)
    resp = client.messages.create(
        model=GENERATION_MODEL,
        max_tokens=16000,
        system=SYSTEM_PROMPT,
        tools=[CASES_TOOL],
        tool_choice={"type": "tool", "name": "submit_cases"},
        messages=[{"role": "user", "content": "\n\n".join(prompt_parts)}],
    )

    result = None
    for block in resp.content:
        if block.type == "tool_use" and block.name == "submit_cases":
            result = block.input
            break
    if result is None:
        print("ERROR: model did not return structured cases")
        sys.exit(1)

    GENERATED_DIR.mkdir(parents=True, exist_ok=True)
    written = []
    for case in result["cases"]:
        if isinstance(case, str):
            try:
                case = json.loads(case)
            except json.JSONDecodeError:
                print(f"WARNING: skipping a malformed (stringified) case in the response{' — response was truncated, try --count with fewer cases' if resp.stop_reason == 'max_tokens' else ''}")
                continue
        if not isinstance(case, dict):
            print(f"WARNING: skipping a case of unexpected type {type(case).__name__}")
            continue
        case.setdefault("discipline", discipline)
        case.setdefault("exam_domains", exam_domains)
        if not case.get("tasks"):
            case["tasks"] = [
                {"label": case["door_stem"][:120], "recommended_minutes": case.get("station_time_sec", 600) // 60}
            ]
        try:
            case["media"] = find_media_for_case(case)
        except Exception:
            case["media"] = []
        try:
            case["checklist_refs"] = find_checklists_for_case(case)
        except Exception:
            case["checklist_refs"] = []
        case_id = case.get("id", "unnamed-case")
        out_path = GENERATED_DIR / f"{case_id}.json"
        out_path.write_text(json.dumps(case, indent=2))
        written.append(out_path)

    print(f"\nWrote {len(written)} draft case(s) to {GENERATED_DIR}:")
    for p in written:
        print(f"  - {p.name}")
    print(
        "\nNext step: review each draft for clinical accuracy and unambiguous `detection` "
        "strings, then run:\n  python pipeline/import_case.py <filename.json>\nto add it to the live case bank."
    )


if __name__ == "__main__":
    main()
