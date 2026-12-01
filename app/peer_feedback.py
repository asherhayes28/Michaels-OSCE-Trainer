"""
Parses real peer-group OSCE assessment sheets (pipeline/inputs/feedback/*.pdf) into structured,
queryable data. These are scanned/handwritten forms — circled ratings (Clear Fail / Borderline
Fail / Borderline Pass / Clear Pass), ticked criteria, handwritten comments — so plain text
extraction (pypdf) would miss almost everything that matters. Instead the whole PDF is sent to
Claude as a native vision document so it can actually read the handwriting and circles.

Filenames are expected as `YYYYMMDD_Topic.pdf` — the date is taken from the filename (reliable)
rather than any handwritten date field (frequently missing or ambiguous).
"""
import base64
import json
import logging
import re
from pathlib import Path

from anthropic import Anthropic

from app.config import ANTHROPIC_API_KEY
from app.db import insert_peer_feedback_session, parsed_feedback_files
from pipeline.pipeline_config import EXAM_DOMAIN_POOL, FEEDBACK_DIR, GENERATION_MODEL

logger = logging.getLogger("osce.peer_feedback")

_client = None

RATING_SCALE = {
    "clear_fail": 0.0,
    "borderline_fail": 1.0,
    "borderline_pass": 2.0,
    "clear_pass": 3.0,
}

FILENAME_RE = re.compile(r"^(\d{8})_(.+)$")


def client() -> Anthropic:
    global _client
    if _client is None:
        _client = Anthropic(api_key=ANTHROPIC_API_KEY)
    return _client


def _humanize_topic(stem: str) -> str:
    s = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", stem)
    s = re.sub(r"[_\-]+", " ", s).strip()
    return s


def _parse_filename(path: Path) -> tuple[str, str]:
    """Returns (iso_date, topic). Falls back to file mtime and raw stem if the name doesn't
    match the expected YYYYMMDD_Topic pattern."""
    m = FILENAME_RE.match(path.stem)
    if m:
        raw_date, raw_topic = m.groups()
        iso_date = f"{raw_date[0:4]}-{raw_date[4:6]}-{raw_date[6:8]}"
        return iso_date, _humanize_topic(raw_topic)
    import datetime

    mtime = datetime.datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d")
    return mtime, _humanize_topic(path.stem)


EXTRACT_TOOL = {
    "name": "submit_feedback_extraction",
    "description": "Submit structured data read from a scanned OSCE assessment sheet.",
    "input_schema": {
        "type": "object",
        "properties": {
            "discipline": {
                "type": "string",
                "description": "The discipline/room written on the form (e.g. 'Paeds', 'Medicine'), or null if blank",
            },
            "domain_ratings": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "original_label": {"type": "string", "description": "the label as written, e.g. 'Hx', 'Domain 1', 'Dx'"},
                        "domain": {
                            "type": "string",
                            "enum": EXAM_DOMAIN_POOL,
                            "description": "closest matching canonical domain for this rated row",
                        },
                        "rating": {
                            "type": "string",
                            "enum": ["clear_fail", "borderline_fail", "borderline_pass", "clear_pass", "not_marked"],
                            "description": "which option is circled/selected; not_marked if none is clearly indicated",
                        },
                        "comments": {"type": "string", "description": "any handwritten comment for this domain row, or empty string"},
                    },
                    "required": ["original_label", "domain", "rating", "comments"],
                },
            },
            "global_rating": {
                "type": "string",
                "enum": ["clear_fail", "borderline_fail", "borderline_pass", "clear_pass", "not_marked"],
            },
            "weaknesses": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Concise, specific deficiencies: any 'Unsatisfactory' criteria that appear ticked/circled/underlined, plus anything the free-text or comments call out as missed, wrong, or needing improvement.",
            },
            "strengths": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Concise, specific things done well: any 'Satisfactory'/'Exceeds Expectation' criteria clearly marked, plus positive free-text comments.",
            },
            "free_text_feedback": {
                "type": "string",
                "description": "The handwritten free-text feedback, transcribed as faithfully as legible.",
            },
        },
        "required": ["domain_ratings", "global_rating", "weaknesses", "strengths", "free_text_feedback"],
    },
}

