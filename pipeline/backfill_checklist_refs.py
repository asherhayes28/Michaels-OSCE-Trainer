"""
One-off backfill: computes checklist_refs (app/checklist_match.py) for every case that doesn't
have it yet — mainly the ~130 curated past-exam-topic cases generated in bulk before that
matching step was wired into app/case_generation.py, which were silently falling back to loose
keyword-trigger matching in the Checklist Helper tab (showing the WHOLE library, dimmed, rather
than the genuinely relevant subset) — see the "wrong items ticking" bug report.

Usage:
    python pipeline/backfill_checklist_refs.py
"""
from app.checklist_match import find_checklists_for_case
from app.db import cases_missing_checklist_refs, update_case_checklist_refs


def main():
    pending = cases_missing_checklist_refs()
    if not pending:
        print("No cases missing checklist_refs.")
        return

    print(f"Backfilling checklist_refs for {len(pending)} case(s)...")
    for i, case in enumerate(pending, 1):
        try:
            refs = find_checklists_for_case(case)
        except Exception as e:
            print(f"[{i}/{len(pending)}] {case['id']}: FAILED ({e})")
            continue
        update_case_checklist_refs(case["id"], refs)
        label = ", ".join(r["id"] for r in refs) if refs else "(none)"
        print(f"[{i}/{len(pending)}] {case['id']}: {label}")

    print("Done.")


if __name__ == "__main__":
    main()
