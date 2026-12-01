import asyncio
import base64
import json
import logging
import random
import re
import threading
import time
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from app import (antibiotics, case_generation, topic_tabs, frameworks, srs, drill_feedback, drill_relevance, drills, grading, grilling, roleplay,
                 station_extras, voice)
from app.checklist_ticking import flatten_leaf_items, verify_ticked_items
from app.analytics import build_timeline, domain_weakness_scores, recent_weaknesses
from app.case_loader import list_cases_summary, load_cases_from_disk, validate_case
from app.checklist_helper import (
    delete_checklist_file,
    load_checklists_from_disk,
    relevant_checklists,
    write_checklist_file,
)
from app.checklist_match import find_checklists_for_case
from app.config import BASE_DIR, CASES_DIR, MEDIA_DIR, VAULT_MEDIA_DIR
from app.curated_topics import pick_generation_source, seed_curated_topics
from app.db import (
    all_checklists,
    delete_checklist,
    drill_attempt_history,
    drill_attempt_series,
    get_setting,
    set_setting,
    get_drill_prompts,
    get_item_parts,
    drop_cached_question,
    insert_drill_attempt,
    insert_drill_flag,
    recent_drill_flags,
    get_conn,
    init_db,
    insert_generated_case,
    mark_case_saved,
    row_to_case,
    update_case_checklist_refs,
    upsert_checklist,
)
from app.export_pack import build_export_zip
from app.media_library import resolve_media
from app.peer_feedback import scan_and_parse_new_files
from app.qa_cache import ensure_qa_cache, match_question
from app.session_engine import (
    SESSIONS,
    create_session,
    get_stored_report,
    public_case_view,
    run_grading,
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("osce.main")

app = FastAPI(title="OSCE Simulator")


@app.on_event("startup")
def startup():
    init_db()
    n = load_cases_from_disk()
    seed_curated_topics()
    load_checklists_from_disk()
    logger.info("Startup complete. %d case(s) available.", n)


@app.get("/api/cases")
def api_list_cases():
    return list_cases_summary()


class CreateSessionRequest(BaseModel):
    case_id: str
    voice_enabled: bool = True


@app.post("/api/sessions")
def api_create_session(req: CreateSessionRequest):
    session_id, case = create_session(req.case_id, voice_enabled=req.voice_enabled)
    return {"session_id": session_id, "case": public_case_view(case)}


class GenerateCaseRequest(BaseModel):
    domain: str | None = None
    station_type: str | None = None
    discipline: str | None = None
    exam_domains: list[str] | None = None


@app.post("/api/cases/generate")
def api_generate_case(req: GenerateCaseRequest):
    """Generate a fresh case live via the LLM, using pipeline/inputs/exemplars/ as style
    reference. Inserted into the DB unsaved — it won't appear in the picker list, and playing it
    doesn't commit it to the case bank, unless you explicitly save it after the session.

    When the caller leaves domain/station_type/discipline/exam_domains all unset (the plain
    "Generate & Begin" flow), every not-yet-practiced curated past-exam-station case gets equal
    probability alongside a genuinely fresh generation — see app/curated_topics.py."""
    unconstrained = not any([req.domain, req.station_type, req.discipline, req.exam_domains])
    if unconstrained:
        source, topic = pick_generation_source()
        if source == "curated":
            with get_conn() as conn:
                row = conn.execute("SELECT * FROM cases WHERE id = ?", (topic["case_id"],)).fetchone()
            if row is not None:
                case = row_to_case(row)
                return {"case_id": case["id"], "case": public_case_view(case, is_past_case=True)}
            # Case row went missing somehow — fall through to fresh generation instead of erroring.
            logger.warning("Curated topic %s pointed at missing case_id %s", topic["id"], topic["case_id"])

    try:
        case = case_generation.generate_one_case(
            domain=req.domain,
            station_type=req.station_type,
            discipline=req.discipline,
            exam_domains=req.exam_domains,
        )
    except Exception as e:
        logger.exception("Live case generation failed")
        return JSONResponse({"error": str(e)}, status_code=500)

    errors = validate_case(case, case.get("id", "generated"))
    if errors:
        logger.error("Generated case failed validation: %s", errors)
        return JSONResponse({"error": "Generated case failed validation: " + "; ".join(errors)}, status_code=502)

    try:
        with get_conn() as conn:
            insert_generated_case(conn, case)
    except Exception as e:
        logger.exception("Failed to store generated case %s", case.get("id"))
        return JSONResponse({"error": f"Failed to store generated case: {e}"}, status_code=500)

    return {"case_id": case["id"], "case": public_case_view(case)}


@app.post("/api/cases/{case_id}/save")
def api_save_case(case_id: str):
    """Promote a live-generated case into the on-disk case bank (cases/*.json) and mark it
    saved so it shows up in the picker. No human-review gate here — that's the tradeoff of
    generating live; review it yourself if you plan to repeat it."""
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM cases WHERE id = ?", (case_id,)).fetchone()
        if row is None:
            return JSONResponse({"error": "not_found"}, status_code=404)
        case = row_to_case(row)
        mark_case_saved(conn, case_id)

    CASES_DIR.mkdir(parents=True, exist_ok=True)
    out_path = CASES_DIR / f"{case_id}.json"
    persisted = {k: v for k, v in case.items() if k not in ("source", "saved")}
    out_path.write_text(json.dumps(persisted, indent=2))
    return {"status": "saved"}


@app.get("/api/cases/{case_id}/export")
def api_export_case(case_id: str):
    """Bundle a printable pack (as editable .docx files) for running this case with peers: the
    door stem + tasks sheet and a blank mark sheet (candidate name field left blank — photocopy
    as needed) always; for history/exam stations also a patient/actor brief and a host-only
    debrief overview, or for examiner-led (A-E/case-presentation) stations a single high-yield
    handover/answer-key sheet instead."""
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM cases WHERE id = ?", (case_id,)).fetchone()
        if row is None:
            return JSONResponse({"error": "not_found"}, status_code=404)
        case = row_to_case(row)

    try:
        zip_bytes = build_export_zip(case)
    except Exception as e:
        logger.exception("Export pack generation failed for %s", case_id)
        return JSONResponse({"error": str(e)}, status_code=500)

    return Response(
        content=zip_bytes,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{case_id}-export.zip"'},
    )


@app.get("/api/analytics")
def api_analytics():
    """Combined timeline + weakest-domain ranking + recent specific weaknesses, for the
    'My Progress' screen — peer feedback and in-app sessions blended (peer weighted higher,
    both recency-decayed, see app/analytics.py)."""
    return {
        "timeline": build_timeline(),
        "domain_weakness": domain_weakness_scores(),
        "weaknesses": recent_weaknesses(limit=20),
    }


@app.post("/api/analytics/rescan-feedback")
def api_rescan_feedback():
    """Parses any peer feedback PDFs in pipeline/inputs/feedback/ not already in the DB. Each
    new file costs one vision model call, so this only runs on explicit request, not on every
    server startup."""
    try:
        newly_parsed = scan_and_parse_new_files()
    except Exception as e:
        logger.exception("Feedback rescan failed")
        return JSONResponse({"error": str(e)}, status_code=500)
    return {"newly_parsed": newly_parsed}


@app.get("/api/curated-topics/status")
def api_curated_topics_status():
    """Progress on generating cases for the ~130 past-exam-station topics: how many have a
    generated case ready, how many you've practiced, how many failed to generate."""
    from app.db import curated_topics_summary
    return curated_topics_summary()


@app.get("/api/browsable-cases")
def api_browsable_cases():
    """Every case the browser can show: real past-exam-station cases (from curated_topics,
    regardless of the cases.saved flag) plus every other saved case (bank seed cases, or a
    live-generated case you explicitly saved). is_past_case distinguishes the two for the
    frontend's badge. Groups by discipline client-side; can sort/filter by starred/practiced/
    last_score."""
    from app.db import browsable_cases
    return browsable_cases()


class StarCaseRequest(BaseModel):
    starred: bool


@app.post("/api/cases/{case_id}/star")
def api_star_case(case_id: str, req: StarCaseRequest):
    from app.db import set_case_starred
    set_case_starred(case_id, req.starred)
    return {"status": "ok", "starred": req.starred}


@app.get("/api/checklists")
def api_list_checklists():
    """Full Checklist Helper library."""
    return all_checklists()


@app.get("/api/checklists/relevant/{case_id}")
def api_relevant_checklists(case_id: str):
    """The DISTILLED subset genuinely relevant to this case — generation-time pre-selection
    (case.checklist_refs) when available, else keyword-trigger overlap (positive matches only) as
    a legacy fallback. The full library is separately available via GET /api/checklists for
    manual browsing."""
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM cases WHERE id = ?", (case_id,)).fetchone()
    if row is None:
        return JSONResponse({"error": "not_found"}, status_code=404)
    case = row_to_case(row)
    return relevant_checklists(case)


class ChecklistPayload(BaseModel):
    id: str
    name: str
    type: str  # "mnemonic" | "structured"
    trigger_keywords: list[str]
    items: list[dict]


@app.put("/api/checklists/{checklist_id}")
def api_save_checklist(checklist_id: str, payload: ChecklistPayload):
    """Writes to both the DB and checklists/{id}.json — the file is the source of truth
    (editable directly in VS Code), the DB is just the queryable runtime cache."""
    if payload.type not in ("mnemonic", "structured"):
        return JSONResponse({"error": "type must be 'mnemonic' or 'structured'"}, status_code=400)
    checklist = {
        "id": checklist_id,
        "name": payload.name,
        "type": payload.type,
        "trigger_keywords": payload.trigger_keywords,
        "items": payload.items,
    }
    upsert_checklist(checklist)
    write_checklist_file(checklist)
    return {"status": "saved"}


@app.delete("/api/checklists/{checklist_id}")
def api_delete_checklist(checklist_id: str):
    delete_checklist(checklist_id)
    delete_checklist_file(checklist_id)
    return {"status": "deleted"}


@app.post("/api/checklists/reload")
def api_reload_checklists():
    """Re-scans checklists/*.json — use this after editing a file directly (e.g. in VS Code)
    instead of restarting the whole server."""
    count = load_checklists_from_disk()
    return {"status": "reloaded", "count": count}


@app.get("/api/checklists/export")
def api_export_checklists():
    """Downloads the whole Checklist Helper library as one JSON file — a convenience bundle for
    sharing/backing up elsewhere. checklists/*.json (one file per checklist) is the actual
    source of truth day-to-day."""
    checklists = all_checklists()
    body = json.dumps(checklists, indent=2, ensure_ascii=False)
    return Response(
        content=body,
        media_type="application/json",
        headers={"Content-Disposition": 'attachment; filename="checklists-export.json"'},
    )


@app.post("/api/checklists/import")
def api_import_checklists(checklists: list[ChecklistPayload]):
    """Bulk-restores from an export — upserts by id (writing both DB and file), so re-importing
    after a hand-edit updates existing checklists rather than duplicating them."""
    for cl in checklists:
        if cl.type not in ("mnemonic", "structured"):
            return JSONResponse({"error": f"'{cl.id}': type must be 'mnemonic' or 'structured'"}, status_code=400)
        checklist = {
            "id": cl.id,
            "name": cl.name,
            "type": cl.type,
            "trigger_keywords": cl.trigger_keywords,
            "items": cl.items,
        }
        upsert_checklist(checklist)
        write_checklist_file(checklist)
    return {"status": "imported", "count": len(checklists)}


# ---- Checklist drills (standalone recall training, see app/drills.py) ----

_drill_warm_lock = threading.Lock()


EXTRAS_MIX_SHARE = 0.3  # in "mix" mode, roughly this share of drills are station extras
COND_FACETS = ("presentation", "ddx", "ix", "mx")  # 📚 Conditions card kinds (pipeline/build_conditions.py)


def _find_drill_unit(unit_id: str) -> dict | None:
    if unit_id.startswith("x:"):
        pool = station_extras.build_extra_units()
    elif unit_id.startswith("g:"):
        pool = grilling.build_grill_units(include_retired=True)
    elif unit_id.startswith("r:"):
        pool = grilling.build_rapid_units(include_retired=True)
    elif unit_id.startswith("c:"):
        pool = grilling.build_cond_units(include_retired=True)
    elif unit_id.startswith("a:"):
        pool = grilling.build_abx_units(include_retired=True)
    elif unit_id.startswith("i:"):
        pool = grilling.build_image_units(include_retired=True)
    elif unit_id.startswith("f:"):
        return frameworks.find_frame_unit(unit_id)
    elif unit_id.startswith(drills.FULL_EXAM_PREFIX):
        pool = drills.build_full_exam_units()
    elif unit_id.startswith(drills.EMERG_PREFIX):
        pool = drills.build_emergency_units()
    else:
        pool = drills.build_units()
    return next((u for u in pool if u["unit_id"] == unit_id), None)


@app.get("/api/drills/stats")
def api_drill_stats(tz: str = "UTC"):
    extras = station_extras.build_extra_units()
    grill = grilling.build_grill_units()
    full = drills.build_full_exam_units()
    rapid = grilling.build_rapid_units()
    frame = frameworks.build_frame_units()
    emerg = drills.build_emergency_units()
    cond = grilling.build_cond_units()
    abx = grilling.build_abx_units()
    img = grilling.build_image_units()
    summary_units = drills.build_units() + extras + grill + full + rapid + frame + emerg + cond + abx + img
    summary = drills.stats_summary(summary_units)
    summary["rapid"] = {"units": len(rapid), "groups": sorted({u["group"] for u in rapid})}
    summary["frame"] = {"units": len(frame), "groups": sorted({u["group"] for u in frame})}
    # Spaced repetition: what's due now, and today's new-card pace (app/srs.py).
    plan = srs.plan(drills.build_units() + extras + grill + full + rapid + frame + emerg + cond + abx + img, drill_attempt_history(),
                    get_setting("drill_exam_date", srs.DEFAULT_EXAM_DATE), tz)
    by_source: dict[str, dict] = {}
    for u, *_ in plan["due"]:
        by_source.setdefault(u.get("source", "core"), {"due": 0, "new": 0})["due"] += 1
    for u in plan["new"]:
        by_source.setdefault(u.get("source", "core"), {"due": 0, "new": 0})["new"] += 1
    summary["srs"] = {"due": len(plan["due"]), "unseen": len(plan["new"]), "new_today": plan["new_today"],
                      "new_quota": plan["new_quota"], "days_left": plan["days_left"],
                      "learning": sum(1 for _, st in plan["later"] if st["interval"] < 1),
                      "by_source": by_source}
    summary["extras"] = {"units": len(extras), "build": station_extras.build_progress()}
    summary["full"] = {"units": len(full), "groups": sorted({u["group"] for u in full})}
    summary["emerg"] = {"units": len(emerg), "groups": sorted({u["group"] for u in emerg})}
    summary["tabs"] = {tab: sum(belongs(u) for u in summary_units) for tab, belongs in topic_tabs.TABS.items()}
    summary["abx"] = {"units": len(abx) + sum(antibiotics.is_abx_unit(u) for u in rapid + grill + cond), "scenarios": len(abx)}
    summary["cond"] = {"units": len(cond), "conditions": len({u["cluster"] for u in cond}),
                       "facets": {f: sum(1 for u in cond if u.get("format") == f) for f in COND_FACETS}}
    # Lets the client know which drills can trigger a grilling breakout (and into what).
    counts = grilling.group_counts(grill)
    summary["grill"] = {
        "units": len(grill),
        "groups": counts,
        "breakout_groups": {g: [t for t in targets if t in counts]
                            for g, targets in grilling.BREAKOUT_GROUPS.items()},
    }
    return summary


@app.post("/api/drills/warm")
def api_drill_warm():
    """Pre-generates context questions for every core drill unit and distils station extras for
    every case that doesn't have them yet (practiced cases first), in background threads —
    called when the drill screen opens. Each is a no-op if already running/complete."""
    def run_prompts():
        if not _drill_warm_lock.acquire(blocking=False):
            return
        try:
            units = drills.build_units()
            drills.ensure_prompts(units)
            drills.ensure_parts(units)
        finally:
            _drill_warm_lock.release()

    threading.Thread(target=run_prompts, daemon=True).start()
    threading.Thread(target=station_extras.build_extras, daemon=True).start()
    return {"status": "started"}


class NextDrillRequest(BaseModel):
    recent: list[str] = []
    prev_unit_id: str | None = None
    group: str | None = None
    source: str = "mix"  # "mine" | "extras" | "mix" | "grill" | "full" | "rapid" | "frame" | "emerg" | "cond" | "hx" | "abx" | "peds" | "wh" | "final"
    unit_id: str | None = None  # serve exactly this drill (picked from search)
    facet: str | None = None  # 📚 Conditions: only this kind of card (COND_FACETS); None = all
    tz: str | None = None  # the browser's time zone — "today" for the new-card quota (app/srs.py)
    # Start of a grilling breakout: the group of the drill that triggered it. The server picks
    # which grilling group the burst uses (returned as the payload's `group`); the rest of the
    # burst then asks for that group explicitly.
    breakout_from: str | None = None


def _abx_pool() -> list[dict]:
    """🦠 Antibiotics: the scenario bank plus every existing card whose answer is an antibiotic."""
    return grilling.build_abx_units() + [u for u in grilling.build_rapid_units() + grilling.build_grill_units()
                                         + grilling.build_cond_units() if antibiotics.is_abx_unit(u)]


def _next_grill_drill(req: NextDrillRequest):
    # Antibiotic cards are sequestered in the 🦠 Antibiotics tab (and out of breakouts).
    units = [u for u in grilling.build_grill_units() if not antibiotics.is_abx_unit(u)]
    history = drill_attempt_history()
    relevance = drill_relevance.unit_relevance(units, domain_weakness_scores())
    group = req.group
    if req.breakout_from:
        group = grilling.breakout_group(
            req.breakout_from, units,
            lambda u: drills._sampling_weight(drills.unit_accuracy(history.get(u["unit_id"], [])))
            * relevance.get(u["unit_id"], 1.0))
        if group is None:
            return JSONResponse({"error": "No grilling cards for that topic."}, status_code=404)
    pool = [u for u in units if not group or u["group"] == group]
    unit = drills.pick_next_unit(pool, req.recent, req.prev_unit_id, group, history,
                                 all_units=drills.build_units() + units, relevance=relevance, tz=req.tz)
    if unit is None:
        msg = ("No grilling cards yet — build them with python -m pipeline.build_grilling."
               if not units else "No grilling cards for that topic.")
        return JSONResponse({"error": msg}, status_code=404)
    return drills.drill_payload(unit, {})


def _serve_unit(unit: dict, core: list[dict] | None = None):
    """The payload for one chosen unit — checklist sections get their cached questions and item
    splits (generated now if missing, unless the background warm-up is already on it)."""
    if unit.get("source") == "frame":
        if unit["unit_id"].startswith(frameworks.CASE_PREFIX) and "@" not in unit["unit_id"]:
            unit = frameworks.case_with_seed(unit["unit_id"])  # draw this time's patient
        return drills.drill_payload(unit, {})
    if unit.get("source") in ("extra", "grill", "full", "rapid", "emerg", "cond", "abx", "img"):
        return drills.drill_payload(unit, {})
    core = core if core is not None else drills.build_units()
    if _drill_warm_lock.locked():
        # The background rebuild is generating these right now — don't block this drill ~30s on
        # a duplicate call; use what's cached (stale entries fall back to the plain template
        # question / whole items until the rebuild reaches this checklist).
        cache, parts = get_drill_prompts(), get_item_parts()
    else:
        cache = drills.ensure_prompts(core, checklist_ids={unit["checklist_id"]})
        parts = drills.ensure_parts(core, checklist_ids={unit["checklist_id"]})
    return drills.drill_payload(drills.with_parts(unit, parts), cache)


def _next_from_pool(units: list[dict], req: NextDrillRequest, none_msg: str, topic_msg: str):
    """Full exams and Rx rapid-fire: their own pool, weakness- and relevance-weighted."""
    pool = [u for u in units if not req.group or u["group"] == req.group]
    history = drill_attempt_history()
    unit = drills.pick_next_unit(pool, req.recent, req.prev_unit_id, req.group, history,
                                 relevance=drill_relevance.unit_relevance(pool, domain_weakness_scores()),
                                 tz=req.tz)
    if unit is None:
        return JSONResponse({"error": topic_msg if units else none_msg}, status_code=404)
    return _serve_unit(unit)


@app.post("/api/drills/next")
def api_next_drill(req: NextDrillRequest):
    if req.unit_id:
        unit = _find_drill_unit(req.unit_id)
        if unit is None:
            return JSONResponse({"error": "That drill no longer exists."}, status_code=404)
        return _serve_unit(unit)
    if req.source == "full":
        return _next_from_pool(drills.build_full_exam_units(), req, "No full exams.",
                               "No full exams for that topic — try All topics.")
    if req.source == "final":
        # 🏁 Just the whole-list drill of each must-know mnemonic (drills.FINAL_CHECKLISTS).
        final = [u for u in drills.build_units() if u["is_root"] and u["checklist_id"] in drills.FINAL_CHECKLISTS]
        return _next_from_pool(final, req, "No final checklists.", "No final checklists for that topic — try All topics.")
    if req.source in topic_tabs.TABS:
        # 👶 / 🤰: the same cards as in their own tabs (one schedule, whichever tab you do them in).
        belongs = topic_tabs.TABS[req.source]
        return _next_from_pool([u for u in _all_drill_units() if belongs(u)], req,
                               "No cards for this tab yet.", "No cards for that topic in this tab — try All topics.")
    if req.source == "abx":
        return _next_from_pool(_abx_pool(), req, "No antibiotic cards yet — build them with python -m pipeline.build_antibiotics.",
                               "No antibiotic cards for that topic — try All topics.")
    if req.source == "hx":
        core = [u for u in drills.build_units() if u["checklist_id"] in drills.HISTORY_MNEMONICS]
        if req.group:
            core = [u for u in core if u["group"] == req.group]
        history = drill_attempt_history()
        unit = drills.pick_next_unit(core, req.recent, req.prev_unit_id, req.group, history, all_units=core,
                                     relevance=drill_relevance.unit_relevance(core, domain_weakness_scores()),
                                     tz=req.tz)
        if unit is None:
            return JSONResponse({"error": "No history mnemonics for that topic — try All topics."}, status_code=404)
        return _serve_unit(unit)
    if req.source == "cond":
        units = grilling.build_cond_units()
        if req.facet in COND_FACETS:
            units = [u for u in units if u.get("format") == req.facet]
        return _next_from_pool(units, req,
                               "No condition cards yet — build them with python -m pipeline.build_conditions.",
                               "No condition cards for that topic — try All topics.")
    if req.source == "emerg":
        return _next_from_pool(drills.build_emergency_units(), req,
                               "No emergencies built yet — build them with python -m pipeline.build_emergencies.",
                               "No emergencies for that topic — try All topics.")
    if req.source == "frame":
        return _next_from_pool(frameworks.build_frame_units(), req, "No frameworks built yet.",
                               "No frameworks for that topic — try All topics.")
    if req.source == "rapid":
        return _next_from_pool([u for u in grilling.build_rapid_units() if not antibiotics.is_abx_unit(u)], req,
                               "No Rx rapid-fire cards yet — build them with python -m pipeline.build_rapidfire.",
                               "No Rx rapid-fire cards for that topic — try All topics.")
    if req.source == "grill" or req.breakout_from:
        return _next_grill_drill(req)
    core = drills.build_units()
    extras = station_extras.build_extra_units() if req.source in ("extras", "mix") else []
    if req.group:
        extras = [u for u in extras if u["group"] == req.group]
        core = [u for u in core if u["group"] == req.group]

    if req.source == "mine":
        pool = core
    elif req.source == "extras":
        pool = extras
        if not pool:
            prog = station_extras.build_progress()
            msg = (f"Station extras are still being built ({prog['done']}/{prog['total']} cases) — try again in a minute, or use Mix."
                   if prog["running"] else "No station extras for that topic yet.")
            return JSONResponse({"error": msg}, status_code=404)
    else:
        use_extras = extras and (not core or random.random() < EXTRAS_MIX_SHARE)
        pool = extras if use_extras else core

    history = drill_attempt_history()
    unit = drills.pick_next_unit(
        pool, req.recent, req.prev_unit_id, req.group, history,
        priors=station_extras.verdict_priors(extras) if extras else None,
        all_units=core + extras,
        relevance=drill_relevance.unit_relevance(pool, domain_weakness_scores()),
        tz=req.tz,
    )
    if unit is None:
        return JSONResponse({"error": "No drills available for that topic."}, status_code=404)
    return _serve_unit(unit, core)


def _all_drill_units() -> list[dict]:
    return (drills.build_units() + station_extras.build_extra_units() + grilling.build_grill_units()
            + drills.build_full_exam_units() + grilling.build_rapid_units() + frameworks.build_frame_units()
            + drills.build_emergency_units() + grilling.build_cond_units() + grilling.build_abx_units()
            + grilling.build_image_units())


def _unit_source(unit_id: str) -> str:
    if unit_id.startswith("x:"):
        return "extra"
    if unit_id.startswith("g:"):
        return "grill"
    if unit_id.startswith("r:"):
        return "rapid"
    if unit_id.startswith("f:"):
        return "frame"
    if unit_id.startswith("c:"):
        return "cond"
    if unit_id.startswith("a:"):
        return "abx"
    if unit_id.startswith("i:"):
        return "img"
    if unit_id.startswith(drills.FULL_EXAM_PREFIX):
        return "full"
    if unit_id.startswith(drills.EMERG_PREFIX):
        return "emerg"
    return "core"


# ---- ✏️ Editing a bank card (Rx, 🦠 Antibiotics, grilling, Conditions) to match your own study ----

_card_edit_lock = threading.Lock()
_BANK_PREFIX = {"r": "rapid", "g": "grill", "c": "cond", "a": "abx", "i": "img"}


def _locate_card(unit_id: str):
    """(file path, file data, card) for a bank card's unit id, or None."""
    prefix, _, card_id = unit_id.partition(":")
    directory = grilling.BANK_DIRS.get(_BANK_PREFIX.get(prefix, ""))
    if directory is None or not directory.is_dir():
        return None
    for path in sorted(directory.glob("*.json")):
        if path.name.startswith("_"):
            continue
        data = json.loads(path.read_text())
        card = next((c for c in data.get("cards", []) if c.get("id") == card_id), None)
        if card is not None:
            return path, data, card
    return None


def _card_view(unit_id: str, card: dict) -> dict:
    with_doses = _BANK_PREFIX.get(unit_id.split(":")[0]) in ("rapid", "abx")
    return {
        "unit_id": unit_id,
        "question": card["question"],
        "explanation": card.get("explanation", ""),
        "with_doses": with_doses,
        "user_edited": bool(card.get("user_edited")),
        "items": [{
            "short": it["short"],
            "detail": it.get("detail", ""),
            "accept": it.get("accept", []),
            "dose": ((it.get("dose") or {}).get("text") or "") if with_doses else "",
            "alternatives": [{"name": a["name"], "dose": (a.get("dose") or {}).get("text") or ""}
                             for a in it.get("alternatives") or []],
        } for it in card["items"]],
    }


@app.get("/api/drills/card")
def api_get_card(unit_id: str):
    found = _locate_card(unit_id)
    if found is None:
        return JSONResponse({"error": "That card can't be edited."}, status_code=404)
    return _card_view(unit_id, found[2])


class CardEditItem(BaseModel):
    short: str
    detail: str = ""
    accept: list[str] = []
    dose: str = ""
    alternatives: list[dict] = []  # [{"name", "dose"}]


class CardEditRequest(BaseModel):
    unit_id: str
    question: str
    explanation: str = ""
    items: list[CardEditItem]


@app.put("/api/drills/card")
def api_put_card(req: CardEditRequest):
    """Saves your edit straight into the card's bank file. The card is marked reviewed and
    user_edited: rebuilds, lesson passes and source checks never rewrite it. Its id (and so its
    attempt history and spaced-repetition schedule) is unchanged."""
    items = [it for it in req.items if it.short.strip()]
    if not req.question.strip() or not items:
        return JSONResponse({"error": "A card needs a question and at least one answer."}, status_code=400)
    with _card_edit_lock:
        found = _locate_card(req.unit_id)
        if found is None:
            return JSONResponse({"error": "That card can't be edited."}, status_code=404)
        path, data, card = found
        with_doses = _BANK_PREFIX.get(req.unit_id.split(":")[0]) in ("rapid", "abx")
        dose = lambda text: {"text": text.strip(), "quote": text.strip(), "accept": []} if text.strip() else None
        card["question"] = req.question.strip()
        card["explanation"] = req.explanation.strip()
        card["items"] = [{
            "short": it.short.strip(),
            "detail": it.detail.strip(),
            "accept": [a.strip() for a in it.accept if a.strip()],
            **({"dose": dose(it.dose)} if with_doses else {}),
            "alternatives": [{"name": a["name"].strip(), "accept": [a["name"].strip()],
                              "dose": dose(a.get("dose") or "") if with_doses else None}
                             for a in it.alternatives if (a.get("name") or "").strip()],
        } for it in items]
        card.update({"reviewed": True, "user_edited": datetime.now().isoformat(timespec="seconds")})
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
        tmp.replace(path)
    return _card_view(req.unit_id, card)


@app.get("/api/drills/search")
def api_search_drills(q: str = ""):
    """Free-text search across every drill — title, questions and the full answer key."""
    q = q.strip()[:200]
    if len(q) < 2:
        return {"results": []}
    units = _all_drill_units()
    history = drill_attempt_history()
    hits = drills.search_units(units, q, get_drill_prompts())
    out = []
    for h in hits:
        u = drills.with_parts(h["unit"])
        attempts = history.get(u["unit_id"], [])
        acc = drills.unit_accuracy(attempts)
        out.append({
            "unit_id": u["unit_id"],
            "title": u["title"],
            "group": u["group"],
            "source": u.get("source", "core"),
            "matched": h["matched"],
            "matched_question": h["matched_question"],
            "items": [{"short": it["short"], "detail": it.get("detail", ""),
                       "heading": it.get("heading"), "parts": it.get("parts") or []} for it in u["items"]],
            "explanation": u.get("explanation") or "",
            "attempts": len(attempts),
            "accuracy": None if acc is None else round(100 * acc),
        })
    return {"results": out}


@app.get("/api/drills/trend")
def api_drill_trend():
    """Every attempt's score in order — the drill trend chart smooths it client-side."""
    units = {u["unit_id"]: u for u in _all_drill_units()}
    out = []
    for a in drill_attempt_series():
        u = units.get(a["unit_id"])
        out.append({
            "t": a["created_at"],
            "score": round(100 * drills._attempt_accuracy(a), 1),
            "band": a.get("band"),
            "title": u["title"] if u else a["unit_id"],
            "group": u["group"] if u else None,
            "source": _unit_source(a["unit_id"]),
        })
    return {"attempts": out}


DEFAULT_DAILY_GOAL = 100


READBACK_MODES = ("all", "missed", "off")  # read the answer screen aloud before moving on


def _drill_settings() -> dict:
    return {"daily_goal": get_setting("drill_daily_goal", DEFAULT_DAILY_GOAL),
            "readback": get_setting("drill_readback", "all"),
            "exam_date": get_setting("drill_exam_date", srs.DEFAULT_EXAM_DATE)}


@app.get("/api/drills/daily")
def api_drill_daily(tz: str = "UTC"):
    """Attempts recorded so far today (in the browser's time zone) against the daily goal."""
    try:
        zone = ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError):
        zone = ZoneInfo("UTC")
    today = datetime.now(zone).date()
    done = sum(1 for a in drill_attempt_series()
               if datetime.fromisoformat(a["created_at"]).astimezone(zone).date() == today)
    return {"date": today.isoformat(), "done": done, **_drill_settings()}


