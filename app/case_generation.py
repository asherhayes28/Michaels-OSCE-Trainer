"""
Live, in-app, on-demand case generation — a deliberate deviation from the spec's original
"offline pipeline + mandatory human review before it enters the bank" design. The tradeoff the
spec called out still applies: a wrong or fuzzy `detection` string here silently produces bad
grading, since there's no review step before you practice against it. This trades that safety
margin for high-volume fresh reps. Cases generated this way are NOT added to the picker's case
list unless explicitly saved (see app.db.mark_case_saved) — practicing one doesn't commit it to
the bank.

Reuses the same exemplar-driven generation prompt as pipeline/generate_cases.py so live-generated
cases stay aligned with the peer group's rubric style.
"""
import json
import logging
import random
import uuid

from anthropic import Anthropic

from app.analytics import generation_guidance_text, weighted_exam_domains
from app.db import discipline_coverage, recent_case_summaries
from app.checklist_match import find_checklists_for_case
from app.media_match import find_media_for_case
from pipeline.generate_cases import CASES_TOOL, SYSTEM_PROMPT, load_exemplars
from pipeline.pipeline_config import (
    ANTHROPIC_API_KEY,
    DISCIPLINE_POOL,
    DOMAIN_POOL,
    GENERATION_MODEL,
    STATION_TYPE_POOL,
)

logger = logging.getLogger("osce.case_generation")

_client = None


def client() -> Anthropic:
    global _client
    if _client is None:
        _client = Anthropic(api_key=ANTHROPIC_API_KEY)
    return _client


def _pick_discipline() -> str:
    """Bias toward whichever of the 8 exam rooms has the fewest cases so far, rather than
    leaving it to chance — this is what actually balances coverage across all 8 rooms over time,
    as opposed to just avoiding immediate repeats."""
    counts = discipline_coverage()
    min_count = min((counts.get(d, 0) for d in DISCIPLINE_POOL), default=0)
    least_covered = [d for d in DISCIPLINE_POOL if counts.get(d, 0) == min_count]
    return random.choice(least_covered)


