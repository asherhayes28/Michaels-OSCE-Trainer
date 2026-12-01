import json
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone

from app.config import DB_PATH

SCHEMA = """
CREATE TABLE IF NOT EXISTS cases (
    id TEXT PRIMARY KEY,
    domain TEXT NOT NULL,
    station_type TEXT NOT NULL,
    door_stem TEXT NOT NULL,
    reading_time_sec INTEGER NOT NULL,
    station_time_sec INTEGER NOT NULL,
    hidden_brief TEXT NOT NULL,
    checklist TEXT NOT NULL,
    persona TEXT,
    discipline TEXT,
    exam_domains TEXT,
    tasks TEXT,
    media TEXT,
    qa_cache TEXT,
    checklist_refs TEXT,
    source TEXT NOT NULL DEFAULT 'bank',
    saved INTEGER NOT NULL DEFAULT 1,
    starred INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    case_id TEXT NOT NULL REFERENCES cases(id),
    started_at TEXT NOT NULL,
    ended_at TEXT,
    station_time_used_sec INTEGER,
    status TEXT NOT NULL DEFAULT 'in_progress'
);

CREATE TABLE IF NOT EXISTS transcript_turns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    turn_index INTEGER NOT NULL,
    speaker TEXT NOT NULL,
    text TEXT NOT NULL,
    timestamp TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS grading_results (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    overall_pct REAL NOT NULL,
    critical_missed TEXT NOT NULL,
    per_domain_pct TEXT NOT NULL,
    remember_list TEXT NOT NULL,
    graded_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS checklist_verdicts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    checklist_item_id TEXT NOT NULL,
    verdict TEXT NOT NULL,
    evidence_text TEXT
);

CREATE TABLE IF NOT EXISTS peer_feedback_sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_file TEXT UNIQUE NOT NULL,
    session_date TEXT NOT NULL,
    topic TEXT,
    discipline TEXT,
    domain_ratings TEXT NOT NULL,
    global_rating TEXT,
    global_rating_score REAL,
    weaknesses TEXT NOT NULL,
    strengths TEXT NOT NULL,
    free_text_feedback TEXT,
    case_id TEXT REFERENCES cases(id),
    reconstruction_skipped_reason TEXT,
    parsed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS curated_topics (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    label TEXT NOT NULL,
    discipline_hint TEXT,
    year_seen TEXT,
    case_id TEXT REFERENCES cases(id),
    practiced INTEGER NOT NULL DEFAULT 0,
    generation_error TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS checklist_library (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    type TEXT NOT NULL,
    trigger_keywords TEXT NOT NULL,
    items TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS drill_attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    unit_id TEXT NOT NULL,
    checklist_id TEXT NOT NULL,
    total_items INTEGER NOT NULL,
    correct_items INTEGER NOT NULL,
    hinted INTEGER NOT NULL DEFAULT 0,
    skipped INTEGER NOT NULL DEFAULT 0,
    item_results TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_drill_attempts_unit ON drill_attempts(unit_id, created_at);

CREATE TABLE IF NOT EXISTS drill_extras (
    case_id TEXT PRIMARY KEY,
    content_hash TEXT NOT NULL,
    units TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS drill_item_parts (
    text_hash TEXT PRIMARY KEY,
    heading TEXT NOT NULL,
    parts TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS drill_flags (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    unit_id TEXT NOT NULL,
    prompt TEXT NOT NULL,
    answer TEXT,
    created_at TEXT NOT NULL
);

-- Rules distilled from the candidate's flags, fed to every later question writer/checker.
-- scope: "checklist:<id>", "all_checklists", or "grill:<group>".
CREATE TABLE IF NOT EXISTS drill_lessons (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    scope TEXT NOT NULL,
    lesson TEXT NOT NULL,
    flag_id INTEGER,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS drill_prompts (
    unit_id TEXT PRIMARY KEY,
    content_hash TEXT NOT NULL,
    prompts TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS app_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def new_id() -> str:
    return uuid.uuid4().hex


@contextmanager
def get_conn():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db():
    with get_conn() as conn:
        conn.executescript(SCHEMA)
        existing_cols = {row["name"] for row in conn.execute("PRAGMA table_info(cases)")}
        if "source" not in existing_cols:
            conn.execute("ALTER TABLE cases ADD COLUMN source TEXT NOT NULL DEFAULT 'bank'")
        if "saved" not in existing_cols:
            conn.execute("ALTER TABLE cases ADD COLUMN saved INTEGER NOT NULL DEFAULT 1")
        if "discipline" not in existing_cols:
            conn.execute("ALTER TABLE cases ADD COLUMN discipline TEXT")
        if "exam_domains" not in existing_cols:
            conn.execute("ALTER TABLE cases ADD COLUMN exam_domains TEXT")
        if "tasks" not in existing_cols:
            conn.execute("ALTER TABLE cases ADD COLUMN tasks TEXT")
        if "media" not in existing_cols:
            conn.execute("ALTER TABLE cases ADD COLUMN media TEXT")
        if "qa_cache" not in existing_cols:
            conn.execute("ALTER TABLE cases ADD COLUMN qa_cache TEXT")
        if "checklist_refs" not in existing_cols:
            conn.execute("ALTER TABLE cases ADD COLUMN checklist_refs TEXT")
        if "starred" not in existing_cols:
            conn.execute("ALTER TABLE cases ADD COLUMN starred INTEGER NOT NULL DEFAULT 0")
        existing_ct_cols = {row["name"] for row in conn.execute("PRAGMA table_info(curated_topics)")}
        if "starred" in existing_ct_cols:
            conn.execute("ALTER TABLE curated_topics DROP COLUMN starred")
        existing_pf_cols = {row["name"] for row in conn.execute("PRAGMA table_info(peer_feedback_sessions)")}
        if "case_id" not in existing_pf_cols:
            conn.execute("ALTER TABLE peer_feedback_sessions ADD COLUMN case_id TEXT REFERENCES cases(id)")
        if "reconstruction_skipped_reason" not in existing_pf_cols:
            conn.execute("ALTER TABLE peer_feedback_sessions ADD COLUMN reconstruction_skipped_reason TEXT")
        # Composite drill scoring (app/drills.py: composite_score) — the raw components are kept
        # so the weights can be retuned and history recomputed. NULL on attempts that predate it.
        existing_da_cols = {row["name"] for row in conn.execute("PRAGMA table_info(drill_attempts)")}
        for col, decl in [("guesses_wrong", "INTEGER"), ("guesses_off_list", "INTEGER"),
                          ("out_of_order", "INTEGER"), ("ordered", "INTEGER"), ("duration_ms", "INTEGER"),
                          ("input_mode", "TEXT"), ("score", "REAL"), ("band", "TEXT"),
                          # What was actually said/typed, and the guesses as marked — so a
                          # confusing result can be reviewed against the real answer.
                          ("answer", "TEXT"), ("extras", "TEXT")]:
            if col not in existing_da_cols:
                conn.execute(f"ALTER TABLE drill_attempts ADD COLUMN {col} {decl}")
        # Flags became a feedback loop: why it was flagged, the marking context, and what the
        # repair did (app/drill_feedback.py). Old rows keep NULLs.
        existing_fl_cols = {row["name"] for row in conn.execute("PRAGMA table_info(drill_flags)")}
        for col, decl in [("reason", "TEXT"), ("comment", "TEXT"), ("context", "TEXT"),
                          ("status", "TEXT"), ("resolution", "TEXT"), ("outcome", "TEXT")]:
            if col not in existing_fl_cols:
                conn.execute(f"ALTER TABLE drill_flags ADD COLUMN {col} {decl}")


def _case_params(case: dict) -> dict:
    return {
        "id": case["id"],
        "domain": case["domain"],
        "station_type": case["station_type"],
        "door_stem": case["door_stem"],
        "reading_time_sec": case.get("reading_time_sec", 150),
        "station_time_sec": case.get("station_time_sec", 600),
        "hidden_brief": json.dumps(case.get("hidden_brief", {})),
        "checklist": json.dumps(case.get("checklist", [])),
        "persona": case.get("persona"),
        "discipline": case.get("discipline"),
        "exam_domains": json.dumps(case.get("exam_domains", [])),
        "tasks": json.dumps(case.get("tasks", [])),
        "media": json.dumps(case.get("media", [])),
        "checklist_refs": json.dumps(case.get("checklist_refs", [])),
        "created_at": now_iso(),
    }


def upsert_case(conn, case: dict):
    conn.execute(
        """
        INSERT INTO cases (id, domain, station_type, door_stem, reading_time_sec,
                            station_time_sec, hidden_brief, checklist, persona, discipline,
                            exam_domains, tasks, media, checklist_refs, created_at)
        VALUES (:id, :domain, :station_type, :door_stem, :reading_time_sec,
                :station_time_sec, :hidden_brief, :checklist, :persona, :discipline,
                :exam_domains, :tasks, :media, :checklist_refs, :created_at)
        ON CONFLICT(id) DO UPDATE SET
            domain=excluded.domain,
            station_type=excluded.station_type,
            door_stem=excluded.door_stem,
            reading_time_sec=excluded.reading_time_sec,
            station_time_sec=excluded.station_time_sec,
            hidden_brief=excluded.hidden_brief,
            checklist=excluded.checklist,
            persona=excluded.persona,
            discipline=excluded.discipline,
            exam_domains=excluded.exam_domains,
            tasks=excluded.tasks,
            media=excluded.media,
            checklist_refs=excluded.checklist_refs
        """,
        _case_params(case),
    )


def insert_generated_case(conn, case: dict):
    """Insert a freshly live-generated case, unsaved by default (source='generated', saved=0)."""
    conn.execute(
        """
        INSERT INTO cases (id, domain, station_type, door_stem, reading_time_sec,
                            station_time_sec, hidden_brief, checklist, persona, discipline,
                            exam_domains, tasks, media, checklist_refs, source, saved, created_at)
        VALUES (:id, :domain, :station_type, :door_stem, :reading_time_sec,
                :station_time_sec, :hidden_brief, :checklist, :persona, :discipline,
                :exam_domains, :tasks, :media, :checklist_refs, 'generated', 0, :created_at)
        """,
        _case_params(case),
    )


def recent_case_summaries(limit: int = 12) -> list[dict]:
    """Most recently created cases (bank + generated), for anti-repetition prompting at
    generation time — without this, the generator has no memory across separate requests and
    will keep circling back to whatever the exemplar material emphasizes."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT domain, station_type, discipline, exam_domains, door_stem FROM cases "
            "ORDER BY created_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["exam_domains"] = json.loads(d["exam_domains"]) if d["exam_domains"] else []
            out.append(d)
        return out