class DrillSettingsRequest(BaseModel):
    daily_goal: int | None = None
    readback: str | None = None
    exam_date: str | None = None  # YYYY-MM-DD — spaced repetition aims at it


@app.get("/api/drills/settings")
def api_get_drill_settings():
    return _drill_settings()


@app.put("/api/drills/settings")
def api_put_drill_settings(req: DrillSettingsRequest):
    if req.daily_goal is not None:
        set_setting("drill_daily_goal", max(1, min(2000, req.daily_goal)))
    if req.readback in READBACK_MODES:
        set_setting("drill_readback", req.readback)
    if req.exam_date:
        try:
            set_setting("drill_exam_date", datetime.strptime(req.exam_date, "%Y-%m-%d").date().isoformat())
        except ValueError:
            return JSONResponse({"error": "Exam date must be YYYY-MM-DD."}, status_code=400)
    return _drill_settings()


class GradeDrillRequest(BaseModel):
    unit_id: str
    answer: str = ""
    acronym: str = ""
    # Already credited client-side (additive marks only): {"items", "parts", "acronym"} — the
    # model then reports only what's new (see drills.grade_answer).
    known: dict | None = None
    # Sequential full exams: mark ONLY these items (the open section) against ONLY the answer
    # from `offset` on (what was said since the section was opened). Indices and spans in the
    # response stay in the whole unit's / whole answer's terms.
    scope: list[int] | None = None
    offset: int = 0


