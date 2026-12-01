"""
Promote a reviewed draft case from pipeline/generated_cases/ into the live cases/ bank.

Usage:
    python pipeline/import_case.py my-case-id.json
    python pipeline/import_case.py my-case-id.json --force   # overwrite if already in cases/

This does basic schema validation only. Clinical accuracy and detection-string quality must
already have been checked by a human before running this — that review step is non-negotiable
per the spec (a wrong/fuzzy detection string silently produces bad grading).
"""
import argparse
import json
import sys

from app.checklist_utils import validate_checklist
from pipeline.pipeline_config import CASES_DIR, GENERATED_DIR

REQUIRED_FIELDS = ["id", "domain", "station_type", "door_stem", "hidden_brief", "checklist"]


def validate(case: dict) -> list[str]:
    errors = []
    for field in REQUIRED_FIELDS:
        if field not in case:
            errors.append(f"missing required field '{field}'")
    errors.extend(validate_checklist(case.get("checklist", [])))
    return errors


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("filename", help="filename inside pipeline/generated_cases/")
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()

    src = GENERATED_DIR / args.filename
    if not src.exists():
        print(f"Not found: {src}")
        sys.exit(1)

    case = json.loads(src.read_text())
    errors = validate(case)
    if errors:
        print("Validation failed:")
        for e in errors:
            print(f"  - {e}")
        sys.exit(1)

    CASES_DIR.mkdir(parents=True, exist_ok=True)
    dest = CASES_DIR / f"{case['id']}.json"
    if dest.exists() and not args.force:
        print(f"{dest} already exists. Use --force to overwrite.")
        sys.exit(1)

    dest.write_text(json.dumps(case, indent=2))
    print(f"Imported into {dest}")
    print("Restart the app (or it will pick it up on next startup) to load it into the case bank.")


if __name__ == "__main__":
    main()