def discipline_coverage() -> dict:
    """Count of cases per discipline across the whole history — used to bias fresh generation
    toward disciplines/rooms that have been under-practiced, not just avoid literal repeats."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT discipline, COUNT(*) as n FROM cases WHERE discipline IS NOT NULL "
            "GROUP BY discipline"
        ).fetchall()
        return {r["discipline"]: r["n"] for r in rows}


def mark_case_saved(conn, case_id: str):
    conn.execute("UPDATE cases SET saved = 1 WHERE id = ?", (case_id,))


def get_case_qa_cache(case_id: str) -> list | None:
    with get_conn() as conn:
        row = conn.execute("SELECT qa_cache FROM cases WHERE id = ?", (case_id,)).fetchone()
    if row is None or row["qa_cache"] is None:
        return None
    return json.loads(row["qa_cache"])


def set_case_qa_cache(case_id: str, qa_cache: list):
    with get_conn() as conn:
        conn.execute("UPDATE cases SET qa_cache = ? WHERE id = ?", (json.dumps(qa_cache), case_id))


def cases_missing_checklist_refs() -> list[dict]:
    """Cases with no checklist_refs yet — generated before app/checklist_match.py was wired in,
    or where the match call failed at generation time. Drives the one-off backfill script."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM cases WHERE checklist_refs IS NULL OR checklist_refs = '[]'"
        ).fetchall()
        return [row_to_case(r) for r in rows]