@app.post("/api/drills/grade")
def api_grade_drill(req: GradeDrillRequest):
    """Marks the recall so far — called live as the candidate speaks/types, and once more on
    Done. Nothing is stored until the candidate confirms (and optionally overrides) the marking
    via POST /api/drills/attempt."""
    unit = _find_drill_unit(req.unit_id)
    if unit is None:
        return JSONResponse({"error": "not_found"}, status_code=404)
    unit = drills.with_parts(unit)
    scope = [i for i in (req.scope or []) if 0 <= i < len(unit["items"])]
    if scope:
        grade = _grade_scoped(unit, scope, req)
    else:
        grade = drills.grade_answer(unit["items"], req.answer, unit["acronym"],
                                    elsewhere=drills.checklist_context(unit), title=unit["title"],
                                    mode=drills.marking_mode(unit), known=req.known)
    if any(it.get("dose_of") is not None for it in unit["items"]):
        # Rx dose rows: a wrong dose is the dose question's miss, not also a wrong guess. Scoring
        # it as both made "drug + wrong dose" score below "drug" alone, punishing the attempt.
        for g in grade["extras"]:
            if g.get("kind") == "wrong" and drills.DOSE_RE.search(g.get("quote", "")):
                g["kind"] = "dose"
    return {
        "recalled": grade["recalled"],
        "implied": grade["implied"],  # entailed but not stated — half credit
        "parts": grade["parts"],  # {item index: [part indices named]} — compound items only
        "spans": grade["spans"],  # {item index: [start, end]} in `answer` — order + timing
        "extras": grade["extras"],  # guesses: [{quote, kind, start}]
        "chosen": grade.get("chosen", {}),  # {item index: alternative index} — Rx alternatives
        "graded_by": grade["graded_by"],
        "acronym_correct": grade["acronym"] or drills.acronym_correct(unit["acronym"], req.acronym),
    }


