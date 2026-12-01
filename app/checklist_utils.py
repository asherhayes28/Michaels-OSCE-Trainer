"""
Checklist shape: a case's `checklist` is a list of SECTIONS (mirrors the row-groups in real
assessor rubrics, e.g. "Intro" / "Procedure" / "Risks" under a task), each containing leaf
ITEMS that are what's actually graded against the transcript.

section = {
    "id": "t1-intro",
    "task": "Task 1 - Consent for lumbar puncture",   # which numbered station task this belongs to
    "section": "Intro",                                # the rubric row heading
    "domain": "communication",                         # used for per-domain % breakdown
    "items": [
        {"id": "t1-intro-1", "item": "...", "detection": "...", "weight": 1, "critical": false},
        ...
    ],
}
"""


def flatten_items(checklist: list[dict]) -> list[dict]:
    """Return every leaf item annotated with its parent task/section/domain."""
    flat = []
    for section in checklist:
        for item in section.get("items", []):
            flat.append(
                {
                    **item,
                    "task": section.get("task"),
                    "section": section.get("section"),
                    "domain": item.get("domain", section.get("domain")),
                }
            )
    return flat


_VERDICT_VALUE = {"satisfied": 1.0, "partial": 0.5, "not_satisfied": 0.0}


def compute_scores(checklist: list[dict], verdicts_by_id: dict) -> dict:
    """Deterministically compute overall/per-domain/per-section weighted percentages and the
    critical-missed list from raw verdicts, rather than trusting the grading model's own
    arithmetic over a nested checklist (LLMs are unreliable at that kind of aggregate math,
    especially across many items) — the model only needs to produce per-item verdicts/evidence."""
    domain_totals: dict[str, float] = {}
    domain_earned: dict[str, float] = {}
    sections = []
    overall_total = 0.0
    overall_earned = 0.0
    critical_missed = []

    for section in checklist:
        sec_total = 0.0
        sec_earned = 0.0
        items_out = []
        for item in section.get("items", []):
            weight = item.get("weight", 1)
            v = verdicts_by_id.get(item["id"], {})
            verdict = v.get("verdict", "not_satisfied")
            earned = weight * _VERDICT_VALUE.get(verdict, 0.0)
            critical = item.get("critical", False)

            sec_total += weight
            sec_earned += earned
            overall_total += weight
            overall_earned += earned

            domain = item.get("domain", section.get("domain"))
            domain_totals[domain] = domain_totals.get(domain, 0.0) + weight
            domain_earned[domain] = domain_earned.get(domain, 0.0) + earned

            if critical and verdict != "satisfied":
                critical_missed.append(item["id"])

            items_out.append(
                {
                    "id": item["id"],
                    "item": item.get("item"),
                    "critical": critical,
                    "verdict": verdict,
                    "evidence": v.get("evidence", ""),
                }
            )

        sections.append(
            {
                "id": section.get("id"),
                "task": section.get("task"),
                "section": section.get("section"),
                "pct": round(100 * sec_earned / sec_total, 1) if sec_total else 0.0,
                "items": items_out,
            }
        )

    per_domain_pct = {
        d: round(100 * domain_earned[d] / domain_totals[d], 1)
        for d in domain_totals
        if domain_totals[d]
    }
    overall_pct = round(100 * overall_earned / overall_total, 1) if overall_total else 0.0

    return {
        "overall_pct": overall_pct,
        "per_domain_pct": per_domain_pct,
        "critical_missed": critical_missed,
        "sections": sections,
    }


def validate_checklist(checklist: list[dict], allowed_domains: set[str] | None = None) -> list[str]:
    errors = []
    seen_ids = set()
    for section in checklist:
        for key in ("id", "task", "section", "items"):
            if key not in section:
                errors.append(f"checklist section missing '{key}': {section.get('id', section)}")
        for item in section.get("items", []):
            for key in ("id", "item", "detection", "weight", "critical"):
                if key not in item:
                    errors.append(f"checklist item missing '{key}': {item}")
            item_id = item.get("id")
            if item_id in seen_ids:
                errors.append(f"duplicate checklist item id: {item_id}")
            seen_ids.add(item_id)
            if allowed_domains is not None:
                domain = item.get("domain", section.get("domain"))
                if domain not in allowed_domains:
                    errors.append(
                        f"checklist item '{item_id}' domain '{domain}' is not one of the case's "
                        f"exam_domains {sorted(allowed_domains)}"
                    )
    return errors
