"""
Converts real physical-exam checklist/marksheet PDFs (pipeline/inputs/physicalexams/*.pdf) into
Checklist Helper JSON files (checklists/*.json), following the same "read the whole PDF as a
native vision document" approach as app/peer_feedback.py — these marksheets are printed forms
with grouped/tiered criteria, not flat text, so plain pypdf extraction would flatten the
structure the model needs to preserve.

Writes directly to checklists/ (the file-as-source-of-truth directory, same as manual edits or
the in-app checklist editor) since these are a non-critical study aid, not graded content —
review/tweak by hand afterwards same as any other checklist file.

Usage:
    python pipeline/pdf_to_checklist.py
    python pipeline/pdf_to_checklist.py --file "Abdominal Physical Examination Checklist and Marksheet.pdf"
    python pipeline/pdf_to_checklist.py --overwrite   # regenerate even if a checklist with that id exists
"""
import argparse
import base64
import json
import re
import sys
from pathlib import Path

from anthropic import Anthropic

from app.checklist_helper import CHECKLISTS_DIR, write_checklist_file
from pipeline.pipeline_config import ANTHROPIC_API_KEY, GENERATION_MODEL

INPUT_DIR = Path(__file__).parent / "inputs" / "physicalexams"

SYSTEM_PROMPT = """You convert a real OSCE physical-examination checklist/marksheet PDF into a
Checklist Helper JSON file for a voice-first OSCE practice simulator. The candidate flicks to
this mid-station as a structure aid, so it must be COMPREHENSIVE and faithful to the source
document — extract every distinct examination step/finding printed on the form, don't summarize
or drop items to save space.

Target schema:
{
  "id": "physicalexam_<short_snake_case_name>",
  "name": "Physical Examination — <Human Readable Name>",
  "type": "structured",
  "trigger_keywords": [...],
  "items": [ ...Item... ]
}

Item schema is RECURSIVE, and each entry is EITHER a plain string (a leaf finding/step with no
children) OR an object {"label": str, "letter"?: str, "items"?: [Item, ...]}. Nest naturally the
way the source document groups things — e.g. a top-level examination phase ("Peripheries",
"Inspection", "Palpation", "Special tests") containing body-region sub-groups, each containing
the specific findings/maneuvers checked for. Keep nesting to 2-3 levels deep for legibility: don't
create a 5-level-deep tree, but don't flatten a genuinely grouped structure into one long list
either.

Use `letter` fields only where the source document itself uses a lettered/numbered top-level
sequence (e.g. an I-G-P-A-P-A style approach) — most marksheets won't have this, and that's fine,
just omit `letter` and use `label` only.

`type` is always "structured" for these (always-expanded tree, not click-to-reveal — a physical
exam approach should be visible in full, not hidden behind a tap).

`trigger_keywords`: 6-12 lowercase keywords/phrases a candidate's door stem or task might contain
that should surface this checklist — the exam name and its synonyms, the body region, and the
main conditions/presentations this exam is typically performed for.

`id`: lowercase snake_case, prefixed `physicalexam_`, derived from the exam's actual name (not
the filename) — e.g. "physicalexam_cranial_nerves", "physicalexam_knee_ankle".

You must respond by calling the `submit_checklist` tool exactly once.
"""

CHECKLIST_TOOL = {
    "name": "submit_checklist",
    "description": "Submit the converted physical exam checklist JSON.",
    "input_schema": {
        "type": "object",
        "properties": {
            "id": {"type": "string"},
            "name": {"type": "string"},
            "type": {"type": "string", "enum": ["structured"]},
            "trigger_keywords": {"type": "array", "items": {"type": "string"}},
            "items": {
                "type": "array",
                "description": "Recursive Item[] — see system prompt for the Item = str | {label, letter?, items?} shape.",
                "items": {},
            },
        },
        "required": ["id", "name", "type", "trigger_keywords", "items"],
    },
}


def _client() -> Anthropic:
    return Anthropic(api_key=ANTHROPIC_API_KEY)


def convert_one(path: Path) -> dict:
    pdf_b64 = base64.b64encode(path.read_bytes()).decode("ascii")
    resp = _client().messages.create(
        model=GENERATION_MODEL,
        max_tokens=8000,
        system=SYSTEM_PROMPT,
        tools=[CHECKLIST_TOOL],
        tool_choice={"type": "tool", "name": "submit_checklist"},
        messages=[
            {
                "role": "user",
                "content": [
                    {
                        "type": "document",
                        "source": {"type": "base64", "media_type": "application/pdf", "data": pdf_b64},
                    },
                    {"type": "text", "text": f"Convert this physical exam checklist/marksheet ({path.name}) now."},
                ],
            }
        ],
    )
    for block in resp.content:
        if block.type == "tool_use" and block.name == "submit_checklist":
            checklist = block.input
            checklist["id"] = re.sub(r"[^a-z0-9_]", "", checklist["id"].lower().replace(" ", "_").replace("-", "_"))
            if not checklist["id"].startswith("physicalexam_"):
                checklist["id"] = "physicalexam_" + checklist["id"]
            return checklist
    raise RuntimeError(f"Model did not return a structured checklist for {path.name}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--file", type=str, default=None, help="convert only this one filename in the input dir")
    parser.add_argument("--overwrite", action="store_true", help="regenerate even if checklists/<id>.json already exists")
    args = parser.parse_args()

    if not INPUT_DIR.exists():
        print(f"No input dir at {INPUT_DIR}")
        sys.exit(1)

    paths = sorted(INPUT_DIR.glob("*.pdf"))
    if args.file:
        paths = [p for p in paths if p.name == args.file]
        if not paths:
            print(f"No file named {args.file!r} in {INPUT_DIR}")
            sys.exit(1)

    written = []
    for path in paths:
        print(f"Converting {path.name} ...")
        try:
            checklist = convert_one(path)
        except Exception as e:
            print(f"  FAILED: {e}")
            continue

        out_path = CHECKLISTS_DIR / f"{checklist['id']}.json"
        if out_path.exists() and not args.overwrite:
            print(f"  Skipping write: {out_path.name} already exists (use --overwrite to replace)")
            continue

        write_checklist_file(checklist)
        written.append(checklist["id"])
        print(f"  Wrote checklists/{checklist['id']}.json ({checklist['name']})")

    print(f"\nDone. {len(written)} checklist(s) written: {written}")
    print("Reload the live library with: curl -X POST http://localhost:8200/api/checklists/reload")


if __name__ == "__main__":
    main()