def _grade_scoped(unit: dict, scope: list[int], req: GradeDrillRequest) -> dict:
    """Marks a sequential full exam's open section: just its items, against just the words said
    since it was opened, so no step can tick early or from another section. Results are mapped
    back to whole-unit indices and whole-answer character positions."""
    offset = max(0, min(req.offset, len(req.answer)))
    text = req.answer[offset:]
    sub = [unit["items"][i] for i in scope]
    known = req.known or {}
    sub_known = {
        "items": [scope.index(i) for i in known.get("items") or [] if i in scope],
        "parts": {str(scope.index(int(i))): ks for i, ks in (known.get("parts") or {}).items() if int(i) in scope},
        "acronym": False,
    }
    g = drills.grade_answer(sub, text, None, title=unit["title"], mode=drills.marking_mode(unit), known=sub_known)
    back = lambda j: scope[int(j)]
    return {
        **g,
        "recalled": [back(j) for j in g["recalled"]],
        "implied": [back(j) for j in g["implied"]],
        "parts": {back(j): ks for j, ks in g["parts"].items()},
        "spans": {back(j): [a + offset, b + offset] for j, (a, b) in g["spans"].items()},
        "chosen": {back(j): k for j, k in (g.get("chosen") or {}).items()},
        "extras": [{**e, "start": e["start"] + offset} if isinstance(e.get("start"), int) else e for e in g["extras"]],
    }