SYSTEM_PROMPT = """You read a scanned/handwritten OSCE (clinical exam) peer-assessment sheet and
extract its content into structured data. These forms have printed rubric text (criteria under
"Unsatisfactory" / "Satisfactory" / "Exceeds Expectation" headings) plus handwritten marks:
circled ratings, ticks/checkmarks/strikethroughs next to specific criteria, and free-text
comments. Read the actual marks carefully — a rating is "selected" if it's circled, boxed, or
otherwise visually distinguished from the other options, not just because it's printed on the
page.

Not every sheet has an explicit circled rating. When a domain or global rating box is blank,
INFER the most likely rating from whatever qualitative evidence is present instead of defaulting
to "not_marked": which specific criteria are ticked/crossed under Unsatisfactory vs Satisfactory
vs Exceeds Expectation, the tone and content of free-text comments (e.g. "well done, thorough"
implies at least borderline pass; "missed several key red flags" implies fail-range; a mix of
solid fundamentals with one flagged gap implies borderline), and whether critical/safety items
were met. Only use "not_marked" when the sheet is genuinely too sparse to support any reasonable
inference (e.g. completely blank with no comments at all). An inferred rating should still be
your honest best estimate — don't default to a middling "borderline pass" just to hedge.

For domain_ratings: map whatever domain labels are written (e.g. "Hx", "Dx", "Mx", "Domain 1",
"Communication") to the closest canonical exam domain. Common mappings: Hx/History → history_taking;
Dx/Diagnosis/Examination Interpretation → problem_formation or examination depending on content;
Mx/Management → management; explicit communication-focused rows → communication.

You must respond by calling the `submit_feedback_extraction` tool exactly once.
"""


def _extract_one(path: Path) -> dict:
    pdf_b64 = base64.b64encode(path.read_bytes()).decode("ascii")

    resp = client().messages.create(
        model=GENERATION_MODEL,
        max_tokens=2000,
        system=SYSTEM_PROMPT,
        tools=[EXTRACT_TOOL],
        tool_choice={"type": "tool", "name": "submit_feedback_extraction"},
        messages=[
            {
                "role": "user",
                "content": [
                    {
                        "type": "document",
                        "source": {
                            "type": "base64",
                            "media_type": "application/pdf",
                            "data": pdf_b64,
                        },
                    },
                    {
                        "type": "text",
                        "text": "Extract this OSCE assessment sheet's content now.",
                    },
                ],
            }
        ],
    )

    for block in resp.content:
        if block.type == "tool_use" and block.name == "submit_feedback_extraction":
            return block.input

    raise RuntimeError(f"Model did not return structured extraction for {path.name}")


def scan_and_parse_new_files() -> list[str]:
    """Parses every feedback PDF not already in the DB. Returns filenames newly parsed."""
    if not FEEDBACK_DIR.exists():
        return []

    already_parsed = parsed_feedback_files()
    newly_parsed = []

    for path in sorted(FEEDBACK_DIR.glob("*.pdf")):
        if path.name in already_parsed:
            continue
        session_date, topic = _parse_filename(path)
        try:
            extracted = _extract_one(path)
        except Exception:
            logger.exception("Failed to parse feedback file %s", path.name)
            continue

        domain_ratings = extracted.get("domain_ratings", [])
        for dr in domain_ratings:
            dr["rating_score"] = RATING_SCALE.get(dr.get("rating"))

        global_rating = extracted.get("global_rating")
        record = {
            "source_file": path.name,
            "session_date": session_date,
            "topic": topic,
            "discipline": extracted.get("discipline"),
            "domain_ratings": domain_ratings,
            "global_rating": global_rating,
            "global_rating_score": RATING_SCALE.get(global_rating),
            "weaknesses": extracted.get("weaknesses", []),
            "strengths": extracted.get("strengths", []),
            "free_text_feedback": extracted.get("free_text_feedback", ""),
        }
        insert_peer_feedback_session(record)
        newly_parsed.append(path.name)
        logger.info("Parsed peer feedback: %s (%s, global=%s)", path.name, topic, global_rating)

    return newly_parsed