def update_case_checklist_refs(case_id: str, checklist_refs: list):
    with get_conn() as conn:
        conn.execute(
            "UPDATE cases SET checklist_refs = ? WHERE id = ?",
            (json.dumps(checklist_refs), case_id),
        )


def row_to_case(row) -> dict:
    return {
        "id": row["id"],
        "domain": row["domain"],
        "station_type": row["station_type"],
        "door_stem": row["door_stem"],
        "reading_time_sec": row["reading_time_sec"],
        "station_time_sec": row["station_time_sec"],
        "hidden_brief": json.loads(row["hidden_brief"]),
        "checklist": json.loads(row["checklist"]),
        "persona": row["persona"],
        "discipline": row["discipline"],
        "exam_domains": json.loads(row["exam_domains"]) if row["exam_domains"] else [],
        "tasks": json.loads(row["tasks"]) if row["tasks"] else [],
        "media": json.loads(row["media"]) if row["media"] else [],
        "checklist_refs": json.loads(row["checklist_refs"]) if row["checklist_refs"] else [],
        "source": row["source"],
        "saved": bool(row["saved"]),
    }


def parsed_feedback_files() -> set[str]:
    with get_conn() as conn:
        rows = conn.execute("SELECT source_file FROM peer_feedback_sessions").fetchall()
        return {r["source_file"] for r in rows}