class ReviewDrillRequest(BaseModel):
    unit_id: str
    answer: str = ""
    results: list[str] = []  # per item: "recalled" | "implied" | "missed"
    guesses: list[str] = []  # quotes of the guesses shown


@app.post("/api/drills/review")
def api_review_drill(req: ReviewDrillRequest):
    """After the results are shown: a coaching line for each missed/implied item (tied to what
    was actually said) and a verdict + note on each guess. Display only — scores don't change."""
    unit = _find_drill_unit(req.unit_id)
    if unit is None:
        return JSONResponse({"error": "not_found"}, status_code=404)
    unit = drills.with_parts(unit)
    return drills.review_answer(unit, req.answer, req.results, req.guesses)


@app.post("/api/drills/stt-token")
async def api_drill_stt_token():
    """Voice drills stream mic audio from the browser straight to ElevenLabs realtime STT
    (Scribe v2 Realtime, biased with each drill's keyterms) — this hands out the single-use
    token for that connection so the API key stays server-side."""
    try:
        return {"token": await voice.realtime_stt_token()}
    except Exception as e:
        logger.exception("Realtime STT token request failed")
        return JSONResponse({"error": f"Couldn't start live transcription: {e}"}, status_code=502)


@app.post("/api/drills/transcribe")
async def api_transcribe_drill(request: Request, unit_id: str | None = None):
    """Fallback for voice drills when realtime streaming can't connect: one spoken chunk (raw
    audio body) -> text via batch Scribe v2, still biased with the drill's keyterms."""
    audio = await request.body()
    if len(audio) < 500:
        return {"text": ""}
    mime = request.headers.get("content-type", "audio/webm").split(";")[0]
    unit = _find_drill_unit(unit_id) if unit_id else None
    try:
        text = await voice.speech_to_text(
            audio, mime_type=mime, model_id="scribe_v2",
            keyterms=drills.keyterms_for(unit) if unit else None,
        )
    except Exception as e:
        logger.exception("Drill STT failed")
        return JSONResponse({"error": f"Speech-to-text failed: {e}"}, status_code=502)
    return {"text": text}


