import asyncio
import json
import logging
import time

from app.checklist_utils import compute_scores
from app.config import WRAP_UP_PHRASES
from app.db import get_conn, mark_curated_topic_practiced_by_case, now_iso, row_to_case
from app import roleplay, voice, grading

logger = logging.getLogger("osce.session")


class SessionState:
    def __init__(self, session_id: str, case: dict, voice_enabled: bool = True):
        self.session_id = session_id
        self.case = case
        self.voice_enabled = voice_enabled
        self.phase = "reading"  # reading -> station -> locked
        self.turns: list[dict] = []  # {speaker, text, timestamp}
        self.reading_deadline: float | None = None
        self.station_deadline: float | None = None
        self.timer_task: asyncio.Task | None = None
        self.lock = asyncio.Lock()
        self.ws = None
        self.voice_id = voice.pick_voice_id(case.get("persona", ""), case.get("door_stem", ""))
        # Who the roleplay model is currently embodying. Real stations often switch mid-station
        # (e.g. a consent conversation with the patient, then examiner Q&A on problem
        # formulation/management) — the candidate flips this explicitly rather than relying on
        # the model to infer a scene change from ambiguous natural language.
        self.target = "examiner" if case.get("station_type") == "examiner_qa" else "patient"
        # Predictive response cache (app/qa_cache.py) — populated in the background during the
        # reading window so common questions can be answered without a live model round-trip.
        # None until the background build finishes; checked defensively wherever it's used.
        self.qa_cache: list[dict] | None = None

    def next_turn_index(self) -> int:
        return len(self.turns)

    def add_turn(self, speaker: str, text: str):
        self.turns.append({"speaker": speaker, "text": text, "timestamp": now_iso()})

    def contains_wrap_up(self, text: str) -> bool:
        lowered = text.lower()
        return any(phrase in lowered for phrase in WRAP_UP_PHRASES)


SESSIONS: dict[str, SessionState] = {}


def create_session(case_id: str, voice_enabled: bool = True) -> tuple[str, dict]:
    from app.db import new_id

    with get_conn() as conn:
        row = conn.execute("SELECT * FROM cases WHERE id = ?", (case_id,)).fetchone()
        if row is None:
            raise ValueError(f"Unknown case_id: {case_id}")
        case = row_to_case(row)
        session_id = new_id()
        conn.execute(
            "INSERT INTO sessions (id, case_id, started_at, status) VALUES (?, ?, ?, 'in_progress')",
            (session_id, case_id, now_iso()),
        )
    SESSIONS[session_id] = SessionState(session_id, case, voice_enabled=voice_enabled)
    return session_id, case


def public_case_view(case: dict, is_past_case: bool = False) -> dict:
    """What the client is allowed to see before/during the station: no hidden_brief, no checklist."""
    return {
        "id": case["id"],
        "domain": case["domain"],
        "station_type": case["station_type"],
        "door_stem": case["door_stem"],
        "reading_time_sec": case["reading_time_sec"],
        "station_time_sec": case["station_time_sec"],
        "discipline": case.get("discipline"),
        "exam_domains": case.get("exam_domains", []),
        "tasks": case.get("tasks", []),
        "is_past_case": is_past_case,
        # Reveal condition text only (e.g. "candidate asks to see the ECG") — never the caption,
        # which would spoil the finding. Lets the frontend show a guaranteed on-demand "Media"
        # tab instead of relying solely on the roleplay model noticing it should reveal something.
        "media": [{"id": m["id"], "reveal_condition": m.get("reveal_condition", "")} for m in case.get("media", [])],
    }


async def persist_turns(session_id: str, turns: list[dict]):
    with get_conn() as conn:
        conn.execute("DELETE FROM transcript_turns WHERE session_id = ?", (session_id,))
        for i, t in enumerate(turns):
            conn.execute(
                "INSERT INTO transcript_turns (session_id, turn_index, speaker, text, timestamp) "
                "VALUES (?, ?, ?, ?, ?)",
                (session_id, i, t["speaker"], t["text"], t["timestamp"]),
            )


async def run_grading(state: SessionState) -> dict:
    checklist = state.case["checklist"]
    result = grading.grade_session(checklist, state.turns)

    verdicts_by_id = {v["checklist_item_id"]: v for v in result["verdicts"]}
    scores = compute_scores(checklist, verdicts_by_id)

    with get_conn() as conn:
        conn.execute(
            "UPDATE sessions SET ended_at = ?, status = 'completed', station_time_used_sec = ? "
            "WHERE id = ?",
            (now_iso(), _station_elapsed(state), state.session_id),
        )
        conn.execute(
            "INSERT INTO grading_results (session_id, overall_pct, critical_missed, "
            "per_domain_pct, remember_list, graded_at) VALUES (?, ?, ?, ?, ?, ?)",
            (
                state.session_id,
                scores["overall_pct"],
                json.dumps(scores["critical_missed"]),
                json.dumps(scores["per_domain_pct"]),
                json.dumps(result["remember_list"]),
                now_iso(),
            ),
        )
        for v in result["verdicts"]:
            conn.execute(
                "INSERT INTO checklist_verdicts (session_id, checklist_item_id, verdict, "
                "evidence_text) VALUES (?, ?, ?, ?)",
                (state.session_id, v["checklist_item_id"], v["verdict"], v.get("evidence", "")),
            )

    await persist_turns(state.session_id, state.turns)
    mark_curated_topic_practiced_by_case(state.case["id"])

    return {
        "overall_pct": scores["overall_pct"],
        "per_domain_pct": scores["per_domain_pct"],
        "critical_missed": scores["critical_missed"],
        "remember_list": result["remember_list"],
        "sections": scores["sections"],
    }


def _station_elapsed(state: SessionState) -> int:
    if state.station_deadline is None:
        return 0
    total = state.case["station_time_sec"]
    remaining = max(0, state.station_deadline - time.monotonic())
    return int(total - remaining)


def get_stored_report(session_id: str) -> dict | None:
    with get_conn() as conn:
        gr = conn.execute(
            "SELECT * FROM grading_results WHERE session_id = ? ORDER BY id DESC LIMIT 1",
            (session_id,),
        ).fetchone()
        if gr is None:
            return None
        verdicts = conn.execute(
            "SELECT * FROM checklist_verdicts WHERE session_id = ?", (session_id,)
        ).fetchall()
        case_row = conn.execute(
            "SELECT c.* FROM cases c JOIN sessions s ON s.case_id = c.id WHERE s.id = ?",
            (session_id,),
        ).fetchone()
        case = row_to_case(case_row)
        verdicts_by_id = {
            v["checklist_item_id"]: {"verdict": v["verdict"], "evidence": v["evidence_text"]}
            for v in verdicts
        }
        scores = compute_scores(case["checklist"], verdicts_by_id)

        return {
            "overall_pct": scores["overall_pct"],
            "per_domain_pct": scores["per_domain_pct"],
            "critical_missed": scores["critical_missed"],
            "remember_list": json.loads(gr["remember_list"]),
            "sections": scores["sections"],
        }