def insert_peer_feedback_session(record: dict):
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO peer_feedback_sessions
                (source_file, session_date, topic, discipline, domain_ratings, global_rating,
                 global_rating_score, weaknesses, strengths, free_text_feedback, parsed_at)
            VALUES (:source_file, :session_date, :topic, :discipline, :domain_ratings,
                    :global_rating, :global_rating_score, :weaknesses, :strengths,
                    :free_text_feedback, :parsed_at)
            ON CONFLICT(source_file) DO UPDATE SET
                session_date=excluded.session_date,
                topic=excluded.topic,
                discipline=excluded.discipline,
                domain_ratings=excluded.domain_ratings,
                global_rating=excluded.global_rating,
                global_rating_score=excluded.global_rating_score,
                weaknesses=excluded.weaknesses,
                strengths=excluded.strengths,
                free_text_feedback=excluded.free_text_feedback,
                parsed_at=excluded.parsed_at
            """,
            {
                "source_file": record["source_file"],
                "session_date": record["session_date"],
                "topic": record.get("topic"),
                "discipline": record.get("discipline"),
                "domain_ratings": json.dumps(record.get("domain_ratings", [])),
                "global_rating": record.get("global_rating"),
                "global_rating_score": record.get("global_rating_score"),
                "weaknesses": json.dumps(record.get("weaknesses", [])),
                "strengths": json.dumps(record.get("strengths", [])),
                "free_text_feedback": record.get("free_text_feedback"),
                "parsed_at": now_iso(),
            },
        )


def all_peer_feedback_sessions() -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM peer_feedback_sessions ORDER BY session_date ASC"
        ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["domain_ratings"] = json.loads(d["domain_ratings"])
            d["weaknesses"] = json.loads(d["weaknesses"])
            d["strengths"] = json.loads(d["strengths"])
            out.append(d)
        return out


def unreconstructed_peer_feedback_sessions() -> list[dict]:
    """Peer feedback sheets with no linked case yet and not previously flagged too-ambiguous to
    reconstruct — what pipeline/peer_feedback_to_case.py works through."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM peer_feedback_sessions WHERE case_id IS NULL "
            "AND (reconstruction_skipped_reason IS NULL OR reconstruction_skipped_reason = '')"
        ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["domain_ratings"] = json.loads(d["domain_ratings"])
            d["weaknesses"] = json.loads(d["weaknesses"])
            d["strengths"] = json.loads(d["strengths"])
            out.append(d)
        return out


def insert_peer_practice_case(conn, case: dict):
    """Insert a case reconstructed from a real past peer-practice feedback sheet — saved=1
    immediately (unlike a fresh live generation) since this represents something the user
    actually did, not a speculative draft; source='peer_practice' distinguishes it in the
    browser from a real past-exam-paper station (source via curated_topics) or a purely
    AI-generated one."""
    conn.execute(
        """
        INSERT INTO cases (id, domain, station_type, door_stem, reading_time_sec,
                            station_time_sec, hidden_brief, checklist, persona, discipline,
                            exam_domains, tasks, media, checklist_refs, source, saved, created_at)
        VALUES (:id, :domain, :station_type, :door_stem, :reading_time_sec,
                :station_time_sec, :hidden_brief, :checklist, :persona, :discipline,
                :exam_domains, :tasks, :media, :checklist_refs, 'peer_practice', 1, :created_at)
        """,
        _case_params(case),
    )


def link_peer_feedback_case(feedback_id: int, case_id: str):
    with get_conn() as conn:
        conn.execute(
            "UPDATE peer_feedback_sessions SET case_id = ? WHERE id = ?", (case_id, feedback_id)
        )


def skip_peer_feedback_reconstruction(feedback_id: int, reason: str):
    with get_conn() as conn:
        conn.execute(
            "UPDATE peer_feedback_sessions SET reconstruction_skipped_reason = ? WHERE id = ?",
            (reason, feedback_id),
        )


def insert_synthetic_completed_session(
    case_id: str, session_date: str, overall_pct: float,
    per_domain_pct: dict, critical_missed: list, remember_list: list,
) -> None:
    """Records a real past peer-practice performance as a completed session + grading_results
    row, using the actual score from the feedback sheet rather than a live grading pass, so it
    feeds the same analytics/worst-performed sorting as an in-app session."""
    with get_conn() as conn:
        session_id = new_id()
        conn.execute(
            "INSERT INTO sessions (id, case_id, started_at, ended_at, status) "
            "VALUES (?, ?, ?, ?, 'completed')",
            (session_id, case_id, session_date, session_date),
        )
        conn.execute(
            "INSERT INTO grading_results (session_id, overall_pct, critical_missed, "
            "per_domain_pct, remember_list, graded_at) VALUES (?, ?, ?, ?, ?, ?)",
            (
                session_id, overall_pct, json.dumps(critical_missed),
                json.dumps(per_domain_pct), json.dumps(remember_list), session_date,
            ),
        )