class DrillAttemptRequest(BaseModel):
    unit_id: str
    checklist_id: str
    item_results: list[str]  # per item (acronym first, if any): "recalled" | "implied" | "partial" | "hinted" | "missed"
    credits: list[float] | None = None  # per item 0-1 (partial credit for compound items)
    hinted: bool = False     # hint was opened at some point (informational — scoring is per item)
    skipped: bool = False    # still scored: unrecalled items count as missed
    # Composite-score components (see app/drills.py: composite_score).
    guesses_wrong: int = 0
    guesses_off_list: int = 0
    out_of_order: int = 0
    duration_ms: int | None = None  # drill shown (+ reading allowance) -> last item named; complete only
    input_mode: str | None = None   # "voice" | "typed"
    answer: str | None = None       # the full answer as said/typed (+ typed mnemonic), for review
    extras: list[dict] | None = None  # guesses as marked: [{quote, kind, where?, dismissed}]


@app.post("/api/drills/attempt")
def api_record_drill_attempt(req: DrillAttemptRequest):
    # Credits only count what was named unaided (before any hint); compound items earn the
    # fraction of their parts named.
    if req.credits is not None and len(req.credits) == len(req.item_results):
        correct = round(sum(max(0.0, min(1.0, c)) for c in req.credits), 3)
    else:
        correct = sum(1 for r in req.item_results if r == "recalled")
    unit = _find_drill_unit(req.unit_id)
    ordered = bool(unit and unit.get("ordered"))
    n_items = drills.recall_targets(drills.with_parts(unit)) if unit else len(req.item_results)
    out_of_order = max(0, req.out_of_order) if ordered else 0
    scored = drills.composite_score(
        len(req.item_results), correct, max(0, req.guesses_wrong), max(0, req.guesses_off_list),
        out_of_order, n_items, req.duration_ms, req.input_mode,
        open_ended=bool(unit and (drills.is_bank_unit(unit) or drills.is_full_exam_unit(unit))),
    )
    insert_drill_attempt({
        # A worked case's id carries its patient's seed; spaced repetition tracks the case card.
        "unit_id": req.unit_id.split("@")[0],
        "checklist_id": req.checklist_id,
        "total_items": len(req.item_results),
        "correct_items": correct,
        "hinted": req.hinted,
        "skipped": req.skipped,
        "item_results": req.item_results,
        "guesses_wrong": max(0, req.guesses_wrong),
        "guesses_off_list": max(0, req.guesses_off_list),
        "out_of_order": out_of_order,
        "ordered": ordered,
        "duration_ms": req.duration_ms,
        "input_mode": req.input_mode,
        "score": scored["score"],
        "band": scored["band"],
        "answer": (req.answer or "")[:20000] or None,
        "extras": req.extras,
    })
    return {"status": "recorded", **scored}


class FlagDrillRequest(BaseModel):
    unit_id: str
    prompt: str
    answer: str | None = None
    reason: str | None = None  # one of drill_feedback.REASONS
    comment: str | None = None
    results: list[str] = []  # per item, as marked: "recalled" | "implied" | "partial" | "missed" | ...
    guesses: list[dict] = []  # [{quote, kind}]


