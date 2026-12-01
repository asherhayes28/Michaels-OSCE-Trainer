import json
import logging

from app.checklist_utils import validate_checklist
from app.config import CASES_DIR
from app.db import get_conn, upsert_case
from app.media_library import resolve_media
from pipeline.pipeline_config import DISCIPLINE_POOL, EXAM_DOMAIN_POOL

logger = logging.getLogger("osce.case_loader")

REQUIRED_FIELDS = [
    "id",
    "domain",
    "station_type",
    "door_stem",
    "hidden_brief",
    "checklist",
    "discipline",
    "exam_domains",
    "tasks",
]


def validate_case(case: dict, source: str) -> list[str]:
    errors = []
    for field in REQUIRED_FIELDS:
        if field not in case:
            errors.append(f"{source}: missing required field '{field}'")

    discipline = case.get("discipline")
    if discipline is not None and discipline not in DISCIPLINE_POOL:
        errors.append(f"{source}: discipline '{discipline}' not in {DISCIPLINE_POOL}")

    exam_domains = case.get("exam_domains")
    allowed_domains = None
    if exam_domains is not None:
        if len(exam_domains) != 3 or any(d not in EXAM_DOMAIN_POOL for d in exam_domains):
            errors.append(f"{source}: exam_domains must be exactly 3 values from {EXAM_DOMAIN_POOL}, got {exam_domains}")
        else:
            allowed_domains = set(exam_domains)

    for task in case.get("tasks", []):
        if "label" not in task or "recommended_minutes" not in task:
            errors.append(f"{source}: task missing 'label' or 'recommended_minutes': {task}")

    for media in case.get("media", []):
        media_id = media.get("id")
        if resolve_media(media_id) is None:
            errors.append(f"{source}: media id '{media_id}' not found in manifest or vault index")
        if "reveal_condition" not in media:
            errors.append(f"{source}: media entry '{media_id}' missing 'reveal_condition'")

    for e in validate_checklist(case.get("checklist", []), allowed_domains):
        errors.append(f"{source}: {e}")
    return errors


def load_cases_from_disk() -> int:
    """Load every cases/*.json file into the DB. Returns count loaded."""
    CASES_DIR.mkdir(parents=True, exist_ok=True)
    count = 0
    with get_conn() as conn:
        for path in sorted(CASES_DIR.glob("*.json")):
            try:
                case = json.loads(path.read_text())
            except json.JSONDecodeError as e:
                logger.error("Skipping %s: invalid JSON (%s)", path.name, e)
                continue
            errors = validate_case(case, path.name)
            if errors:
                for e in errors:
                    logger.error(e)
                continue
            upsert_case(conn, case)
            count += 1
    logger.info("Loaded %d case(s) from %s", count, CASES_DIR)
    return count


def list_cases_summary() -> list[dict]:
    """Only saved cases show up in the picker — freshly live-generated, unsaved cases don't
    clutter the bank unless the user explicitly saves them after a session."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT id, domain, station_type, door_stem FROM cases WHERE saved = 1 ORDER BY id"
        ).fetchall()
        return [dict(r) for r in rows]