def all_graded_sessions() -> list[dict]:
    """Every completed in-app session with its case's discipline/exam_domains and the grading
    result, joined and dated — the in-app half of the analytics timeline."""
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT s.id as session_id, s.case_id, c.discipline, c.exam_domains, c.domain,
                   g.overall_pct, g.per_domain_pct, g.critical_missed, g.remember_list, g.graded_at
            FROM grading_results g
            JOIN sessions s ON s.id = g.session_id
            JOIN cases c ON c.id = s.case_id
            ORDER BY g.graded_at ASC
            """
        ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["exam_domains"] = json.loads(d["exam_domains"]) if d["exam_domains"] else []
            d["per_domain_pct"] = json.loads(d["per_domain_pct"])
            d["critical_missed"] = json.loads(d["critical_missed"])
            d["remember_list"] = json.loads(d["remember_list"])
            out.append(d)
        return out


# ---- Curated station topics (from past-paper station lists) ----

def insert_curated_topics(topics: list[dict]):
    """topics: [{"label", "discipline_hint", "year_seen"}]. Skips labels already present so
    re-running the seed script is safe."""
    with get_conn() as conn:
        existing = {r["label"] for r in conn.execute("SELECT label FROM curated_topics")}
        for t in topics:
            if t["label"] in existing:
                continue
            conn.execute(
                "INSERT INTO curated_topics (label, discipline_hint, year_seen, created_at) "
                "VALUES (?, ?, ?, ?)",
                (t["label"], t.get("discipline_hint"), t.get("year_seen"), now_iso()),
            )


def unpracticed_curated_topics_with_case() -> list[dict]:
    """Curated topics that already have a generated case and haven't been practiced yet — the
    pool 'Generate Fresh Case' draws from before falling back to genuinely fresh generation."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM curated_topics WHERE case_id IS NOT NULL AND practiced = 0"
        ).fetchall()
        return [dict(r) for r in rows]


def ungenerated_curated_topics() -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM curated_topics WHERE case_id IS NULL AND "
            "(generation_error IS NULL OR generation_error = '')"
        ).fetchall()
        return [dict(r) for r in rows]


def set_curated_topic_case(topic_id: int, case_id: str):
    with get_conn() as conn:
        conn.execute("UPDATE curated_topics SET case_id = ? WHERE id = ?", (case_id, topic_id))


def set_curated_topic_error(topic_id: int, error: str):
    with get_conn() as conn:
        conn.execute("UPDATE curated_topics SET generation_error = ? WHERE id = ?", (error, topic_id))


def mark_curated_topic_practiced_by_case(case_id: str):
    with get_conn() as conn:
        conn.execute("UPDATE curated_topics SET practiced = 1 WHERE case_id = ?", (case_id,))


def browsable_cases() -> list[dict]:
    """Everything the case browser can show: every curated past-exam topic (browsable regardless
    of cases.saved — a curated case is always meant to be revisited, even before you've formally
    "saved" it) PLUS every other saved case (source='bank' seed cases, or a live-generated case
    you explicitly saved after a session). `is_past_case` lets the frontend badge real past-exam
    stations distinctly from purely AI-generated ones. Each entry carries starred state and
    performance (latest/worst grading_results.overall_pct + completed attempt count) where it has
    a real case row; a curated topic still pending generation appears with case_id null and no
    performance data."""
    with get_conn() as conn:
        past = conn.execute(
            """
            SELECT
                ct.id AS topic_id,
                ct.label AS label,
                ct.discipline_hint AS discipline,
                ct.year_seen AS year_seen,
                ct.case_id AS case_id,
                ct.generation_error AS generation_error,
                1 AS is_past_case,
                0 AS is_peer_case,
                COALESCE(c.starred, 0) AS starred,
                (SELECT gr.overall_pct FROM grading_results gr
                 JOIN sessions s ON gr.session_id = s.id
                 WHERE s.case_id = ct.case_id
                 ORDER BY gr.graded_at DESC LIMIT 1) AS last_score,
                (SELECT MIN(gr.overall_pct) FROM grading_results gr
                 JOIN sessions s ON gr.session_id = s.id
                 WHERE s.case_id = ct.case_id) AS worst_score,
                (SELECT COUNT(*) FROM sessions s
                 WHERE s.case_id = ct.case_id AND s.status = 'completed') AS attempt_count
            FROM curated_topics ct
            LEFT JOIN cases c ON c.id = ct.case_id
            """
        ).fetchall()

        other = conn.execute(
            """
            SELECT
                NULL AS topic_id,
                c.door_stem AS label,
                c.discipline AS discipline,
                pf.session_date AS year_seen,
                c.id AS case_id,
                NULL AS generation_error,
                0 AS is_past_case,
                CASE WHEN c.source = 'peer_practice' THEN 1 ELSE 0 END AS is_peer_case,
                c.starred AS starred,
                (SELECT gr.overall_pct FROM grading_results gr
                 JOIN sessions s ON gr.session_id = s.id
                 WHERE s.case_id = c.id
                 ORDER BY gr.graded_at DESC LIMIT 1) AS last_score,
                (SELECT MIN(gr.overall_pct) FROM grading_results gr
                 JOIN sessions s ON gr.session_id = s.id
                 WHERE s.case_id = c.id) AS worst_score,
                (SELECT COUNT(*) FROM sessions s
                 WHERE s.case_id = c.id AND s.status = 'completed') AS attempt_count
            FROM cases c
            LEFT JOIN peer_feedback_sessions pf ON pf.case_id = c.id
            WHERE c.saved = 1
              AND c.id NOT IN (SELECT case_id FROM curated_topics WHERE case_id IS NOT NULL)
            """
        ).fetchall()

        rows = [dict(r) for r in past] + [dict(r) for r in other]
        rows.sort(key=lambda r: ((r["discipline"] or "zzz"), r["label"] or ""))
        return rows