@app.post("/api/drills/flag")
def api_flag_drill(req: FlagDrillRequest):
    """The candidate says the question (or its marking) failed them: log it with why and the
    marking context, take the question out of rotation now, and repair it in the background
    (app/drill_feedback.py). The attempt itself is not recorded by the client."""
    flag_id = insert_drill_flag(req.unit_id, req.prompt, (req.answer or "")[:20000] or None,
                                req.reason, (req.comment or "")[:2000] or None,
                                {"results": req.results, "guesses": req.guesses[:30]})
    if not req.unit_id.startswith(("x:", "g:", "r:", "f:")):
        drop_cached_question(req.unit_id, req.prompt)  # a grill flag retires the card until repaired
    unit = _find_drill_unit(req.unit_id)
    threading.Thread(target=drill_feedback.process_flag,
                     args=(flag_id, unit, req.prompt, req.answer, req.reason, req.comment,
                           {"results": req.results, "guesses": req.guesses[:30]}),
                     daemon=True).start()
    return {"status": "flagged", "flag_id": flag_id}


@app.get("/api/drills/flags")
def api_drill_flags():
    """Recent flags and what the repair did with each — shown in the drill Stats panel."""
    rows = recent_drill_flags(15)
    units = {u["unit_id"]: u for u in drills.build_units() + grilling.build_grill_units(include_retired=True)
             + drills.build_full_exam_units() + drills.build_emergency_units() + grilling.build_rapid_units(include_retired=True)
             + grilling.build_cond_units(include_retired=True) + grilling.build_abx_units(include_retired=True)
             + grilling.build_image_units(include_retired=True)
             + station_extras.build_extra_units() + frameworks.build_frame_units(include_retired=True)}
    return [{
        "id": r["id"],
        "created_at": r["created_at"],
        "title": units[r["unit_id"]]["title"] if r["unit_id"] in units else r["unit_id"],
        "prompt": r["prompt"],
        "reason": r.get("reason"),
        "comment": r.get("comment"),
        "status": r.get("status") or "done",
        "resolution": r.get("resolution"),
        "outcome": r.get("outcome"),
    } for r in rows]


@app.get("/api/sessions/{session_id}/report")
def api_get_report(session_id: str):
    report = get_stored_report(session_id)
    if report is None:
        return {"error": "not_graded_yet"}
    return report


async def send_json(ws: WebSocket, payload: dict):
    await ws.send_text(json.dumps(payload))


async def timer_loop(ws: WebSocket, state):
    """Drives reading -> station phase transitions and periodic timer ticks."""
    try:
        # Reading phase
        state.reading_deadline = time.monotonic() + state.case["reading_time_sec"]
        while state.phase == "reading":
            remaining = state.reading_deadline - time.monotonic()
            if remaining <= 0:
                break
            await send_json(ws, {"type": "timer", "phase": "reading", "remaining_sec": max(0, int(remaining))})
            await asyncio.sleep(1)
        if state.phase == "reading":
            await start_station(ws, state)

        # Station phase
        while state.phase == "station":
            remaining = state.station_deadline - time.monotonic()
            if remaining <= 0:
                break
            await send_json(ws, {"type": "timer", "phase": "station", "remaining_sec": max(0, int(remaining))})
            await asyncio.sleep(1)
        if state.phase == "station":
            await lock_and_grade(ws, state)
    except (WebSocketDisconnect, RuntimeError):
        pass


async def start_station(ws: WebSocket, state):
    state.phase = "station"
    state.station_deadline = time.monotonic() + state.case["station_time_sec"]
    await send_json(ws, {"type": "station_started", "duration": state.case["station_time_sec"]})


async def lock_and_grade(ws: WebSocket, state):
    async with state.lock:
        if state.phase == "locked":
            return
        state.phase = "locked"
    await send_json(ws, {"type": "station_ended"})
    await send_json(ws, {"type": "grading_started"})
    try:
        report = await run_grading(state)
        await send_json(ws, {"type": "graded", "report": report})
    except Exception as e:
        logger.exception("Grading failed for session %s", state.session_id)
        await send_json(ws, {"type": "error", "message": f"Grading failed: {e}"})


async def handle_utterance(ws: WebSocket, state, text: str):
    if not text.strip():
        return
    state.add_turn("candidate", text)
    await send_json(ws, {"type": "transcript", "speaker": "candidate", "text": text})

    if state.contains_wrap_up(text):
        await lock_and_grade(ws, state)
        return

    # Predictive cache: only for patient-target exchanges (see app/qa_cache.py for why), and only
    # once the background build from the reading window has actually finished.
    cache_hit = None
    if state.target == "patient" and state.qa_cache:
        cache_hit = match_question(text, state.qa_cache)

    if cache_hit is not None:
        reply_text = cache_hit["answer"]
        media_ids = []
        cached_audio_b64 = cache_hit.get("audio_b64")
        cached_audio_mime = cache_hit.get("mime")
    else:
        raw_reply = await asyncio.to_thread(roleplay.get_reply, state.case, state.turns, state.target)
        reply_text, media_ids = extract_media_tokens(raw_reply)
        cached_audio_b64 = None
        cached_audio_mime = None

    state.add_turn("roleplay", reply_text)
    await send_json(ws, {"type": "transcript", "speaker": "roleplay", "text": reply_text})

    for media_id in media_ids:
        entry = resolve_media(media_id)
        if entry is None:
            logger.warning("Roleplay model referenced unknown media id: %s", media_id)
            continue
        await send_json(
            ws,
            {
                "type": "media",
                "media_type": entry["type"],
                "url": entry["url"],
                # No caption sent to the candidate — manifest captions name the finding/diagnosis
                # (e.g. "ECG showing atrial fibrillation") for authoring/matching purposes, which
                # would hand the candidate the answer to what they're meant to interpret.
            },
        )

    if not state.voice_enabled:
        pass  # text-only mode — never call ElevenLabs TTS, not even for a cache hit's pre-synthesized audio
    elif cached_audio_b64:
        await send_json(ws, {"type": "audio", "mime": cached_audio_mime, "audio_b64": cached_audio_b64})
    else:
        speakable_text = strip_stage_directions(reply_text)
        if speakable_text:
            try:
                audio_bytes = await voice.text_to_speech(speakable_text, voice_id=state.voice_id)
                audio_b64 = base64.b64encode(audio_bytes).decode("ascii")
                await send_json(ws, {"type": "audio", "mime": "audio/mpeg", "audio_b64": audio_b64})
            except Exception:
                logger.exception("TTS failed; continuing with text-only reply")

    # Fire-and-forget — re-verifies ticks against the full transcript so far via a cheap Haiku
    # call, in the background, so it never adds latency to the reply the candidate is waiting on.
    asyncio.create_task(_verify_checklist_ticks_background(state))


async def _verify_checklist_ticks_background(state):
    try:
        checklists = relevant_checklists(state.case)
        item_texts = []
        seen = set()
        for cl in checklists:
            for text in flatten_leaf_items(cl["items"]):
                if text not in seen:
                    seen.add(text)
                    item_texts.append(text)
        transcript_text = grading.format_transcript(state.turns)
        ticked = await asyncio.to_thread(verify_ticked_items, item_texts, transcript_text)
        if state.ws is not None:
            await send_json(state.ws, {"type": "checklist_ticks_update", "ticked_labels": ticked})
    except Exception:
        logger.exception("Background checklist tick verification failed for session %s", state.session_id)