def generate_one_case(
    domain: str | None = None,
    station_type: str | None = None,
    discipline: str | None = None,
    exam_domains: list[str] | None = None,
    topic_hint: str | None = None,
) -> dict:
    json_exemplars, exemplar_text = load_exemplars()
    if not json_exemplars and not exemplar_text:
        raise RuntimeError(
            "No exemplar material found in pipeline/inputs/exemplars/. Add at least one example "
            "case JSON or rubric PDF/text there before generating live cases."
        )

    recent = recent_case_summaries(limit=12)

    # If the caller didn't pin a domain/station_type, pick one ourselves at random rather than
    # leaving it to the model's judgement — left unconstrained, the model gravitates toward
    # whatever the exemplar material emphasizes (e.g. it kept regenerating the LP/meningitis
    # exemplar's own scenario). Bias away from domains seen in the last few generations too.
    # Skipped when a topic_hint is given — the topic itself dictates the clinical domain, and
    # forcing an unrelated random one would fight the instruction to stay faithful to it.
    if not domain and not topic_hint:
        recent_domains = {r["domain"] for r in recent[:6]}
        candidates = [d for d in DOMAIN_POOL if d not in recent_domains] or DOMAIN_POOL
        domain = random.choice(candidates)
    if not station_type:
        station_type = random.choice(STATION_TYPE_POOL)
    if not discipline:
        discipline = _pick_discipline()
    if not exam_domains:
        # Weighted toward domains the weakness analysis (peer feedback weighted higher, both
        # recency-decayed) currently flags as weak, rather than a uniform random pick.
        exam_domains = weighted_exam_domains(3)

    prompt_parts = ["Generate exactly 1 new case."]
    if topic_hint:
        prompt_parts.append(
            f"Base this case FAITHFULLY on this real past exam station topic: \"{topic_hint}\". "
            "Invent plausible specific details (patient demographics, vitals, exact history) "
            "consistent with that real topic — do not substitute a different presenting "
            "complaint or condition."
        )
    if domain:
        prompt_parts.append(f"Target domain: {domain}.")
    else:
        prompt_parts.append("Decide the `domain` field yourself based on the topic above.")
    prompt_parts.append(f"Target station_type: {station_type}.")
    prompt_parts.append(f"Target discipline (one of the 8 exam rooms): {discipline}.")
    prompt_parts.append(
        f"Target exam_domains (exactly these 3, every checklist item's domain field must be one "
        f"of these): {exam_domains}."
    )

    if json_exemplars:
        prompt_parts.append(
            "EXEMPLAR CASES (reference for FORMAT AND RIGOR ONLY — do not reuse their clinical "
            "content, scenario, or task):\n" + json.dumps(json_exemplars, indent=2)
        )
    if exemplar_text:
        prompt_parts.append(
            "REFERENCE RUBRIC MATERIAL (reference for FORMAT AND RIGOR ONLY — do not reuse its "
            f"clinical content, scenario, or task):\n{exemplar_text}"
        )

    if recent:
        prompt_parts.append(
            "CASES ALREADY SEEN RECENTLY (the new case must be clearly different in domain, "
            "presenting complaint, and task from every one of these):\n"
            + "\n".join(
                f"- [{r['domain']}/{r['station_type']}, {r.get('discipline')}] {r['door_stem'][:160]}"
                for r in recent
            )
        )

    guidance = generation_guidance_text()
    if guidance:
        prompt_parts.append(guidance)

    existing_ids = [c["id"] for c in json_exemplars if "id" in c]
    prompt_parts.append(
        f"Do not reuse these existing ids: {existing_ids}. Use the naming pattern "
        "'<domain>-<shortname>-<NN>'."
    )

    user_content = "\n\n".join(prompt_parts)
    case = None
    last_error = None
    max_attempts = 3
    for attempt in range(1, max_attempts + 1):
        try:
            case = _call_model_for_one_case(user_content)
            break
        except _MalformedCaseError as e:
            last_error = e
            logger.warning("Generation attempt %d/%d produced a malformed case: %s", attempt, max_attempts, e)
    if case is None:
        raise RuntimeError(str(last_error) or "Generation model repeatedly returned a malformed case")

    # Always force a fresh, guaranteed-unique id ourselves rather than trusting the model's
    # proposed id — it can (and did) collide with an existing bank/generated case, which turns
    # into an uncaught sqlite IntegrityError deep in the insert path.
    base_id = case.get("id") or f"{case.get('domain', 'case')}-generated"
    case["id"] = f"{base_id}-{uuid.uuid4().hex[:6]}"
    # Belt-and-braces: force our chosen discipline/exam_domains even if the model somehow
    # dropped or altered them, so downstream validation never fails on this.
    case["discipline"] = discipline
    case["exam_domains"] = exam_domains
    if not case.get("tasks"):
        case["tasks"] = [
            {"label": case["door_stem"][:120], "recommended_minutes": case.get("station_time_sec", 600) // 60}
        ]
    # Media is matched AFTER content generation, not during — content generation stays
    # voice/communication-first and is never told what media exists, so it can't contort a case
    # to fit available images. This searches the curated manifest + the personal vault and only
    # attaches something on a genuinely confident, specific match.
    try:
        case["media"] = find_media_for_case(case)
    except Exception:
        case["media"] = []
    # Same principle for the Checklist Helper library — matched after the fact so which
    # mnemonics/exam checklists exist has no influence on what content gets generated.
    try:
        case["checklist_refs"] = find_checklists_for_case(case)
    except Exception:
        case["checklist_refs"] = []
    return case


class _MalformedCaseError(Exception):
    pass


def _call_model_for_one_case(user_content: str) -> dict:
    resp = client().messages.create(
        model=GENERATION_MODEL,
        max_tokens=16000,
        temperature=1.0,
        system=SYSTEM_PROMPT,
        tools=[CASES_TOOL],
        tool_choice={"type": "tool", "name": "submit_cases"},
        messages=[{"role": "user", "content": user_content}],
    )

    for block in resp.content:
        if block.type == "tool_use" and block.name == "submit_cases":
            cases = block.input.get("cases") or []
            if not cases:
                raise _MalformedCaseError("Generation model returned no cases")
            case = cases[0]
            if isinstance(case, str):
                # The model occasionally stringifies the case object instead of nesting it
                # properly in the tool call.
                try:
                    case = json.loads(case)
                except json.JSONDecodeError:
                    hint = " (response was truncated)" if resp.stop_reason == "max_tokens" else ""
                    raise _MalformedCaseError(f"model returned a malformed case{hint}")
            if not isinstance(case, dict):
                raise _MalformedCaseError(f"model returned a case of type {type(case).__name__}, expected an object")
            return case

    raise _MalformedCaseError("model did not return structured output")