def set_case_starred(case_id: str, starred: bool) -> None:
    with get_conn() as conn:
        conn.execute("UPDATE cases SET starred = ? WHERE id = ?", (1 if starred else 0, case_id))


def curated_topics_summary() -> dict:
    with get_conn() as conn:
        total = conn.execute("SELECT COUNT(*) c FROM curated_topics").fetchone()["c"]
        generated = conn.execute("SELECT COUNT(*) c FROM curated_topics WHERE case_id IS NOT NULL").fetchone()["c"]
        practiced = conn.execute("SELECT COUNT(*) c FROM curated_topics WHERE practiced = 1").fetchone()["c"]
        errored = conn.execute("SELECT COUNT(*) c FROM curated_topics WHERE generation_error IS NOT NULL AND generation_error != ''").fetchone()["c"]
        return {"total": total, "generated": generated, "practiced": practiced, "errored": errored}


# ---- Checklist Helper library ----

def upsert_checklist(checklist: dict):
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO checklist_library (id, name, type, trigger_keywords, items, updated_at)
            VALUES (:id, :name, :type, :trigger_keywords, :items, :updated_at)
            ON CONFLICT(id) DO UPDATE SET
                name=excluded.name, type=excluded.type,
                trigger_keywords=excluded.trigger_keywords, items=excluded.items,
                updated_at=excluded.updated_at
            """,
            {
                "id": checklist["id"],
                "name": checklist["name"],
                "type": checklist["type"],
                "trigger_keywords": json.dumps(checklist.get("trigger_keywords", [])),
                "items": json.dumps(checklist.get("items", [])),
                "updated_at": now_iso(),
            },
        )


def delete_checklist(checklist_id: str):
    with get_conn() as conn:
        conn.execute("DELETE FROM checklist_library WHERE id = ?", (checklist_id,))


def all_checklists() -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM checklist_library ORDER BY name").fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["trigger_keywords"] = json.loads(d["trigger_keywords"])
            d["items"] = json.loads(d["items"])
            out.append(d)
        return out


# ---- Checklist drills ----

def insert_drill_attempt(attempt: dict):
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO drill_attempts (unit_id, checklist_id, total_items, correct_items,
                                        hinted, skipped, item_results, guesses_wrong,
                                        guesses_off_list, out_of_order, ordered, duration_ms,
                                        input_mode, score, band, answer, extras, created_at)
            VALUES (:unit_id, :checklist_id, :total_items, :correct_items,
                    :hinted, :skipped, :item_results, :guesses_wrong,
                    :guesses_off_list, :out_of_order, :ordered, :duration_ms,
                    :input_mode, :score, :band, :answer, :extras, :created_at)
            """,
            {
                "unit_id": attempt["unit_id"],
                "checklist_id": attempt["checklist_id"],
                "total_items": attempt["total_items"],
                "correct_items": attempt["correct_items"],
                "hinted": 1 if attempt.get("hinted") else 0,
                "skipped": 1 if attempt.get("skipped") else 0,
                "item_results": json.dumps(attempt.get("item_results", [])),
                "guesses_wrong": attempt.get("guesses_wrong"),
                "guesses_off_list": attempt.get("guesses_off_list"),
                "out_of_order": attempt.get("out_of_order"),
                "ordered": None if attempt.get("ordered") is None else int(bool(attempt["ordered"])),
                "duration_ms": attempt.get("duration_ms"),
                "input_mode": attempt.get("input_mode"),
                "score": attempt.get("score"),
                "band": attempt.get("band"),
                "answer": attempt.get("answer"),
                "extras": json.dumps(attempt["extras"]) if attempt.get("extras") is not None else None,
                "created_at": now_iso(),
            },
        )