async def _refresh_checklist_refs_background(state):
    """Re-runs the Checklist Helper match (app/checklist_match.py) fresh at the start of every
    session, in the same reading-time background window as the QA cache build, rather than
    trusting the case's stored checklist_refs from whenever it was generated — the checklist
    library keeps growing, and a case generated before a new checklist existed would otherwise
    never surface it. Persists the refreshed match back onto the case too, and pushes it to the
    client so the Checklist Helper tab updates without the candidate doing anything."""
    try:
        refs = find_checklists_for_case(state.case)
        state.case["checklist_refs"] = refs
        update_case_checklist_refs(state.case["id"], refs)
        checklists = relevant_checklists(state.case)
        if state.ws is not None:
            await send_json(state.ws, {"type": "checklist_helper_refresh", "checklists": checklists})
    except Exception:
        logger.exception("Background checklist re-match failed for session %s", state.session_id)


async def _build_qa_cache_background(state):
    try:
        state.qa_cache = await ensure_qa_cache(state.case, state.voice_id, synthesize_audio=state.voice_enabled)
    except Exception:
        logger.exception("Background QA cache build failed for session %s", state.session_id)
        state.qa_cache = []


MEDIA_TOKEN_RE = re.compile(r"\{\{MEDIA:([a-zA-Z0-9_]+)\}\}")


def extract_media_tokens(text: str) -> tuple[str, list[str]]:
    """Strip {{MEDIA:id}} tokens out of a roleplay reply, returning the clean spoken text and
    the list of media ids to reveal. The token is an internal signal, never shown/spoken."""
    ids = MEDIA_TOKEN_RE.findall(text)
    clean = MEDIA_TOKEN_RE.sub("", text)
    clean = re.sub(r"\s{2,}", " ", clean).strip()
    return clean, ids


STAGE_DIRECTION_RE = re.compile(r"\*\*[^*]+\*\*|\*[^*]+\*")


def strip_stage_directions(text: str) -> str:
    """Removes **bold**/*italic* stage directions (e.g. "**tears well up in her eyes**") from
    text before it's sent to TTS. The system prompt already tells the model not to write these,
    but that's not fully reliable — this is the deterministic backstop. The full text (stage
    directions included) is still shown in the transcript for reading, just never spoken aloud."""
    clean = STAGE_DIRECTION_RE.sub("", text)
    clean = re.sub(r"\s{2,}", " ", clean).strip()
    return clean


@app.websocket("/ws/{session_id}")
async def ws_endpoint(ws: WebSocket, session_id: str):
    await ws.accept()
    state = SESSIONS.get(session_id)
    if state is None:
        await send_json(ws, {"type": "error", "message": "Unknown or expired session"})
        await ws.close()
        return
    state.ws = ws

    timer_task: asyncio.Task | None = None

    try:
        while True:
            message = await ws.receive()

            if message.get("type") == "websocket.disconnect":
                break

            if "text" in message and message["text"] is not None:
                data = json.loads(message["text"])
                mtype = data.get("type")

                if mtype == "start_reading":
                    if timer_task is None:
                        if state.voice_enabled:
                            try:
                                audio_bytes = await voice.text_to_speech(state.case["door_stem"])
                                audio_b64 = base64.b64encode(audio_bytes).decode("ascii")
                                await send_json(ws, {"type": "audio", "mime": "audio/mpeg", "audio_b64": audio_b64})
                            except Exception:
                                logger.exception("Door stem TTS failed; continuing text-only")
                        timer_task = asyncio.create_task(timer_loop(ws, state))
                        # Spend the reading window building the predictive response cache —
                        # fire-and-forget, state.qa_cache stays None (checked defensively) until
                        # this finishes; no effect on the reading/station flow either way.
                        asyncio.create_task(_build_qa_cache_background(state))
                        # Same reading-time window: re-match the Checklist Helper library fresh
                        # (see _refresh_checklist_refs_background) rather than trusting whatever
                        # was stored when this case was generated.
                        asyncio.create_task(_refresh_checklist_refs_background(state))

                elif mtype == "skip_reading":
                    if state.phase == "reading":
                        state.phase = "station"
                        if timer_task:
                            timer_task.cancel()
                        await start_station(ws, state)
                        timer_task = asyncio.create_task(timer_loop(ws, state))

                elif mtype == "text_utterance":
                    if state.phase == "station":
                        await handle_utterance(ws, state, data.get("text", ""))

                elif mtype == "set_target":
                    target = data.get("target")
                    if target in ("patient", "examiner") and target != state.target:
                        state.target = target
                        note = (
                            "Candidate is now addressing the examiner."
                            if target == "examiner"
                            else "Candidate is now addressing the patient."
                        )
                        state.add_turn("system", note)
                        await send_json(ws, {"type": "transcript", "speaker": "system", "text": note})

                elif mtype == "reveal_media":
                    # Guaranteed, deterministic media access — the roleplay model's own
                    # {{MEDIA:id}} token mechanism is a nice-to-have for in-character delivery,
                    # but shouldn't be the ONLY way to reach something the station's checklist
                    # actually requires. The candidate self-attests they've done the step that
                    # would prompt it (asked to see the ECG, etc.) via the Media tab.
                    media_id = data.get("media_id")
                    case_media_ids = {m["id"] for m in state.case.get("media", [])}
                    if media_id in case_media_ids:
                        entry = resolve_media(media_id)
                        if entry is not None:
                            await send_json(
                                ws,
                                {"type": "media", "media_type": entry["type"], "url": entry["url"]},
                            )
                            note = f"Candidate revealed media item '{media_id}' via the Media tab."
                            state.add_turn("system", note)
                            await send_json(ws, {"type": "transcript", "speaker": "system", "text": note})

                elif mtype == "end_station":
                    if timer_task:
                        timer_task.cancel()
                    await lock_and_grade(ws, state)

            elif "bytes" in message and message["bytes"] is not None:
                if state.phase != "station":
                    continue
                audio_bytes = message["bytes"]
                try:
                    text = await voice.speech_to_text(audio_bytes)
                except Exception:
                    logger.exception("STT failed")
                    await send_json(ws, {"type": "error", "message": "Speech-to-text failed, try again or use text input"})
                    continue
                await handle_utterance(ws, state, text)

    except WebSocketDisconnect:
        pass
    finally:
        if timer_task:
            timer_task.cancel()


app.mount("/media", StaticFiles(directory=str(MEDIA_DIR)), name="media")
if VAULT_MEDIA_DIR.exists():
    app.mount("/vault-media", StaticFiles(directory=str(VAULT_MEDIA_DIR)), name="vault_media")
else:
    logger.warning("VAULT_MEDIA_DIR %s does not exist; vault media disabled", VAULT_MEDIA_DIR)
(BASE_DIR / "drill_images").mkdir(exist_ok=True)  # image cards, hashed names (pipeline/build_image_cards.py)
app.mount("/drill-images", StaticFiles(directory=str(BASE_DIR / "drill_images")), name="drill_images")
app.mount("/", StaticFiles(directory=str(BASE_DIR / "static"), html=True), name="static")