def drill_attempt_history() -> dict[str, list[dict]]:
    """Every drill attempt (skips included — they count unrecalled items as missed) grouped by
    unit_id, newest first — the raw input to app/drills.py's recency-weighted accuracy."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT unit_id, total_items, correct_items, hinted, score, band, created_at FROM drill_attempts "
            "ORDER BY created_at DESC"
        ).fetchall()
    out: dict[str, list[dict]] = {}
    for r in rows:
        out.setdefault(r["unit_id"], []).append(dict(r))
    return out


def drill_attempt_series() -> list[dict]:
    """Every drill attempt, oldest first, with just what the trend chart and daily counter need."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT unit_id, total_items, correct_items, score, band, created_at FROM drill_attempts "
            "ORDER BY created_at ASC"
        ).fetchall()
    return [dict(r) for r in rows]


def get_setting(key: str, default=None):
    with get_conn() as conn:
        row = conn.execute("SELECT value FROM app_settings WHERE key = ?", (key,)).fetchone()
    return json.loads(row["value"]) if row else default


def set_setting(key: str, value):
    with get_conn() as conn:
        conn.execute("INSERT INTO app_settings (key, value) VALUES (?, ?) "
                     "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, json.dumps(value)))


def get_drill_prompts() -> dict[str, dict]:
    with get_conn() as conn:
        rows = conn.execute("SELECT unit_id, content_hash, prompts FROM drill_prompts").fetchall()
    return {r["unit_id"]: {"content_hash": r["content_hash"], "prompts": json.loads(r["prompts"])} for r in rows}


def upsert_drill_prompts(entries: list[dict]):
    """entries: [{"unit_id", "content_hash", "prompts": [str, ...]}]"""
    with get_conn() as conn:
        for e in entries:
            conn.execute(
                """
                INSERT INTO drill_prompts (unit_id, content_hash, prompts, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(unit_id) DO UPDATE SET
                    content_hash=excluded.content_hash, prompts=excluded.prompts,
                    created_at=excluded.created_at
                """,
                (e["unit_id"], e["content_hash"], json.dumps(e["prompts"]), now_iso()),
            )


def insert_drill_flag(unit_id: str, prompt: str, answer: str | None, reason: str | None = None,
                      comment: str | None = None, context: dict | None = None) -> int:
    """A question the candidate flagged, with why and the marking context — kept for review and
    queued for repair (status "pending")."""
    with get_conn() as conn:
        cur = conn.execute(
            "INSERT INTO drill_flags (unit_id, prompt, answer, reason, comment, context, status, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)",
            (unit_id, prompt, answer, reason, comment, json.dumps(context) if context else None, now_iso()),
        )
        return cur.lastrowid


def update_drill_flag(flag_id: int, status: str, resolution: str | None = None, outcome: dict | None = None):
    with get_conn() as conn:
        conn.execute("UPDATE drill_flags SET status = ?, resolution = ?, outcome = ? WHERE id = ?",
                     (status, resolution, json.dumps(outcome) if outcome is not None else None, flag_id))


def recent_drill_flags(limit: int = 20) -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM drill_flags ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        for k in ("context", "outcome"):
            d[k] = json.loads(d[k]) if d.get(k) else None
        out.append(d)
    return out


def add_drill_lesson(scope: str, lesson: str, flag_id: int | None = None):
    with get_conn() as conn:
        conn.execute("INSERT INTO drill_lessons (scope, lesson, flag_id, created_at) VALUES (?, ?, ?, ?)",
                      (scope, lesson, flag_id, now_iso()))


def get_drill_lessons(scopes: list[str], limit: int = 20) -> list[str]:
    """Most recent lessons for any of `scopes`, newest first."""
    if not scopes:
        return []
    marks = ",".join("?" * len(scopes))
    with get_conn() as conn:
        rows = conn.execute(f"SELECT lesson FROM drill_lessons WHERE scope IN ({marks}) ORDER BY id DESC LIMIT ?",
                            (*scopes, limit)).fetchall()
    return [r["lesson"] for r in rows]


def replace_cached_question(unit_id: str, old: str, new: str | None) -> bool:
    """Swap one cached question for its repaired version (or just remove it when `new` is None),
    keeping the unit's content hash so it isn't regenerated over the top."""
    with get_conn() as conn:
        row = conn.execute("SELECT prompts FROM drill_prompts WHERE unit_id = ?", (unit_id,)).fetchone()
        if row is None:
            return False
        prompts = [q for q in json.loads(row["prompts"]) if q != old]
        if new and new not in prompts:
            prompts.append(new)
        conn.execute("UPDATE drill_prompts SET prompts = ? WHERE unit_id = ?", (json.dumps(prompts), unit_id))
        return True


def flagged_questions(prefix: str) -> set[tuple[str, str]]:
    """(unit_id, question) pairs flagged for units whose id starts with `prefix`."""
    with get_conn() as conn:
        # A flag whose repair kept the card, or revised it in place, doesn't retire it.
        rows = conn.execute("SELECT unit_id, prompt FROM drill_flags WHERE unit_id LIKE ? "
                            "AND COALESCE(resolution, '') NOT IN ('kept', 'revised', 'split')", (prefix + "%",)).fetchall()
    return {(r["unit_id"], r["prompt"]) for r in rows}


def drop_cached_question(unit_id: str, prompt: str) -> bool:
    """Takes one flagged question out of a core unit's cached questions (the unit regenerates or
    uses its template once none are left)."""
    with get_conn() as conn:
        row = conn.execute("SELECT prompts FROM drill_prompts WHERE unit_id = ?", (unit_id,)).fetchone()
        if row is None:
            return False
        prompts = json.loads(row["prompts"])
        if prompt not in prompts:
            return False
        conn.execute("UPDATE drill_prompts SET prompts = ? WHERE unit_id = ?",
                     (json.dumps([q for q in prompts if q != prompt]), unit_id))
        return True


def get_drill_extras() -> dict[str, dict]:
    with get_conn() as conn:
        rows = conn.execute("SELECT case_id, content_hash, units FROM drill_extras").fetchall()
    return {r["case_id"]: {"content_hash": r["content_hash"], "units": json.loads(r["units"])} for r in rows}


def upsert_drill_extras(case_id: str, content_hash: str, units: list[dict]):
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO drill_extras (case_id, content_hash, units, created_at) VALUES (?, ?, ?, ?)
            ON CONFLICT(case_id) DO UPDATE SET
                content_hash=excluded.content_hash, units=excluded.units, created_at=excluded.created_at
            """,
            (case_id, content_hash, json.dumps(units), now_iso()),
        )


def cases_for_extras() -> list[dict]:
    """Every case with a marking checklist, practiced ones first (most recent first) — the order
    station extras are built in, so what you've actually done becomes drillable soonest."""
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT c.*, (SELECT MAX(s.started_at) FROM sessions s
                         WHERE s.case_id = c.id AND s.status = 'completed') AS last_practiced
            FROM cases c
            ORDER BY last_practiced IS NULL, last_practiced DESC, c.created_at DESC
            """
        ).fetchall()
    out = []
    for r in rows:
        case = row_to_case(r)
        if case["checklist"]:
            case["last_practiced"] = r["last_practiced"]
            out.append(case)
    return out


def latest_verdicts_by_case() -> dict[str, dict[str, str]]:
    """{case_id: {checklist_item_id: verdict}} from each case's most recent graded session."""
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT s.case_id, v.checklist_item_id, v.verdict
            FROM checklist_verdicts v
            JOIN sessions s ON s.id = v.session_id
            WHERE s.started_at = (SELECT MAX(s2.started_at) FROM sessions s2
                                  JOIN checklist_verdicts v2 ON v2.session_id = s2.id
                                  WHERE s2.case_id = s.case_id)
            """
        ).fetchall()
    out: dict[str, dict[str, str]] = {}
    for r in rows:
        out.setdefault(r["case_id"], {})[r["checklist_item_id"]] = r["verdict"]
    return out


def get_item_parts() -> dict[str, dict]:
    with get_conn() as conn:
        rows = conn.execute("SELECT text_hash, heading, parts FROM drill_item_parts").fetchall()
    return {r["text_hash"]: {"heading": r["heading"], "parts": json.loads(r["parts"])} for r in rows}


def upsert_item_parts(entries: list[dict]):
    """entries: [{"text_hash", "heading", "parts": [str, ...]}] — parts empty for atomic items
    (cached too, so they're never re-asked)."""
    with get_conn() as conn:
        for e in entries:
            conn.execute(
                """
                INSERT INTO drill_item_parts (text_hash, heading, parts, created_at) VALUES (?, ?, ?, ?)
                ON CONFLICT(text_hash) DO UPDATE SET
                    heading=excluded.heading, parts=excluded.parts, created_at=excluded.created_at
                """,
                (e["text_hash"], e["heading"], json.dumps(e["parts"]), now_iso()),
            )
