import asyncio
import os
import random
import time
import uuid
import logging
from pathlib import Path
from typing import Dict, Any
from collections import defaultdict

import anthropic
from fastapi import FastAPI, HTTPException, Header, BackgroundTasks
from urllib.parse import quote
from fastapi.staticfiles import StaticFiles
from fastapi.responses import Response, RedirectResponse

from models import (
    CandidateInfo, ScoreRequest, FinalReportRequest, SubmitAllRequest,
    AccessCodeValidate, AccessCodeGenerate, ValidationBatchRequest,
    IdentityLookup, SaveAnswerRequest, CameraSession, CameraStopped,
)
import assessment_types
import pqi_service
import pqi_scoring
import proctoring
import pm_results
import pqi_results
from ai_account import account_problem
import pqi_validation
from assessment_types import PLANT_MANAGER, PQI
from identity import resolve_employee, resolve_person, identity_configured, master_designations
from question_bank import load_questions, get_session_questions, REQUIRED_COMPETENCIES
from scorer import (
    score_question, review_pass,
    REVIEW_LOW_THRESHOLD, REVIEW_HIGH_THRESHOLD,
)
from report_generator import generate_final_report
from pdf_generator import generate_pdf
from database import (
    init_db, create_session, get_session, update_session,
    delete_session as db_delete_session, list_sessions, reset_session,
    create_access_code, get_access_code, consume_access_code,
    list_access_codes, delete_access_code,
    auto_fail_stale_processing,
    find_active_session, list_evaluations, session_identities,
    attempts_of, start_clock,
)
from datetime import datetime, timezone

# ─── v4.20 Watchdog config ──────────────────────────────────────────────────
# A pipeline that runs >15 min is almost certainly dead (Railway worker
# restart, OOM, asyncio task GC). The watchdog sweeps these on every
# admin sessions-list refresh and auto-fails them, breaking the manual
# Clear Lock + Rescore cycle.
WATCHDOG_TIMEOUT_MINUTES = int(os.environ.get("WATCHDOG_TIMEOUT_MINUTES", "15"))


def _now_utc() -> datetime:
    """UTC datetime with tz-aware marker — psycopg2 stores as TIMESTAMP."""
    return datetime.now(timezone.utc)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# ─── App Setup ───────────────────────────────────────────────────────────────
# On the HR platform (hr.rdcc.ai/srt) nginx strips the prefix before proxying,
# so the app still sees "/api/...". The browser does not — absolute URLs in the
# served HTML have to carry the prefix. ROOT_PATH is empty everywhere else
# (Railway, local), which makes every rewrite below a no-op.
ROOT_PATH = os.environ.get("ROOT_PATH", "").rstrip("/")

app = FastAPI(title="RDC SBCA Engine", version="4.0", root_path=ROOT_PATH)
STATIC_DIR = Path(__file__).parent / "static"
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

# Injected at the top of every page. Two jobs: expose the prefix to page
# scripts as window.BASE_PATH, and prefix root-absolute fetch() targets so the
# ~20 hardcoded fetch('/api/...') call sites need no edits.
_BASE_PATH_SHIM = """<script>
(function () {
  var B = "%s";
  window.BASE_PATH = B;
  if (!B) return;
  var nativeFetch = window.fetch.bind(window);
  window.fetch = function (input, init) {
    if (typeof input === "string" && input.charAt(0) === "/"
        && input.charAt(1) !== "/" && input.indexOf(B + "/") !== 0) {
      input = B + input;
    }
    return nativeFetch(input, init);
  };
})();
</script>"""

_page_cache: Dict[str, str] = {}


def _page(filename: str) -> Response:
    """Serve one of the static HTML pages with the mount prefix applied."""
    if filename not in _page_cache:
        html = (STATIC_DIR / filename).read_text(encoding="utf-8")
        if ROOT_PATH:
            # <link>/<img> are fetched by the parser, before any script runs,
            # so asset URLs must be correct in the markup itself.
            html = html.replace('="/static/', f'="{ROOT_PATH}/static/')
        html = html.replace("<head>", "<head>\n" + (_BASE_PATH_SHIM % ROOT_PATH), 1)
        _page_cache[filename] = html
    return Response(_page_cache[filename], media_type="text/html")

# ─── Config ──────────────────────────────────────────────────────────────────
ADMIN_PASSWORD     = os.environ.get("ADMIN_PASSWORD", "rdc@admin2024")
EXCEL_PATH         = os.environ.get("EXCEL_PATH", str(Path(__file__).parent / "data" / "RDC_SRT_Master_100.xlsx"))
# 90 minutes for both assessments (HR, 2026-09-26). 75 was too tight for the
# PQI pilot: one candidate left 13 of 30 situations blank and another 4, and
# blanks score 0 however much the candidate knew. Plant Manager moves to 90 as
# well, by the same decision — its scoring is untouched.
ASSESSMENT_MINUTES = int(os.environ.get("ASSESSMENT_MINUTES", "90"))

# v4.18: Boot-time visibility on the configured assessment duration. If
# Railway has ASSESSMENT_MINUTES set as an env var, the code default is
# overridden silently — this log line surfaces the conflict so we can
# verify what's actually live without guessing.
_env_assessment = os.environ.get("ASSESSMENT_MINUTES")
if _env_assessment is not None:
    print(
        f"[STARTUP] ASSESSMENT_MINUTES = {ASSESSMENT_MINUTES} "
        f"(via Railway env var '{_env_assessment}'). To use code default 90, "
        f"DELETE the ASSESSMENT_MINUTES env var on Railway."
    )
else:
    print(f"[STARTUP] ASSESSMENT_MINUTES = {ASSESSMENT_MINUTES} (code default — no env var set)")

# ─── Globals ─────────────────────────────────────────────────────────────────
questions_db = load_questions(EXCEL_PATH)
client       = anthropic.Anthropic(api_key=os.environ.get("ANTHROPIC_API_KEY", ""))

# The PQI master loads fail-closed: a missing or invalid workbook switches PQI
# off (codes cannot be generated or started, and the reason is shown in the
# admin console) while Plant Manager, which never reads it, runs as before.
pqi_service.load_current_master()

# In-memory cache for active sessions (synced to DB on key events)
_cache: Dict[str, Any] = {}

# Global pipeline concurrency cap. Scoring 30 questions per assessment =
# 30 Anthropic API calls. With N candidates submitting in parallel, we end
# up with ~N concurrent calls slamming the rate limit. Cap=2 keeps us under
# Haiku tier-1's 50 RPM (2 pipelines × ~30 calls per 90s ≈ 40 RPM).
# Applies to BOTH live candidate submissions and admin rescore requests.
_PIPELINE_MAX_CONCURRENT = 2
_pipeline_semaphore: asyncio.Semaphore | None = None


def _get_pipeline_semaphore() -> asyncio.Semaphore:
    """Lazily instantiate the semaphore on first use so it binds to the live event loop."""
    global _pipeline_semaphore
    if _pipeline_semaphore is None:
        _pipeline_semaphore = asyncio.Semaphore(_PIPELINE_MAX_CONCURRENT)
    return _pipeline_semaphore


async def _pipeline_guarded(session_id: str, source: str = "submit") -> None:
    """Run the scoring + report pipeline with global concurrency cap.
    Used for live submissions AND admin rescores — a single queue prevents
    a rush of live candidates from starving the Anthropic rate limit.
    """
    sem = _get_pipeline_semaphore()
    async with sem:
        logger.info(
            "Pipeline semaphore acquired for %s (source=%s, cap=%d)",
            session_id, source, _PIPELINE_MAX_CONCURRENT,
        )
        await process_assessment_async(session_id)


# Back-compat alias — existing call sites still reference _rescore_guarded.
async def _rescore_guarded(session_id: str) -> None:
    await _pipeline_guarded(session_id, source="rescore")


@app.on_event("startup")
async def startup():
    init_db()
    # Recording the PQI master in the database is bookkeeping for rescoring
    # old attempts; failing to do it must never keep the app from starting.
    try:
        pqi_service.register_current_master()
    except Exception as exc:
        logger.error("Could not register the PQI master in the database: %s", exc)


# ─── Page Routes ─────────────────────────────────────────────────────────────
@app.get("/")
async def index():
    return _page("index.html")

@app.get("/assessment")
async def assessment():
    return _page("assessment.html")

@app.get("/thank-you")
async def thank_you():
    return _page("thank-you.html")

@app.get("/admin")
async def admin():
    return _page("admin.html")

@app.get("/admin/camera-checks")
async def admin_camera_checks():
    return _page("camera-checks.html")

@app.get("/admin/report")
async def admin_report():
    return _page("report.html")

@app.get("/health")
async def health():
    return {"status": "ok", "questions_loaded": sum(len(v) for v in questions_db.values())}

# ─── API: Config ─────────────────────────────────────────────────────────────
@app.get("/api/config")
async def get_config():
    """What the pages need in order to name themselves.

    The engine name is one string for every assessment; everything that names a
    ROLE comes from the presentation registry, so a new assessment appears on
    the start page, the exam page and the console without any of them being
    edited. Nothing here is guidance or scoring material — it is the wording a
    candidate already sees.
    """
    return {
        "assessment_minutes": ASSESSMENT_MINUTES,
        "pqi_score_scale": pqi_scoring.CURRENT_SCALE,
        "engine_name": assessment_types.ENGINE_NAME,
        "assessment_order": assessment_types.ORDER,
        "assessments": assessment_types.presentation_map(),
    }

# ─── API: Admin Login ────────────────────────────────────────────────────────
# ─── Admin authentication ────────────────────────────────────────────────────
# On the HR platform nginx has already verified the caller against the HR
# allowlist and passes their address as X-Auth-Email. That header is blanked on
# every inbound request and re-set only from the auth_request result, so it
# cannot be forged by a caller.
#
# The password remains valid as a fallback, which keeps Railway and local
# development working unchanged. Note it doubles as the API token here — the
# login endpoint hands the password straight back — so SSO is a real
# improvement, not just convenience.
REQUIRE_SSO = os.environ.get("REQUIRE_SSO") == "true"


def _admin_identity(x_admin_token: str | None, x_auth_email: str | None) -> str | None:
    """Return who this admin is, or None if the request is not authorised."""
    if REQUIRE_SSO and x_auth_email:
        return x_auth_email
    if x_admin_token and x_admin_token == ADMIN_PASSWORD:
        return "admin"
    return None


@app.get("/api/admin/me")
async def admin_me(x_auth_email: str = Header(None)):
    """Lets the console skip its password prompt when the platform knows us.

    Only claims an identity when SSO is actually switched on. Reporting the
    header while REQUIRE_SSO is off would open the dashboard, whose requests
    then fail the token check and throw the user back to the login screen.
    """
    return {"email": x_auth_email if REQUIRE_SSO else None, "sso": REQUIRE_SSO}


@app.post("/api/admin/login")
async def admin_login(payload: dict):
    if payload.get("password") == ADMIN_PASSWORD:
        return {"success": True, "token": ADMIN_PASSWORD}
    raise HTTPException(status_code=401, detail="Invalid password")

# ─── Helper: get session from cache or DB ────────────────────────────────────
def _get(session_id: str) -> dict | None:
    if session_id in _cache:
        return _cache[session_id]
    session = get_session(session_id)
    if session:
        _cache[session_id] = session
    return session


# ─── API: Admin — List Sessions ──────────────────────────────────────────────
@app.get("/api/admin/sessions")
async def admin_list_sessions(background_tasks: BackgroundTasks,
                              x_admin_token: str = Header(None), x_auth_email: str = Header(None)):
    if not _admin_identity(x_admin_token, x_auth_email):
        raise HTTPException(status_code=401, detail="Unauthorized")

    # Before the sweep below, so that an attempt the camera checks stopped is
    # recorded as suspended and never submitted for scoring by itself.
    watched = await asyncio.to_thread(_sync_camera)

    # A PQI attempt left open well past its deadline is over. Submit the
    # answers it saved, so HR gets a result without chasing the candidate.
    # Plant Manager sessions have no server deadline and are never touched.
    try:
        expired = pqi_service.expired_session_ids()
        held = await asyncio.to_thread(proctoring.stopped, expired)
        for sid in expired:
            if sid in held:
                _suspend(sid, held[sid])
                continue
            if _begin_processing(sid):
                background_tasks.add_task(_pipeline_guarded, sid, "pqi-expired")
                logger.info("PQI attempt %s passed its deadline; submitted with saved answers", sid)
    except Exception as exc:
        logger.warning("Expired-PQI sweep failed (non-fatal): %s", exc)

    # v4.20 watchdog: sweep stale 'processing' sessions before returning the
    # list. Any session that's been processing >WATCHDOG_TIMEOUT_MINUTES is
    # almost certainly dead (Railway worker restart, OOM, asyncio task GC).
    # Auto-flip to 'failed' so admin can Rescore without the manual Clear
    # Lock step. Watchdog is idempotent and bounded — safe on every refresh.
    try:
        auto_failed = auto_fail_stale_processing(timeout_minutes=WATCHDOG_TIMEOUT_MINUTES)
        if auto_failed:
            # Flush stale cache entries so the list returns fresh state
            for sid in list(_cache.keys()):
                cached = _cache.get(sid)
                if cached and cached.get("status") == "processing":
                    _cache.pop(sid, None)
            logger.info("Watchdog freed %d stuck session(s) on sessions-list refresh", auto_failed)
    except Exception as exc:
        # Watchdog must NEVER break the list endpoint — log and continue
        logger.warning("Watchdog sweep failed (non-fatal): %s", exc)

    rows = list_sessions()
    for row in rows:
        seen = watched.get(row["session_id"])
        if seen:
            row["camera"] = {"id": seen["id"], "colour": proctoring.colour(seen), "state": proctoring.state_words(seen),
                             "reasons": proctoring.reasons(seen)}
    return rows


# ─── API: Admin — Watchdog (manual trigger) ──────────────────────────────────
@app.post("/api/admin/watchdog")
async def admin_watchdog(timeout_minutes: int | None = None,
                          x_admin_token: str = Header(None), x_auth_email: str = Header(None)):
    """Manually run the stuck-pipeline watchdog. Returns count of auto-failed
    sessions. The watchdog also runs implicitly on every /api/admin/sessions
    call, so you usually don't need this — but it's available for forced sweeps.
    """
    if not _admin_identity(x_admin_token, x_auth_email):
        raise HTTPException(status_code=401, detail="Unauthorized")
    minutes = timeout_minutes if timeout_minutes is not None else WATCHDOG_TIMEOUT_MINUTES
    count = auto_fail_stale_processing(timeout_minutes=minutes)
    # Flush stale cache so subsequent list returns the freshly-failed state
    if count:
        for sid in list(_cache.keys()):
            cached = _cache.get(sid)
            if cached and cached.get("status") == "processing":
                _cache.pop(sid, None)
    return {"auto_failed": count, "timeout_minutes": minutes}

# ─── API: Admin — Get Report ─────────────────────────────────────────────────
@app.get("/api/admin/report/{session_id}")
async def get_report(session_id: str, x_admin_token: str = Header(None), x_auth_email: str = Header(None)):
    if not _admin_identity(x_admin_token, x_auth_email):
        raise HTTPException(status_code=401, detail="Unauthorized")
    session = _get(session_id)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")
    report = session.get("report")
    if not report:
        raise HTTPException(status_code=404, detail="Report not yet generated")
    return {"candidate": session["candidate"], "report": report, "scores": session.get("scores", {}),
            "assessment_type": session.get("assessment_type") or PLANT_MANAGER}

# ─── API: Admin — Delete Session ─────────────────────────────────────────────
@app.delete("/api/admin/session/{session_id}")
async def delete_session_endpoint(session_id: str, x_admin_token: str = Header(None), x_auth_email: str = Header(None)):
    if not _admin_identity(x_admin_token, x_auth_email):
        raise HTTPException(status_code=401, detail="Unauthorized")
    _cache.pop(session_id, None)
    if not db_delete_session(session_id):
        raise HTTPException(status_code=404, detail="Session not found")
    return {"deleted": True}

# ─── API: Admin — Quick Test ─────────────────────────────────────────────────
@app.post("/api/admin/quick-test")
async def admin_quick_test(
    payload: dict,
    background_tasks: BackgroundTasks,
    x_admin_token: str = Header(None), x_auth_email: str = Header(None),
):
    if not _admin_identity(x_admin_token, x_auth_email):
        raise HTTPException(status_code=401, detail="Unauthorized")

    import datetime
    session_id = str(uuid.uuid4())
    candidate  = {
        "candidate_name":  payload.get("candidate_name",  "Test Candidate"),
        "plant_location":  payload.get("plant_location",  "Test Plant – Admin"),
        "assessment_date": payload.get("assessment_date",
                                       datetime.date.today().isoformat()),
    }
    quick_type = assessment_types.normalise(payload.get("assessment_type"))
    if quick_type is None:
        raise HTTPException(status_code=400, detail="Unknown assessment type.")
    if quick_type == PQI:
        return _start_pqi_quick_test(candidate, background_tasks)
    questions = get_session_questions(questions_db, per_competency=3)

    dummy_answer = (
        "I would first assess the situation carefully by reviewing all available data "
        "and consulting with my team and relevant stakeholders. I would identify the "
        "root cause using a structured approach, implement preventive and corrective "
        "actions following RDC protocols, document everything, and ensure follow-up "
        "to prevent recurrence. Safety and operational discipline are my top priorities "
        "throughout this process."
    )
    dummy_answers = {q["srt_id"]: dummy_answer for q in questions}

    session = create_session(session_id, candidate, questions)
    session["collected_answers"] = dummy_answers
    session["status"] = "processing"
    _cache[session_id] = session
    update_session(session_id, status="processing", collected_answers=dummy_answers,
                   processing_started_at=_now_utc())

    background_tasks.add_task(process_assessment_async, session_id)
    logger.info("Admin quick-test session %s started (%d questions)", session_id, len(questions))
    return {"session_id": session_id, "status": "processing", "total": len(questions)}


# ─── API: Admin — Force Reset stuck session ──────────────────────────────────
@app.post("/api/admin/force-reset/{session_id}")
async def force_reset_endpoint(session_id: str, x_admin_token: str = Header(None), x_auth_email: str = Header(None)):
    if not _admin_identity(x_admin_token, x_auth_email):
        raise HTTPException(status_code=401, detail="Unauthorized")
    session = _get(session_id)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")
    _refuse_held(session)
    reset_session(session_id)
    _cache.pop(session_id, None)
    logger.info("Admin force-reset session %s", session_id)
    return {"reset": True, "session_id": session_id}


# ─── API: Admin — Rescore a single session from persisted transcripts ────────
@app.post("/api/admin/rescore/{session_id}")
async def rescore_session(
    session_id: str,
    background_tasks: BackgroundTasks,
    force_full: bool = False,
    x_admin_token: str = Header(None), x_auth_email: str = Header(None),
):
    """Re-run scoring + report + PDF against transcripts already in collected_answers.
    No candidate involvement needed — answers are loaded from Postgres.

    Modes:
      • Default (smart resume): preserves valid prior scores, only re-runs
        errored or missing questions. Use after deploys / for stuck sessions.
      • force_full=true: WIPES all prior scores and re-runs all 30 questions.
        Use when the skill prompt has changed and you want the new
        calibration applied to every question (not just the failed ones).
    """
    if not _admin_identity(x_admin_token, x_auth_email):
        raise HTTPException(status_code=401, detail="Unauthorized")

    session = _get(session_id)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")
    _refuse_held(session)

    collected = session.get("collected_answers") or {}
    if not collected:
        raise HTTPException(
            status_code=400,
            detail="Session has no stored candidate answers — cannot rescore.",
        )

    if force_full:
        # ── FULL RESCORE: wipe scores → all 30 questions re-run under
        # whatever skill prompt is currently deployed. Use for calibration
        # tests after a prompt change. The pipeline will see an empty
        # scores dict and score every question fresh.
        pqi_fields = (pqi_service.full_rescore_fields(session)
                      if session.get("assessment_type") == PQI else {})
        session["scores"]    = {}
        session["report"]    = None
        session["pdf_bytes"] = None
        session["pdf_error"] = None
        session["error"]     = None
        session["status"]    = "processing"
        session["progress"]  = 0
        session.update(pqi_fields)
        _cache[session_id]   = session

        update_session(
            session_id,
            scores={},
            report=None,
            pdf_bytes=None,
            pdf_error=None,
            error=None,
            status="processing",
            progress=0,
            processing_started_at=_now_utc(),
            **pqi_fields,
        )

        background_tasks.add_task(_pipeline_guarded, session_id, "rescore-full")
        logger.info(
            "Admin FORCE-FULL rescore for %s (%d answers, all scores wiped, "
            "30 fresh API calls queued, semaphore cap=%d)",
            session_id, len(collected), _PIPELINE_MAX_CONCURRENT,
        )
        return {
            "status":           "rescoring",
            "mode":             "force-full",
            "session_id":       session_id,
            "answers":          len(collected),
            "resumed_scores":   0,
            "questions_to_run": 30,
        }

    # v4.15: SMART RESUME (default). Don't wipe scores — preserve them so
    # the pipeline can skip already-scored questions and only retry errors
    # / missing ones. Wipe only the derived artifacts (report, pdf) that
    # need regeneration after any score change.
    existing_scores = session.get("scores") or {}
    session["report"]    = None
    session["pdf_bytes"] = None
    session["pdf_error"] = None
    session["error"]     = None
    session["status"]    = "processing"
    valid_prior = sum(
        1 for v in existing_scores.values()
        if (v or {}).get("score", 0) > 0 or
           "Question not answered" in str(((v or {}).get("improvements") or [""])[0])
    )
    session["progress"]  = valid_prior
    _cache[session_id]   = session

    update_session(
        session_id,
        report=None,
        pdf_bytes=None,
        pdf_error=None,
        error=None,
        status="processing",
        progress=valid_prior,
        processing_started_at=_now_utc(),
    )

    background_tasks.add_task(_pipeline_guarded, session_id, "rescore")
    logger.info(
        "Admin rescore scheduled for session %s (%d answers, %d valid prior scores preserved, "
        "queued behind pipeline semaphore cap=%d)",
        session_id, len(collected), valid_prior, _PIPELINE_MAX_CONCURRENT,
    )
    return {
        "status":           "rescoring",
        "mode":             "smart-resume",
        "session_id":       session_id,
        "answers":          len(collected),
        "resumed_scores":   valid_prior,
        "questions_to_run": 30 - valid_prior,
    }


# ─── API: Admin — Bulk rescore all stuck sessions (30/30 but not completed) ──
# ─── API: Admin — re-issue PQI reports on the current score scale ──────────
async def _reissue_guarded(session_id: str) -> None:
    """Re-issue one PQI report in the shared pipeline queue (one AI call)."""
    async with _get_pipeline_semaphore():
        session = _get(session_id)
        if session:
            await pqi_service.reissue_report(session_id, session, client)


def _begin_reissue(session_id: str) -> dict | None:
    """Flip a finished PQI attempt to 'processing' for a re-issue. None if it is not one."""
    session = _get(session_id)
    if (not session or session.get("assessment_type") != PQI or session.get("status") != "completed"
            or not session.get("report")):
        return None
    session.update(status="processing", error=None)
    _cache[session_id] = session
    update_session(session_id, status="processing", error=None, processing_started_at=_now_utc())
    return session


@app.post("/api/admin/pqi/reissue/{session_id}")
async def reissue_pqi_report(session_id: str, background_tasks: BackgroundTasks,
                             x_admin_token: str = Header(None), x_auth_email: str = Header(None)):
    """Re-issue a finished PQI report on the current score scale, from its stored evaluations.

    No SRT is evaluated again, so the levels, the second-review outcome and the
    readiness decision stay exactly as recorded. The percentages, the narrative
    (one AI call) and the PDF are produced afresh. If it fails, the old report
    stays and the attempt returns to 'completed'.
    """
    if not _admin_identity(x_admin_token, x_auth_email):
        raise HTTPException(status_code=401, detail="Unauthorized")
    if not _begin_reissue(session_id):
        raise HTTPException(status_code=409, detail="Only a completed PQI attempt with a report can be re-issued.")
    background_tasks.add_task(_reissue_guarded, session_id)
    logger.info("Admin re-issue of PQI report %s on scale %s queued", session_id, pqi_scoring.CURRENT_SCALE)
    return {"status": "reissuing", "session_id": session_id, "scale": pqi_scoring.CURRENT_SCALE}


@app.post("/api/admin/pqi/reissue-all")
async def reissue_all_pqi_reports(background_tasks: BackgroundTasks,
                                  x_admin_token: str = Header(None), x_auth_email: str = Header(None)):
    """Re-issue every completed PQI report that is not yet on the current scale."""
    if not _admin_identity(x_admin_token, x_auth_email):
        raise HTTPException(status_code=401, detail="Unauthorized")
    queued = []
    for s in list_sessions():
        if s.get("assessment_type") != PQI or s.get("status") != "completed":
            continue
        if ((s.get("pqi_headline") or {}).get("scale")) == pqi_scoring.CURRENT_SCALE:
            continue
        if _begin_reissue(s["session_id"]):
            background_tasks.add_task(_reissue_guarded, s["session_id"])
            queued.append({"session_id": s["session_id"], "name": s.get("candidate_name")})
    logger.info("Admin re-issue of %d PQI report(s) on scale %s queued", len(queued), pqi_scoring.CURRENT_SCALE)
    return {"status": "reissuing", "scale": pqi_scoring.CURRENT_SCALE, "queued": queued}


# ─── API: Admin — PQI scoring-engine validation (Rubric v2) ──────────────────
@app.post("/api/admin/pqi/rescore-all")
async def rescore_all_pqi(background_tasks: BackgroundTasks, include_current: bool = False,
                          x_admin_token: str = Header(None), x_auth_email: str = Header(None)):
    """Full re-score of every PQI attempt with stored answers under the current rubric.

    The validation step after a rubric change: every candidate is re-scored
    with the same prompt and model, so results are never compared across
    evaluator versions. Each attempt keeps the headline of the report it
    replaces (report_history). Attempts already completed on the current rubric
    are skipped unless include_current=true; attempts still being taken or
    already processing are never touched.
    """
    if not _admin_identity(x_admin_token, x_auth_email):
        raise HTTPException(status_code=401, detail="Unauthorized")
    rubric = pqi_service.CURRENT_RUBRIC
    queued, skipped = [], []
    for s in list_sessions():
        if s.get("assessment_type") != PQI:
            continue
        sid, name = s["session_id"], s.get("candidate_name")
        if s.get("status") in ("in_progress", "processing", *HELD):
            skipped.append({"session_id": sid, "name": name, "reason": s.get("status")})
            continue
        if (s.get("collected_count") or 0) <= 0:
            skipped.append({"session_id": sid, "name": name, "reason": "no stored answers"})
            continue
        if (not include_current and s.get("status") == "completed"
                and (s.get("pqi_headline") or {}).get("rubric") == rubric):
            skipped.append({"session_id": sid, "name": name, "reason": f"already on {rubric}"})
            continue
        full = _get(sid)
        if not full or not (full.get("collected_answers") or {}):
            skipped.append({"session_id": sid, "name": name, "reason": "no answers in record"})
            continue
        fields = pqi_service.full_rescore_fields(full)
        full.update(scores={}, report=None, pdf_bytes=None, pdf_error=None, error=None,
                    status="processing", progress=0, **fields)
        _cache[sid] = full
        update_session(sid, scores={}, report=None, pdf_bytes=None, pdf_error=None, error=None,
                       status="processing", progress=0, processing_started_at=_now_utc(), **fields)
        background_tasks.add_task(_pipeline_guarded, sid, "pqi-rescore-all")
        queued.append({"session_id": sid, "name": name})
    logger.info("Admin PQI re-score of %d attempt(s) under %s queued (%d skipped)", len(queued), rubric, len(skipped))
    return {"status": "rescoring", "rubric": rubric, "queued": queued, "skipped": skipped,
            "concurrency": _PIPELINE_MAX_CONCURRENT}


@app.get("/api/admin/pqi/validation.xlsx")
async def pqi_validation_workbook(x_admin_token: str = Header(None), x_auth_email: str = Header(None)):
    """The validation table HR asked for after a rubric change, as Excel."""
    if not _admin_identity(x_admin_token, x_auth_email):
        raise HTTPException(status_code=401, detail="Unauthorized")
    sessions = []
    for s in list_sessions():
        if s.get("assessment_type") == PQI:
            full = _get(s["session_id"])
            if full:
                sessions.append({**full, "session_id": s["session_id"]})
    data = pqi_validation.build_workbook(sessions)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M")
    return Response(data, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="PQI_Validation_{stamp}.xlsx"',
                             "Cache-Control": "no-store"})


async def _results_inputs(assessment_type: str):
    """Every attempt of one type, who each belongs to, and their current designations."""
    sessions = []
    for s in list_sessions():
        if s.get("assessment_type") == assessment_type:
            full = _get(s["session_id"])
            if full:
                sessions.append({**full, "session_id": s["session_id"]})
    identities = session_identities([s["session_id"] for s in sessions])
    designations = await asyncio.to_thread(
        master_designations, [i.get("employee_code") for i in identities.values()])
    return sessions, identities, designations


def _xlsx(data: bytes, prefix: str) -> Response:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
    return Response(data, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="{prefix}_{stamp}.xlsx"',
                             "Cache-Control": "no-store"})


@app.get("/api/admin/pm/results.xlsx")
async def pm_results_workbook(x_admin_token: str = Header(None), x_auth_email: str = Header(None)):
    """HR's Plant Manager results report, in the PQI report's layout. No AI calls."""
    if not _admin_identity(x_admin_token, x_auth_email):
        raise HTTPException(status_code=401, detail="Unauthorized")
    sessions, identities, designations = await _results_inputs(PLANT_MANAGER)
    data = pm_results.build_results(sessions, identities, designations, REQUIRED_COMPETENCIES, READINESS_TIERS)
    return _xlsx(data, "PlantManager_Results")


@app.get("/api/admin/pqi/results.xlsx")
async def pqi_results_workbook(x_admin_token: str = Header(None), x_auth_email: str = Header(None)):
    """HR's PQI results report: one row per candidate — who they are, the headline
    scores, readiness and the ten competency scores. No AI calls."""
    if not _admin_identity(x_admin_token, x_auth_email):
        raise HTTPException(status_code=401, detail="Unauthorized")
    sessions, identities, designations = await _results_inputs(PQI)
    try:
        master = pqi_service.current_master()
    except pqi_service.PqiUnavailable:
        master = None
    data = pqi_results.build_results(sessions, identities, designations, master)
    return _xlsx(data, "PQI_Results")


@app.post("/api/admin/rescore-stuck")
async def rescore_stuck_sessions(
    background_tasks: BackgroundTasks,
    x_admin_token: str = Header(None), x_auth_email: str = Header(None),
):
    """Rescue path for a batch that got stuck in 'In Progress' state despite
    having all 30 answers in the database. Schedules a rescore for each
    eligible session — the pipeline semaphore serializes them cleanly.
    """
    if not _admin_identity(x_admin_token, x_auth_email):
        raise HTTPException(status_code=401, detail="Unauthorized")

    summary = list_sessions()
    scheduled: list[str] = []
    skipped:   list[dict] = []

    for s in summary:
        sid          = s["session_id"]
        is_done      = s.get("status") == "completed"
        # Any non-completed session with AT LEAST ONE stored transcript is
        # eligible. Partial submits (e.g. 21/30) are still rescorable — the
        # scorer handles empty answers by returning 0 immediately without an
        # API call. Without this, a candidate who submitted partially (like
        # Sateshwar) would be permanently stuck because the UI had no way to
        # kick off their rescore.
        has_any_answers = (s.get("collected_count", 0) > 0)
        eligible     = (not is_done) and has_any_answers and s.get("status") not in HELD
        if not eligible:
            continue

        full = _get(sid)
        if not full:
            skipped.append({"session_id": sid, "reason": "not found"})
            continue
        collected = full.get("collected_answers") or {}
        if not collected:
            skipped.append({"session_id": sid, "reason": "no stored answers"})
            continue

        # v4.15: SMART RESUME — preserve prior scores. Pipeline skips
        # already-validly-scored questions, only retries errors / missing.
        existing = full.get("scores") or {}
        valid_prior = sum(
            1 for v in existing.values()
            if (v or {}).get("score", 0) > 0 or
               "Question not answered" in str(((v or {}).get("improvements") or [""])[0])
        )
        full["report"]    = None
        full["pdf_bytes"] = None
        full["pdf_error"] = None
        full["error"]     = None
        full["status"]    = "processing"
        full["progress"]  = valid_prior
        _cache[sid]       = full

        update_session(
            sid,
            report=None,
            pdf_bytes=None,
            pdf_error=None,
            error=None,
            status="processing",
            progress=valid_prior,
            processing_started_at=_now_utc(),
        )
        background_tasks.add_task(_pipeline_guarded, sid, "rescore-stuck")
        scheduled.append({"session_id": sid, "resumed_scores": valid_prior})

    logger.info(
        "Admin bulk-rescore of stuck sessions: %d scheduled, %d skipped "
        "(semaphore cap=%d)",
        len(scheduled), len(skipped), _PIPELINE_MAX_CONCURRENT,
    )
    return {
        "scheduled":    len(scheduled),
        "session_ids":  scheduled,
        "skipped":      skipped,
        "concurrency":  _PIPELINE_MAX_CONCURRENT,
    }


# ─── API: Admin — Bulk FORCE-FULL rescore (re-baseline under current skill) ──
@app.post("/api/admin/rescore-validation-batch")
async def rescore_validation_batch(
    background_tasks: BackgroundTasks,
    payload: ValidationBatchRequest | None = None,
    x_admin_token: str = Header(None), x_auth_email: str = Header(None),
):
    """Force-full rescore a set of sessions to RE-BASELINE them under the
    current skill version (v2.5). Unlike smart-resume, this WIPES all prior
    scores so every question is re-scored fresh — required after a skill
    calibration change (9-cap, double-pass, per-competency rules) so the new
    logic applies to all 30 questions.

    Body (all optional):
      {"names": ["Dibyendu Pal", ...]}   → match by candidate name (case-insensitive)
      {"session_ids": [...]}             → match by session id
      {} or no body                      → ALL completed sessions with answers
    Sessions queue behind the pipeline semaphore (cap=2).

    Cost note: ~30 Sonnet calls per candidate (~$0.43 each). 36 candidates
    ≈ $15.5; 102 ≈ $44. With caching + cap=2 expect ~20-40 min for 36.
    """
    if not _admin_identity(x_admin_token, x_auth_email):
        raise HTTPException(status_code=401, detail="Unauthorized")

    payload = payload or ValidationBatchRequest()
    target_ids   = set(payload.session_ids) if payload.session_ids else None
    target_names = (
        {n.strip().lower() for n in payload.names if n and n.strip()}
        if payload.names else None
    )

    summary = list_sessions()
    scheduled: list[str] = []
    skipped:   list[dict] = []
    matched_names: set = set()

    for s in summary:
        sid  = s["session_id"]
        name = (s.get("candidate_name") or "").strip()
        # Selection filters
        if target_ids is not None and sid not in target_ids:
            continue
        if target_names is not None:
            if name.lower() not in target_names:
                continue
            matched_names.add(name.lower())
        if s.get("status") in HELD:
            skipped.append({"session_id": sid, "name": name, "reason": "suspended by the camera checks"})
            continue
        if (s.get("collected_count", 0) or 0) <= 0:
            skipped.append({"session_id": sid, "name": name, "reason": "no stored answers"})
            continue
        full = _get(sid)
        if not full or not (full.get("collected_answers") or {}):
            skipped.append({"session_id": sid, "name": name, "reason": "no answers in record"})
            continue

        # FORCE-FULL wipe — every question re-scored under v2.5
        pqi_fields = pqi_service.full_rescore_fields(full) if full.get("assessment_type") == PQI else {}
        full["scores"]    = {}
        full["report"]    = None
        full["pdf_bytes"] = None
        full["pdf_error"] = None
        full["error"]     = None
        full["status"]    = "processing"
        full["progress"]  = 0
        full.update(pqi_fields)
        _cache[sid]       = full
        update_session(
            sid, scores={}, report=None, pdf_bytes=None, pdf_error=None,
            error=None, status="processing", progress=0,
            processing_started_at=_now_utc(), **pqi_fields,
        )
        background_tasks.add_task(_pipeline_guarded, sid, "rescore-validation-batch")
        scheduled.append(name or sid)

    # Names requested but not found in any session (typos / not in DB)
    unmatched_names = []
    if target_names is not None:
        unmatched_names = sorted(target_names - matched_names)

    logger.info(
        "Admin validation-batch FORCE-FULL: %d scheduled, %d skipped, %d unmatched names (cap=%d)",
        len(scheduled), len(skipped), len(unmatched_names), _PIPELINE_MAX_CONCURRENT,
    )
    return {
        "mode":            "force-full-batch",
        "scheduled":       len(scheduled),
        "scheduled_names": scheduled,
        "skipped":         skipped,
        "unmatched_names": unmatched_names,
        "concurrency":     _PIPELINE_MAX_CONCURRENT,
    }


# ─── API: Admin — Diagnose a session (why is it stuck?) ──────────────────────
@app.get("/api/admin/diagnose/{session_id}")
async def diagnose_session(session_id: str, x_admin_token: str = Header(None), x_auth_email: str = Header(None)):
    """Return granular session state so admin can see WHY a session isn't
    flipping to 'completed'. Use this when a session is stuck 'In Progress'
    and you want to know: is it genuinely processing? Did scoring complete?
    Did report gen fail? Is the error field populated?
    """
    if not _admin_identity(x_admin_token, x_auth_email):
        raise HTTPException(status_code=401, detail="Unauthorized")
    session = _get(session_id)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")

    collected = session.get("collected_answers") or {}
    scores    = session.get("scores") or {}
    report    = session.get("report")
    pdf_bytes = session.get("pdf_bytes")

    answered_nonempty = sum(1 for v in collected.values() if (v or "").strip())

    # v4.15: Decompose the scores dict into resume-relevant buckets.
    #   • valid_scored = real scores from a successful API call (score > 0)
    #   • legit_zeros  = score=0 because transcript was empty (legitimate)
    #   • error_zeros  = score=0 because the API call failed (will retry on Rescore)
    # The next Rescore re-runs ONLY error_zeros + missing questions.
    valid_scored = 0
    legit_zeros  = 0
    error_zeros  = 0
    scoring_errors_list = []
    for srt_id, v in scores.items():
        score = (v or {}).get("score", 0)
        imps  = (v or {}).get("improvements") or []
        first_imp = str(imps[0]) if imps else ""
        if score > 0:
            valid_scored += 1
        elif "Question not answered" in first_imp:
            legit_zeros += 1
        else:
            # score=0 with non-empty failure reason → error_zero
            error_zeros += 1
            if "Scoring error" in first_imp or "BadRequest" in first_imp or "after" in first_imp:
                scoring_errors_list.append({"srt_id": srt_id, "improvements": imps})

    questions_to_rerun = error_zeros + max(0, len(scores) and (30 - len(scores)))
    missing_questions  = max(0, 30 - len(scores))

    return {
        "session_id":          session_id,
        "candidate_name":      (session.get("candidate") or {}).get("candidate_name"),
        "status":              session.get("status"),
        "progress":            session.get("progress"),
        "error":               session.get("error"),
        "pdf_error":           session.get("pdf_error"),
        "collected_count":     len(collected),
        "answered_nonempty":   answered_nonempty,
        "scored_count":        len(scores),

        # ── New v4.15 resume-aware fields ─────────────────────────────────
        "valid_scored":         valid_scored,        # real scores, will be preserved
        "legit_zeros":          legit_zeros,         # empty-transcript zeros, preserved
        "error_zeros":          error_zeros,         # API-failed zeros, will retry
        "missing_questions":    missing_questions,   # never attempted, will score
        "next_rescore_runs":    error_zeros + missing_questions,  # actual API calls on Rescore

        # Legacy alias kept for backward compat with older admin.html
        "scored_zeros":        legit_zeros + error_zeros,
        "scoring_error_count": len(scoring_errors_list),
        "scoring_errors":      scoring_errors_list[:5],

        "has_report":          bool(report),
        "has_pdf":             bool(pdf_bytes),
        "pdf_bytes_len":       len(pdf_bytes) if pdf_bytes else 0,
        "pipeline_concurrency": _PIPELINE_MAX_CONCURRENT,
        "scorer_model":        __import__("scorer").SCORER_MODEL,
        "scorer_max_tokens":   __import__("scorer").SCORER_MAX_TOKENS,
        "report_model":        __import__("report_generator").REPORT_MODEL,
        "report_max_tokens":   __import__("report_generator").REPORT_MAX_TOKENS,
        **(_pqi_diagnosis(session) if session.get("assessment_type") == PQI else {}),
    }


# ─── API: Admin — Force Reset a stuck 'processing' session ───────────────────
@app.post("/api/admin/force-reset-processing/{session_id}")
async def force_reset_processing(session_id: str, x_admin_token: str = Header(None), x_auth_email: str = Header(None)):
    """Clear the 'processing' lock on a stuck session WITHOUT wiping transcripts.
    Use this ONLY if a session is stuck in 'processing' status (container was
    killed, task never finished) and you want to flip it to 'failed' so the
    Rescore button can then re-run the pipeline cleanly. Preserves
    collected_answers so the rescore path still works.

    v4.12: Non-destructive for existing errors. If the session is already
    status='failed' with a real pipeline error message, we preserve that
    error — earlier versions bulldozed real failure reasons on every admin
    click, destroying diagnostic information the next time Diagnose was run.
    """
    if not _admin_identity(x_admin_token, x_auth_email):
        raise HTTPException(status_code=401, detail="Unauthorized")
    session = _get(session_id)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")

    current_status = session.get("status")

    # No-op + reject if the session isn't actually stuck. Prevents admins from
    # accidentally stomping on a real error by clicking this after a failure.
    if current_status != "processing":
        raise HTTPException(
            status_code=400,
            detail=(
                f"Session status is '{current_status}', not 'processing' — "
                f"Force Reset does nothing here. Click Rescore directly instead."
            ),
        )

    stock_msg = "Stuck in processing — manually reset by admin. Click Rescore to retry."
    session["status"] = "failed"
    session["error"]  = stock_msg
    _cache[session_id] = session
    update_session(session_id, status="failed", error=stock_msg, processing_started_at=None)
    logger.info("Admin cleared stuck 'processing' lock on session %s", session_id)
    return {"status": "failed", "session_id": session_id}


# ─── API: Admin — Generate Access Code ───────────────────────────────────────
def _fresh_access_code(max_tries: int = 6) -> str:
    """Produce a 10-digit numeric code that doesn't clash with an existing one."""
    for _ in range(max_tries):
        candidate_code = f"{random.randint(10**9, 10**10 - 1)}"
        if not get_access_code(candidate_code):
            return candidate_code
    # Extremely unlikely fallback — just return a candidate; collision risk ~1 in 9B
    return f"{random.randint(10**9, 10**10 - 1)}"


@app.post("/api/admin/generate-code")
async def admin_generate_code(
    payload: AccessCodeGenerate,
    x_admin_token: str = Header(None), x_auth_email: str = Header(None),
):
    """Generate a fresh 10-digit access code (max 10 uses by default)."""
    if not _admin_identity(x_admin_token, x_auth_email):
        raise HTTPException(status_code=401, detail="Unauthorized")

    max_uses = int(payload.max_uses or 10)
    if max_uses < 1 or max_uses > 100:
        raise HTTPException(status_code=400, detail="max_uses must be between 1 and 100")

    code_type = assessment_types.normalise(payload.assessment_type)
    if code_type is None:
        raise HTTPException(status_code=400, detail="Unknown assessment type.")
    if code_type == PQI:
        try:
            pqi_service.current_master()
        except pqi_service.PqiUnavailable as exc:
            raise HTTPException(
                status_code=503,
                detail=f"PQI codes cannot be generated: the PQI master failed validation ({exc}).",
            )

    code   = _fresh_access_code()
    if payload.camera_checks:
        # The service first: a code HR believes is watched, and is not, is
        # worse than being asked to try again.
        try:
            await asyncio.to_thread(proctoring.mark_code, code, _admin_identity(x_admin_token, x_auth_email))
        except proctoring.ProctorError as exc:
            logger.warning("Access code with camera checks not generated: %s", exc)
            raise HTTPException(
                status_code=503,
                detail="The camera checks could not be switched on for this code, so it was not generated. "
                       "Please try again in a minute.",
            )
        _checked_codes.add(code)
    record = create_access_code(code, label=payload.label or "", max_uses=max_uses,
                                assessment_type=code_type)
    logger.info("Admin generated new access code %s (max_uses=%d, label=%r, type=%s)",
                code, max_uses, payload.label or "", code_type)
    return {**record, "camera_checks": True} if payload.camera_checks else record


@app.get("/api/admin/access-codes")
async def admin_list_codes(x_admin_token: str = Header(None), x_auth_email: str = Header(None)):
    if not _admin_identity(x_admin_token, x_auth_email):
        raise HTTPException(status_code=401, detail="Unauthorized")
    codes = list_access_codes()
    if proctoring.configured():
        checked = await asyncio.to_thread(_all_checked_codes)
        codes = [{**c, "camera_checks": c["code"] in checked} for c in codes]
    return codes


@app.delete("/api/admin/access-code/{code}")
async def admin_delete_code(code: str, x_admin_token: str = Header(None), x_auth_email: str = Header(None)):
    if not _admin_identity(x_admin_token, x_auth_email):
        raise HTTPException(status_code=401, detail="Unauthorized")
    if not delete_access_code(code):
        raise HTTPException(status_code=404, detail="Code not found")
    return {"deleted": True, "code": code}


# ─── API: Candidate — Validate Access Code (read-only check) ─────────────────
@app.post("/api/validate-code")
async def validate_code(payload: AccessCodeValidate):
    """Public endpoint — checks code exists and has uses remaining.
    Does NOT consume the code (that happens at start-session).
    """
    code = (payload.code or "").strip()
    if not code or not code.isdigit() or len(code) != 10:
        raise HTTPException(status_code=400, detail="Access code must be exactly 10 digits.")

    record = get_access_code(code)
    if not record:
        raise HTTPException(status_code=404, detail="Invalid access code. Please check with HR.")
    if record["used_count"] >= record["max_uses"]:
        raise HTTPException(
            status_code=410,
            detail=f"This access code has been fully used ({record['used_count']}/{record['max_uses']}). Please request a new one from HR.",
        )
    # The code alone decides which assessment the candidate takes; there is no
    # choice to make after this point.
    code_type = assessment_types.normalise(record.get("assessment_type")) or PLANT_MANAGER
    if code_type == PQI:
        try:
            pqi_service.current_master()
        except pqi_service.PqiUnavailable:
            raise HTTPException(status_code=503,
                                detail="This assessment is not available right now. Please contact HR.")
    answer = {
        "valid":      True,
        "max_uses":   record["max_uses"],
        "used_count": record["used_count"],
        "remaining":  record["max_uses"] - record["used_count"],
        "assessment_type":  code_type,
        "assessment_label": assessment_types.LABELS[code_type],
    }
    # Said before they register, so nobody finds out on a computer without a camera.
    if proctoring.configured() and code in await asyncio.to_thread(_all_checked_codes):
        answer["camera_checks"] = True
    return answer


# ─── API: Identity lookup ───────────────────────────────────────────────────
# Confirms who the candidate is BEFORE the assessment starts, so their name and
# plant come from the employee master instead of being typed under time
# pressure — two fields to fill instead of three, and correctly spelled.
#
# Deliberately does NOT consume the access code: this is a read, and a
# candidate mistyping their employee code should cost them nothing.
@app.post("/api/identity/lookup")
async def identity_lookup(payload: IdentityLookup):
    if not identity_configured():
        # Railway and local dev have no portal. A test identity from
        # SRT_TEST_IDENTITIES may stand in for it there; otherwise say so rather
        # than failing in a way that looks like the candidate got their own
        # details wrong.
        from identity import test_identity
        stand_in = test_identity(payload.employee_code, payload.email)
        if stand_in:
            return stand_in
        raise HTTPException(
            status_code=503,
            detail="The employee directory is not available in this environment.",
        )

    resolved = resolve_employee(
        employee_code=(payload.employee_code or "").strip(),
        email=(payload.email or "").strip().lower(),
    )
    if not resolved["ok"]:
        if resolved["reason"] == "not_found":
            raise HTTPException(
                status_code=404,
                detail=resolved.get("message")
                       or "No employee found with that code and e-mail address. Please check both with HR.",
            )
        raise HTTPException(
            status_code=503,
            detail="Could not reach the employee directory just now. Please try again in a minute.",
        )

    person = resolved["person"]
    employment = person.get("employment") or {}
    # Only what the form needs to show back. The rest of the person record is
    # none of a candidate-facing page's business.
    return {
        "employee_code": person.get("employee_code"),
        "full_name":     person.get("full_name"),
        "designation":   employment.get("designation"),
        "location":      employment.get("location"),
    }


# ─── Candidate details (shared by both assessments) ─────────────────────────
def _candidate_details(candidate: CandidateInfo, kind: str, email: str, resolved: dict) -> dict:
    """What the session records about who the candidate is, from the resolution result."""
    person = resolved["person"] if resolved["ok"] else None
    details = dict(candidate.model_dump())
    details["captured_email"] = email
    if person:
        details["person_id"]      = person.get("person_id")
        details["employee_code"]  = person.get("employee_code")
        details["captured_email"] = person.get("email") or email
        employment = person.get("employment") or {}

        # An outside applicant who types an address the master already holds
        # IS an employee, whichever tab they clicked, and the record should
        # say so. Their name and plant then come from the master for the same
        # reason they do in the employee flow: it is the spelling HR holds,
        # and a typed one puts a second version of the same person on the
        # report. The master's location is also better spelled than a plant
        # name typed under time pressure.
        if person.get("employee_code"):
            details["candidate_type"] = "employee"
            details["candidate_name"] = person.get("full_name") or details.get("candidate_name") or ""
            details["plant_location"] = employment.get("location") or details.get("plant_location") or ""
        else:
            # A genuine external. The typed name is all there is, and it is
            # what HR will search the dashboard for, so it stands.
            details["candidate_type"] = "external"
            details["candidate_name"] = (details.get("candidate_name") or "").strip() or person.get("full_name") or ""
            details["plant_location"] = (details.get("plant_location") or "").strip()
    elif kind == "external":
        # Portal unreachable or not configured. Admitted anyway, per the open
        # policy above, with nothing invented that we could not confirm.
        details["candidate_type"] = "external"
        details["employee_code"]  = None
        details["candidate_name"] = (details.get("candidate_name") or "").strip()
        details["plant_location"] = (details.get("plant_location") or "").strip()
    details.pop("email", None)          # kept as captured_email; not duplicated
    details.pop("access_code", None)    # never stored with the session
    details.pop("assessment_type", None)
    return details


# ─── PQI helpers ─────────────────────────────────────────────────────────────
def _begin_processing(session_id: str) -> bool:
    """Flip an open attempt to 'processing' ahead of scoring. False if it is not open."""
    session = _get(session_id)
    if not session or session.get("status") != "in_progress":
        return False
    session.update(status="processing", progress=0, error=None)
    update_session(session_id, status="processing", progress=0, error=None, processing_started_at=_now_utc())
    return True


def _start_pqi_session(code: str, candidate: CandidateInfo, kind: str, email: str, resolved: dict,
                       background_tasks: BackgroundTasks):
    """Start — or resume — a PQI attempt.

    Resuming never uses another place on the access code. The master is
    checked before anything is written, so an unavailable PQI costs nothing.
    """
    try:
        pqi_service.current_master()
    except pqi_service.PqiUnavailable:
        raise HTTPException(
            status_code=503,
            detail="This assessment is not available right now. Please contact HR — your access code has not been used.",
        )

    details = _candidate_details(candidate, kind, email, resolved)

    # One open attempt per candidate. Coming back with the same code and
    # details — after a dropped connection, a closed tab, another device —
    # returns the SAME questions and saved answers, and the original deadline
    # keeps running.
    active = find_active_session(PQI, details.get("captured_email"))
    if active:
        sid, existing = active
        existing = _cache.setdefault(sid, existing)
        if pqi_service.remaining_seconds(existing) > 0:
            logger.info("PQI attempt %s resumed (%ds left)", sid, pqi_service.remaining_seconds(existing))
            return pqi_service.candidate_payload(sid, existing, resumed=True)
        if _begin_processing(sid):
            background_tasks.add_task(_pipeline_guarded, sid, "pqi-expired")
        # Returned, not raised: raising would discard the background task and
        # leave the attempt 'processing' with nothing scoring it.
        from fastapi.responses import JSONResponse
        return JSONResponse(
            status_code=409,
            content={"detail": f"Your {ASSESSMENT_MINUTES}-minute assessment time has ended. "
                               "The answers you saved have been submitted to HR."},
            background=background_tasks,
        )

    consumed = consume_access_code(code)
    if not consumed:
        rec = get_access_code(code)
        if not rec:
            raise HTTPException(status_code=404, detail="Invalid access code. Please check with HR.")
        raise HTTPException(
            status_code=410,
            detail=f"This access code has been fully used ({rec['used_count']}/{rec['max_uses']}). Please request a new one from HR.",
        )
    logger.info("Access code %s consumed (%d/%d used) for PQI", code, consumed["used_count"], consumed["max_uses"])

    session_id, session = pqi_service.create_attempt(details, ASSESSMENT_MINUTES)
    _cache[session_id] = session
    return pqi_service.candidate_payload(session_id, session, resumed=False)


def _start_pqi_quick_test(candidate: dict, background_tasks: BackgroundTasks):
    try:
        session_id, session = pqi_service.create_attempt(dict(candidate), ASSESSMENT_MINUTES)
    except pqi_service.PqiUnavailable as exc:
        raise HTTPException(status_code=503, detail=f"PQI is unavailable: {exc}")
    answer = (
        "I would hold the load and check the delivery ticket, slump and temperature against the approved mix, "
        "record the evidence, and inform sales and the customer before placement — no shortcut. Then I would "
        "find why it happened, correct the batching or supplier control, train the batcher and check the next "
        "deliveries so it does not recur."
    )
    answers = {q["srt_id"]: answer for q in session["questions"]}
    meta = {srt_id: {"input": "typed", "language": None} for srt_id in answers}
    session.update(collected_answers=answers, answer_meta=meta, status="processing")
    _cache[session_id] = session
    update_session(session_id, status="processing", collected_answers=answers, answer_meta=meta,
                   processing_started_at=_now_utc())
    background_tasks.add_task(_pipeline_guarded, session_id, "quick-test")
    logger.info("Admin PQI quick-test session %s started", session_id)
    return {"session_id": session_id, "status": "processing", "total": len(session["questions"]),
            "assessment_type": PQI}


def _pqi_diagnosis(session: dict) -> dict:
    from collections import Counter

    scores = session.get("scores") or {}
    statuses = Counter((v or {}).get("status") for v in scores.values())
    return {
        "assessment_type": PQI,
        "pqi": {
            "evaluated":         statuses.get("scored", 0),
            "blank":             statuses.get("blank", 0),
            "not_yet_evaluated": len(session.get("questions") or []) - len(scores),
            "second_reviewed":   sum(1 for v in scores.values() if (v or {}).get("reviewed")),
            "master_version":    session.get("master_version"),
            "master_sha256":     session.get("master_sha256"),
            "rubric_version":    session.get("rubric_version"),
            "prompt_version":    session.get("prompt_version"),
            "evaluator_model":   session.get("evaluator_model"),
            "generation_seed":   session.get("generation_seed"),
            "generation_info":   session.get("generation_info"),
            "deadline_at":       session.get("deadline_at"),
            "remaining_seconds": pqi_service.remaining_seconds(session) if session.get("status") == "in_progress" else 0,
        },
    }


# ─── Camera checks (proctoring.py) ──────────────────────────────────────────
# The rules and the photos are the proctoring service's. What is SRT's own is
# what a stop MEANS for an attempt:
#
#   "suspended"  stopped. The answers so far are kept and nothing is scored
#                until HR decides. The person cannot start again by themselves.
#   "set_aside"  HR allowed a retake: the answers stay on record, unscored, and
#                the person may start again with an access code.
#
# HR may also let them continue (back to "in_progress", their own clock having
# run on) or accept the answers (scored like any other submission).
HELD = ("suspended", "set_aside")

_checked_codes: set = set()        # last known; used when the service does not answer
_watched: set = set()              # attempts opened with the service since this process started
_unopened: Dict[str, tuple] = {}   # session_id -> (code, started at): started while the service did not answer
_just_stopped: Dict[str, float] = {}   # session_id -> when; its page may still send its last answers


def _all_checked_codes() -> set:
    try:
        fresh = proctoring.checked_codes()
        _checked_codes.clear()
        _checked_codes.update(fresh)
    except proctoring.ProctorError as exc:
        logger.warning("Could not ask which access codes have camera checks: %s", exc)
    return set(_checked_codes)


def _who(session_id: str, session: dict) -> dict:
    """The attempt's person. get_session leaves out the employee code and the e-mail address."""
    details = session.get("candidate") or {}
    if "captured_email" in details:
        return details
    return {**details, **(session_identities([session_id]).get(session_id) or {})}


def _test_name(session: dict) -> str:
    return assessment_types.LABELS[session.get("assessment_type") or PLANT_MANAGER]


def _open_sitting(session_id: str) -> dict:
    session = _get(session_id)
    given = proctoring.open_sitting(session_id, _who(session_id, session), _test_name(session))
    _watched.add(session_id)
    _unopened.pop(session_id, None)
    return given


def _watch(session_id: str, code: str) -> None:
    """Open the attempt with the service if its access code has camera checks. Never stands in anybody's way."""
    if not proctoring.configured():
        return
    try:
        if code in proctoring.checked_codes():
            _open_sitting(session_id)
    except proctoring.ProctorError as exc:
        # Tried again when the page opens; if that fails too, the service is
        # told of the code at the end and lists the attempt as not watched.
        _unopened[session_id] = (code, _now_utc().isoformat())
        logger.warning("Camera checks of %s could not be opened: %s", session_id, exc)


def _camera_finished(session_id: str, session: dict) -> None:
    code, started_at = _unopened.pop(session_id, (None, None))
    _watched.discard(session_id)
    proctoring.finish(session_id, _who(session_id, session), _test_name(session), code, started_at)


def _suspend(session_id: str, reason: str, answers: dict | None = None, answer_meta: dict | None = None) -> bool:
    """Record a stop: keep the answers, score nothing. False if the attempt is past that."""
    session = _get(session_id)
    if not session:
        return False
    if session.get("status") == "suspended":
        # Already recorded, perhaps by HR's list refreshing a moment before the
        # page sent its answers. Those are taken once, and only just after.
        late = _just_stopped.pop(session_id, None)
        if not answers or (session.get("collected_answers") and (late is None or time.monotonic() - late > 120)):
            return True
    elif session.get("status") != "in_progress":
        return False
    fields: Dict[str, Any] = {"status": "suspended", "error": f"Suspended: {proctoring.reason_words(reason)}"}
    if answers:
        if session.get("assessment_type") == PQI:
            fields["collected_answers"], fields["answer_meta"] = pqi_service.merge_submission(session, answers, answer_meta)
        else:
            known = {q["srt_id"] for q in session["questions"]}
            fields["collected_answers"] = {k: v for k, v in answers.items() if k in known and str(v or "").strip()}
    elif session.get("status") == "in_progress":
        _just_stopped[session_id] = time.monotonic()
    session.update(fields)
    update_session(session_id, **fields)
    logger.info("Attempt %s suspended by the camera checks (%s)", session_id, reason)
    return True


async def _refuse_if_stopped(session_id: str, session: dict, answers: dict | None = None,
                             answer_meta: dict | None = None) -> None:
    """Take nothing in for scoring once the test was stopped, whatever the page says."""
    if session.get("status") == "in_progress":
        reason = (await asyncio.to_thread(proctoring.stopped, [session_id])).get(session_id)
        if reason:
            _suspend(session_id, reason, answers, answer_meta)
    if session.get("status") in HELD:
        raise HTTPException(status_code=423, detail=proctoring.STOPPED_MESSAGE)


async def _refuse_if_suspended(assessment_type: str, details: dict) -> None:
    """Somebody who was stopped does not start again until HR has decided."""
    if not proctoring.configured():
        return
    mine = attempts_of(assessment_type, details.get("captured_email"))
    held = await asyncio.to_thread(proctoring.stopped, [sid for sid, status in mine.items() if status == "in_progress"])
    for sid, reason in held.items():
        _suspend(sid, reason)
    if held or "suspended" in mine.values():
        raise HTTPException(status_code=423, detail=proctoring.STOPPED_MESSAGE)


def _refuse_held(session: dict) -> None:
    if session.get("status") in HELD:
        raise HTTPException(status_code=409, detail="The camera checks suspended this attempt. "
                                                    "Decide about it on the Camera checks page.")


def _sync_camera() -> Dict[str, dict]:
    """Every sitting the service has, by session_id. Records the stops SRT has not heard of yet."""
    if not proctoring.configured():
        return {}
    try:
        rows = {r["test_id"]: r for r in proctoring.sittings()}
    except proctoring.ProctorError as exc:
        logger.warning("Could not read the camera checks: %s", exc)
        return {}
    for sid, row in rows.items():
        if row["status"] == "ended" and (_get(sid) or {}).get("status") == "in_progress":
            _suspend(sid, row["end_reason"])
    return rows


def _seconds_left(session: dict, sitting: dict) -> int:
    """What is left of a suspended person's own time. The Plant Manager clock runs in the browser from the
    moment the test is shown, which is when the service started watching."""
    if session.get("assessment_type") == PQI:
        return pqi_service.remaining_seconds(session)
    if not sitting.get("started_at"):
        return 0
    began = datetime.fromisoformat(str(sitting["started_at"]).replace("Z", "+00:00"))
    return max(0, int(ASSESSMENT_MINUTES * 60 - (_now_utc() - began).total_seconds()))


# ─── API: Candidate — the camera around the test ─────────────────────────────
@app.post("/api/camera/open")
def camera_open(req: CameraSession):
    """The test page asks this before it shows a question: is this attempt watched, and with what?"""
    session = _get(req.session_id)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")
    if session.get("status") in HELD:
        return {"watched": True, "stopped": session["status"], "message": proctoring.STOPPED_MESSAGE}
    if session.get("status") != "in_progress" or not proctoring.configured():
        return {"watched": False, "status": session.get("status")}
    try:
        sitting = proctoring.find_sitting(req.session_id)
        if not sitting:
            code = (_unopened.get(req.session_id) or (None,))[0]
            if not code or code not in proctoring.checked_codes():
                return {"watched": False}
        elif sitting["status"] == "ended":
            _suspend(req.session_id, sitting["end_reason"])
            return {"watched": True, "stopped": "suspended", "message": proctoring.STOPPED_MESSAGE}
        return {"watched": True, **{f"proctor_{k}": v for k, v in _open_sitting(req.session_id).items()}}
    except proctoring.ProctorError as exc:
        logger.warning("Camera checks of %s are not available, the test goes on: %s", req.session_id, exc)
        return {"watched": False}


@app.post("/api/camera/started")
def camera_started(req: CameraSession):
    """The camera is on and the test is shown. PQI: its server-held time starts now, not during the setup."""
    session = _get(req.session_id)
    if not session or session.get("assessment_type") != PQI:
        return {}
    if req.session_id in _watched:
        deadline = start_clock(req.session_id, ASSESSMENT_MINUTES)
        if deadline:
            session["deadline_at"] = deadline
    return {"remaining_seconds": pqi_service.remaining_seconds(session)}


@app.post("/api/camera/stopped")
def camera_stopped(req: CameraStopped):
    """The page was told that the test is stopped, and hands over the answers so far. The service is asked, not
    the page believed."""
    session = _get(req.session_id)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")
    reason = proctoring.stopped([req.session_id]).get(req.session_id)
    if reason:
        _suspend(req.session_id, reason, req.answers, req.answer_meta)
    return {"status": session.get("status")}


# ─── API: Admin — camera checks ──────────────────────────────────────────────
def _camera_admin(x_admin_token: str | None, x_auth_email: str | None) -> str:
    who = _admin_identity(x_admin_token, x_auth_email)
    if not who:
        raise HTTPException(status_code=401, detail="Unauthorized")
    return who


def _camera_failed(exc: Exception) -> HTTPException:
    status = getattr(exc, "status", 503)
    return HTTPException(status_code=404 if status == 404 else 503,
                         detail="Not found" if status == 404 else f"{exc} Please try again in a minute.")


def _camera_row(sitting: dict, attempts: Dict[str, dict]) -> dict:
    """One line of HR's list. `attempts`: SRT's own rows by session_id."""
    sid = sitting["test_id"]
    attempt = attempts.get(sid) or {}
    status = attempt.get("status")
    left = _seconds_left(_get(sid), sitting) if status == "suspended" else 0
    return {
        "id": sitting["id"], "session_id": sid, "name": attempt.get("candidate_name") or sitting.get("name") or "",
        "email": sitting.get("email") or "", "location": attempt.get("plant_location") or "",
        "candidate_type": attempt.get("candidate_type") or "", "test_name": sitting.get("test_name") or "",
        "created_at": sitting["created_at"], "colour": proctoring.colour(sitting),
        "state": proctoring.state_words(sitting), "reasons": proctoring.reasons(sitting),
        "attempt": status or "deleted", "answers": attempt.get("collected_count") or 0,
        "minutes_left": -(-left // 60),
        "can_continue": status == "suspended" and sitting["status"] == "ended" and bool(sitting.get("started_at")) and left > 0,
    }


@app.get("/api/admin/camera/available")
def camera_available(x_admin_token: str = Header(None), x_auth_email: str = Header(None)):
    _camera_admin(x_admin_token, x_auth_email)
    return {"available": proctoring.configured()}


@app.get("/api/admin/camera/sittings")
def camera_sittings(x_admin_token: str = Header(None), x_auth_email: str = Header(None)):
    _camera_admin(x_admin_token, x_auth_email)
    if not proctoring.configured():
        raise HTTPException(status_code=503, detail="Camera checks are not set up on this server.")
    rows = _sync_camera()
    attempts = {s["session_id"]: s for s in list_sessions() if s["session_id"] in rows}
    if not rows:
        try:                       # an empty list and a service that is down must not look the same
            proctoring.checked_codes()
        except proctoring.ProctorError as exc:
            raise _camera_failed(exc)
    return [_camera_row(r, attempts) for r in rows.values()]


@app.get("/api/admin/camera/sitting/{sitting_id}")
def camera_sitting(sitting_id: str, x_admin_token: str = Header(None), x_auth_email: str = Header(None)):
    _camera_admin(x_admin_token, x_auth_email)
    try:
        return proctoring.detail(proctoring.sitting(sitting_id))
    except proctoring.ProctorError as exc:
        raise _camera_failed(exc)


@app.get("/api/admin/camera/photo/{frame_id}")
def camera_photo(frame_id: int, x_admin_token: str = Header(None), x_auth_email: str = Header(None)):
    who = _camera_admin(x_admin_token, x_auth_email)
    try:
        return Response(proctoring.photo(frame_id, who), media_type="image/jpeg", headers={"Cache-Control": "private, no-store"})
    except proctoring.ProctorError as exc:
        raise _camera_failed(exc)


@app.post("/api/admin/camera/{session_id}/{decision}")
async def camera_decide(session_id: str, decision: str, background_tasks: BackgroundTasks,
                        x_admin_token: str = Header(None), x_auth_email: str = Header(None)):
    """HR has looked at a suspended attempt: 'continue', 'accept' its answers, or allow a 'retake'."""
    who = _camera_admin(x_admin_token, x_auth_email)
    session = _get(session_id)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")
    if session.get("status") != "suspended":
        raise HTTPException(status_code=409, detail="This attempt is not suspended any more. Reload the page.")

    if decision == "continue":
        try:
            sitting = await asyncio.to_thread(proctoring.find_sitting, session_id)
            if not sitting or _seconds_left(session, sitting) <= 0:
                raise HTTPException(status_code=409, detail="Their time is over. Accept the answers or allow a retake.")
            await asyncio.to_thread(proctoring.release, sitting["id"], who)
        except proctoring.ProctorError as exc:
            if exc.status == 409:
                raise HTTPException(status_code=409, detail="This test cannot go on. Accept the answers or allow a retake.")
            raise _camera_failed(exc)
        fields: Dict[str, Any] = {"status": "in_progress", "error": None}
    elif decision == "accept":
        if not any(str(v or "").strip() for v in (session.get("collected_answers") or {}).values()):
            raise HTTPException(status_code=409, detail="No answers were given before the test was stopped. Allow a retake instead.")
        fields = {"status": "processing", "progress": 0, "error": None, "processing_started_at": _now_utc()}
        background_tasks.add_task(_pipeline_guarded, session_id, "camera-accepted")
    elif decision == "retake":
        fields = {"status": "set_aside", "error": f"{session.get('error') or 'Suspended'}. Retake allowed by {who}"}
    else:
        raise HTTPException(status_code=404, detail="Unknown decision")

    _just_stopped.pop(session_id, None)
    session.update({k: v for k, v in fields.items() if k != "processing_started_at"})
    update_session(session_id, **fields)
    logger.info("Camera checks: %s decided '%s' for attempt %s", who, decision, session_id)
    return {"status": fields["status"]}


# ─── API: Start Session ─────────────────────────────────────────────────────
@app.post("/api/start-session")
async def start_session(candidate: CandidateInfo, background_tasks: BackgroundTasks):
    code = (candidate.access_code or "").strip()
    if not code or not code.isdigit() or len(code) != 10:
        raise HTTPException(status_code=400, detail="A valid 10-digit access code is required.")

    kind = (candidate.candidate_type or "employee").strip().lower()
    if kind not in ("employee", "external"):
        raise HTTPException(status_code=400, detail="Unknown candidate type.")
    email = (candidate.email or "").strip().lower()
    if not email:
        raise HTTPException(status_code=400, detail="An e-mail address is required.")

    # Identity is resolved BEFORE the access code is consumed. Consuming is a
    # write and resolving is a read, so the read goes first: a candidate whose
    # code is fine but whose directory lookup fails must not lose a use of a
    # shared 10-use code to an outage they did not cause.
    #
    # This is also the real check. The lookup the browser did is a convenience
    # for the candidate; a form field is not evidence of who somebody is, so
    # for an employee the name and plant are taken from the master, not from
    # the request.
    if kind == "employee":
        if not (candidate.employee_code or "").strip():
            raise HTTPException(status_code=400, detail="Employee code is required.")
        resolved = resolve_employee(
            employee_code=(candidate.employee_code or "").strip(),
            email=email,
        )
        if not resolved["ok"] and resolved["reason"] == "not_found":
            raise HTTPException(
                status_code=403,
                detail=resolved.get("message")
                       or "That employee code and e-mail address are not on the employee master. "
                          "Please check both with HR.",
            )
        if not resolved["ok"] and resolved["reason"] == "unavailable":
            raise HTTPException(
                status_code=503,
                detail="Could not reach the employee directory just now. Please try again in a minute — "
                       "your access code has not been used.",
            )
    else:
        # Recruitment. Nobody outside is on the master yet, so the address is
        # REGISTERED as an external person rather than checked against one.
        #
        # This flow is OPEN, and that decides how failure is handled: an
        # unreachable portal must not turn away an interviewee who is sitting
        # in front of HR with a valid access code. The session is written
        # without a person_id, and the address is stored either way, so the
        # link can be made afterwards.
        typed_name = (candidate.candidate_name or "").strip()
        if len(typed_name) < 2:
            raise HTTPException(status_code=400, detail="Please enter your full name.")
        resolved = resolve_person(
            email=email,
            name=typed_name,
            require_internal=False,
            create=True,
        )
        if not resolved["ok"] and resolved["reason"] not in ("unconfigured", "unavailable"):
            raise HTTPException(
                status_code=400,
                detail=resolved.get("message")
                       or "That e-mail address could not be used. Please check it and try again.",
            )
        if not resolved["ok"]:
            logger.warning(
                "[start-session] external candidate admitted without a person_id (%s)",
                resolved["reason"],
            )

    # Which assessment this code starts. Only a PQI code takes another path;
    # a Plant Manager code — every code that existed before PQI — carries on
    # below exactly as before.
    code_record = get_access_code(code)
    if code_record and assessment_types.normalise(code_record.get("assessment_type")) == PQI:
        await _refuse_if_suspended(PQI, _candidate_details(candidate, kind, email, resolved))
        started = _start_pqi_session(code, candidate, kind, email, resolved, background_tasks)
        if isinstance(started, dict):
            await asyncio.to_thread(_watch, started["session_id"], code)
        return started
    if code_record:
        await _refuse_if_suspended(PLANT_MANAGER, _candidate_details(candidate, kind, email, resolved))

    # Validate + atomically consume the access code
    consumed = consume_access_code(code)
    if not consumed:
        # Either code doesn't exist or it's exhausted — distinguish for UX
        rec = get_access_code(code)
        if not rec:
            raise HTTPException(status_code=404, detail="Invalid access code. Please check with HR.")
        raise HTTPException(
            status_code=410,
            detail=f"This access code has been fully used ({rec['used_count']}/{rec['max_uses']}). Please request a new one from HR.",
        )
    logger.info(
        "Access code %s consumed (%d/%d used)",
        code, consumed["used_count"], consumed["max_uses"],
    )

    details = _candidate_details(candidate, kind, email, resolved)

    session_id = str(uuid.uuid4())
    questions  = get_session_questions(questions_db, per_competency=3)
    session    = create_session(session_id, details, questions)
    _cache[session_id] = session
    await asyncio.to_thread(_watch, session_id, code)

    safe_questions = [
        {
            "question_number":      q["question_number"],
            "srt_id":               q["srt_id"],
            "primary_competency":   q["primary_competency"],
            "secondary_competency": q["secondary_competency"],
            "situation":            q["situation"],
        }
        for q in questions
    ]
    return {"session_id": session_id, "questions": safe_questions, "total_questions": len(questions)}

# ─── v2.4 SCORING / READINESS HELPERS ────────────────────────────────────────
ENGLISH_WEIGHT = 0.15  # 15% of every question is allocated to English proficiency

# v2.5: a 10 implies unattainable perfection; the engine never awards it.
# Per-question scores are clamped to this ceiling everywhere.
SCORE_CEILING = int(os.environ.get("SCORE_CEILING", "9"))

def _adjust_for_english(base_total: int | float, english_factor: float | None) -> float:
    """Apply the 15% English-proficiency multiplier to a base content score.

    final = base × (0.85 + 0.15 × english_factor)
    where english_factor is 0.0 (full Hindi) to 1.0 (clean English).

    If english_factor is None (legacy data, scoring error), default to 1.0 —
    no adjustment, i.e. the base score is used unchanged. This keeps old
    reports backward-compatible.

    v2.5: base is first clamped to the 9 ceiling, and the result is capped at
    SCORE_CEILING (9). Returns a float rounded to 1 decimal.
    """
    try:
        ef = float(english_factor) if english_factor is not None else 1.0
    except (TypeError, ValueError):
        ef = 1.0
    ef = max(0.0, min(1.0, ef))  # clamp
    base = max(0.0, min(float(SCORE_CEILING), float(base_total)))  # clamp base to 9 ceiling
    multiplier = (1.0 - ENGLISH_WEIGHT) + ENGLISH_WEIGHT * ef
    adjusted = round(base * multiplier, 1)
    return min(float(SCORE_CEILING), max(0.0, adjusted))


# v2.5 readiness tiers expressed on the 0-300 total. (name, min_total, comp_floor)
# Top gate is >250 per user requirement — with the 9-ceiling (max 270) this is
# genuinely exceptional and rare. Walk top-down; first tier whose BOTH total-band
# and per-competency floor are satisfied is the candidate's tier.
READINESS_TIERS = [
    ("Ready for Higher Responsibility", 251, 6.5),   # > 250
    ("Ready to be Plant Manager",       210, 6.0),   # 210 - 250
    ("Ready with Structured Support",   150, 5.0),   # 150 - <210
    ("Not Yet Ready",                    90, 0.0),   # 90 - <150 (no floor)
    ("Low Potential",                     0, 0.0),   # < 90 (catch-all)
]

def _compute_readiness_tier(total_300: float, competency_summary: dict,
                             integrity_override: bool = False,
                             integrity_reason: str = "") -> dict:
    """5-tier readiness on the 0-300 total with per-competency floor demotion.

    Returns {tier, reason, weakest_competency, weakest_score, demoted_from}
    so the report can explain WHY a high-total candidate landed lower.

    integrity_override: when True (a SEVERE integrity red flag was raised in
    MODE 2), readiness is capped at "Ready with Structured Support" regardless
    of total. High bar — driven by explicit red-flag evidence, not a low number.
    """
    if not competency_summary:
        return {"tier": "Low Potential", "reason": "no competency data",
                "weakest_competency": None, "weakest_score": None, "demoted_from": None}

    weakest_comp = min(competency_summary, key=lambda k: competency_summary[k])
    weakest_score = competency_summary[weakest_comp]

    chosen = None
    for tier_name, total_min, comp_floor in READINESS_TIERS:
        if total_300 >= total_min and weakest_score >= comp_floor:
            demoted_from = None
            for higher_tier, h_min, h_floor in READINESS_TIERS:
                if higher_tier == tier_name:
                    break
                if total_300 >= h_min and weakest_score < h_floor:
                    demoted_from = higher_tier
                    demoted_floor = h_floor
                    break
            reason = (
                f"total {total_300:.0f}/300 qualifies for '{demoted_from}', but "
                f"{weakest_comp} ({weakest_score:.1f}) is below that tier's "
                f"{demoted_floor} competency floor"
            ) if demoted_from else (
                f"total {total_300:.0f}/300 and weakest competency "
                f"{weakest_comp} ({weakest_score:.1f}) qualify for this tier"
            )
            chosen = {
                "tier": tier_name,
                "reason": reason,
                "weakest_competency": weakest_comp,
                "weakest_score": weakest_score,
                "demoted_from": demoted_from,
            }
            break

    if chosen is None:  # safety
        chosen = {"tier": "Low Potential", "reason": "fell through tier checks",
                  "weakest_competency": weakest_comp, "weakest_score": weakest_score,
                  "demoted_from": None}

    # ── Integrity override: cap at "Ready with Structured Support" or below ──
    if integrity_override:
        cap_rank = {"Low Potential": 0, "Not Yet Ready": 1,
                    "Ready with Structured Support": 2,
                    "Ready to be Plant Manager": 3,
                    "Ready for Higher Responsibility": 4}
        if cap_rank.get(chosen["tier"], 4) > cap_rank["Ready with Structured Support"]:
            original = chosen["tier"]
            chosen["tier"] = "Ready with Structured Support"
            chosen["demoted_from"] = original
            chosen["reason"] = (
                f"INTEGRITY OVERRIDE — would have been '{original}' on score, but a "
                f"severe integrity concern caps readiness here pending manager review"
                + (f": {integrity_reason}" if integrity_reason else "")
            )
    return chosen


# ─── BACKGROUND TASK: Process entire assessment asynchronously ───────────────
async def process_assessment_async(session_id: str) -> None:
    """Score all questions + generate report in a background thread pool.
    Uses asyncio.to_thread so the synchronous Anthropic SDK never blocks the event loop.
    """
    session = _get(session_id)
    if not session:
        return

    # PQI has its own pipeline. Plant Manager carries on below, unchanged.
    if session.get("assessment_type") == PQI:
        await pqi_service.run_pipeline(session_id, session, client)
        return

    try:
        questions         = session["questions"]
        collected_answers = session.get("collected_answers", {})
        total             = len(questions)

        logger.info("Starting background processing for session %s (%d questions)", session_id, total)

        # ── Step 1: Score every question (RESUME-AWARE) ─────────────────────
        # v4.15: Preserve valid prior scores across rescore attempts. The
        # decision tree per question:
        #   • Has prior score > 0          → keep, skip API call (RESUMED)
        #   • Has prior "Question not answered" zero → keep, skip (LEGIT EMPTY)
        #   • Has prior "Scoring error..." zero      → re-score (RETRY)
        #   • No prior entry at all                  → score fresh (NEW)
        # This makes Rescore safe to retry: a pipeline killed at q20
        # only re-runs q21-30 instead of starting over. 3× less rate
        # limit pressure, 3× less wall time, 3× less chance to die again.
        scores = session.get("scores", {})
        resumed_count = 0
        retry_count   = 0
        new_count     = 0
        for i, q in enumerate(questions):
            srt_id     = q["srt_id"]
            transcript = collected_answers.get(srt_id, "").strip()

            # ── Resume guard: skip questions that already have valid results
            prior = scores.get(srt_id) or {}
            prior_score = int(prior.get("score", 0)) if prior else 0
            prior_imp   = (prior.get("improvements") or [""])[0] if prior else ""
            is_valid_score = (prior_score > 0) or (
                prior_score == 0 and "Question not answered" in str(prior_imp)
            )
            if is_valid_score:
                resumed_count += 1
                session["progress"] = i + 1
                logger.info(
                    "Resume: skipping %s (prior score=%d) for session %s",
                    srt_id, prior_score, session_id,
                )
                continue

            # ── Need to (re-)score this question
            if prior:  # had a prior entry but it was an error → retry
                retry_count += 1
            else:
                new_count += 1

            try:
                result = await asyncio.to_thread(
                    score_question,
                    client=client,
                    srt_id=srt_id,
                    situation=q["situation"],
                    primary_competency=q["primary_competency"],
                    secondary_competency=q["secondary_competency"],
                    candidate_transcript=transcript,
                )
            except Exception as exc:
                logger.error("Scoring failed for %s: %s", srt_id, exc, exc_info=True)
                result = {
                    "srt_id": srt_id,
                    "total": 0,
                    "strengths": [],
                    "improvements": [f"Scoring error: {str(exc)[:80]}"],
                }

            # v2.4: apply 15% English-proficiency adjustment per question.
            # `score` (authoritative — used everywhere else) is the adjusted
            # value; `base_score` is preserved for transparency / debugging.
            base_total     = int(result.get("total", 0))
            english_factor = result.get("english_proficiency")
            adjusted_score = _adjust_for_english(base_total, english_factor)

            scores[srt_id] = {
                "competency":           q["primary_competency"],
                "score":                adjusted_score,           # authoritative (English-adjusted)
                "base_score":           base_total,               # pre-adjustment content score
                "english_proficiency":  english_factor if english_factor is not None else 1.0,
                "english_note":         result.get("english_note", ""),
                "strengths":            result.get("strengths", []),
                "improvements":         result.get("improvements", []),
                "details":              result,
            }
            session["scores"]   = scores
            session["progress"] = i + 1
            # Persist progress every 5 questions
            if (i + 1) % 5 == 0 or (i + 1) == total:
                update_session(session_id, scores=scores, progress=i + 1)
            logger.info("Scored %d/%d for session %s", i + 1, total, session_id)

        logger.info(
            "Scoring loop done for %s: %d resumed, %d retried (was error), %d new",
            session_id, resumed_count, retry_count, new_count,
        )

        # ── Step 2: Build results array with transcripts for deep analysis ───
        results = []
        for q in questions:
            srt_id = q["srt_id"]
            if srt_id in scores:
                sc = scores[srt_id]
                results.append({
                    "competency":           sc["competency"],
                    "secondary_competency": q.get("secondary_competency", ""),
                    "situation":            q["situation"],
                    "transcript":           collected_answers.get(srt_id, ""),
                    "score":                sc["score"],                                      # English-adjusted
                    "base_score":           sc.get("base_score", sc["score"]),                # pre-adjustment
                    "english_proficiency":  sc.get("english_proficiency", 1.0),
                    "english_note":         sc.get("english_note", ""),
                    "strengths":            sc["strengths"],
                    "improvements":         sc["improvements"],
                })
            else:
                results.append({
                    "competency":           q["primary_competency"],
                    "secondary_competency": q.get("secondary_competency", ""),
                    "situation":            q["situation"],
                    "transcript":           "",
                    "score":                0,
                    "base_score":           0,
                    "english_proficiency":  1.0,
                    "english_note":         "",
                    "strengths":            [],
                    "improvements":         ["Not answered — counted as zero."],
                })

        # ── Step 2b: Compute all numeric fields in Python (authoritative) ────
        # Sum English-adjusted question scores (floats). Total still capped at 300.
        overall_score = round(sum(float(r["score"]) for r in results), 1)
        base_overall  = round(sum(float(r.get("base_score", r["score"])) for r in results), 1)
        normalized_score = round((overall_score / 300) * 100, 1)
        base_normalized  = round((base_overall  / 300) * 100, 1)

        comp_buckets: dict = defaultdict(list)
        for r in results:
            comp_buckets[r["competency"]].append(float(r["score"]))
        python_competency_summary = {
            comp: round(sum(sc) / len(sc), 1)
            for comp, sc in comp_buckets.items()
        }
        logger.info(
            "Python-computed scores — adjusted: %.1f/300 (%.1f%%) | "
            "base: %.1f/300 (%.1f%%)  [English weighting %.0f%%]",
            overall_score, normalized_score, base_overall, base_normalized,
            ENGLISH_WEIGHT * 100,
        )

        # ── Step 2c: DOUBLE-PASS REVIEW for extreme totals (v2.5) ────────────
        # Extreme totals are statistically suspect. Re-examine and gently
        # correct toward defensible scores to reduce AI-vs-human variation.
        #   < REVIEW_LOW_THRESHOLD  → lenient (raise under-credited lows)
        #   > REVIEW_HIGH_THRESHOLD → strict  (trim evidence-thin highs)
        # The review operates on BASE content scores; the app re-applies the
        # English factor afterward. Failures are swallowed (review returns {}),
        # so the pipeline always proceeds with at least the first-pass scores.
        review_direction = None
        if overall_score < REVIEW_LOW_THRESHOLD:
            review_direction = "lenient"
        elif overall_score > REVIEW_HIGH_THRESHOLD:
            review_direction = "strict"

        if review_direction:
            # Only send ANSWERED items (skip genuinely empty transcripts)
            review_items = [
                {
                    "srt_id":        q["srt_id"],
                    "competency":    r["competency"],
                    "situation":     r["situation"],
                    "transcript":    r["transcript"],
                    "current_score": r.get("base_score", r["score"]),
                }
                for q, r in zip(questions, results)
                if (r.get("transcript") or "").strip()
            ]
            logger.info(
                "Double-pass review TRIGGERED for %s: total=%.1f/300 direction=%s items=%d",
                session_id, overall_score, review_direction, len(review_items),
            )
            try:
                revisions = await asyncio.to_thread(
                    review_pass,
                    client=client,
                    items=review_items,
                    preliminary_total=overall_score,
                    direction=review_direction,
                )
            except Exception as exc:
                logger.error("Double-pass review errored (%s) — keeping first-pass scores", exc)
                revisions = {}

            if revisions:
                # Apply revised BASE scores → re-adjust for English → update
                # both `results` and the persisted `scores` dict. results has
                # no srt_id field, so we walk questions and results in lockstep.
                for q, r in zip(questions, results):
                    sid = q["srt_id"]
                    if sid in revisions:
                        new_base = int(revisions[sid])
                        ef = r.get("english_proficiency", 1.0)
                        new_adj = _adjust_for_english(new_base, ef)
                        r["base_score"] = new_base
                        r["score"]      = new_adj
                        if sid in scores:
                            scores[sid]["base_score"] = new_base
                            scores[sid]["score"]      = new_adj
                # Persist revised scores and recompute totals
                session["scores"] = scores
                update_session(session_id, scores=scores)
                overall_score = round(sum(float(r["score"]) for r in results), 1)
                base_overall  = round(sum(float(r.get("base_score", r["score"])) for r in results), 1)
                normalized_score = round((overall_score / 300) * 100, 1)
                base_normalized  = round((base_overall  / 300) * 100, 1)
                comp_buckets = defaultdict(list)
                for r in results:
                    comp_buckets[r["competency"]].append(float(r["score"]))
                python_competency_summary = {
                    comp: round(sum(sc) / len(sc), 1) for comp, sc in comp_buckets.items()
                }
                logger.info(
                    "Double-pass review applied %d revision(s) for %s → new total %.1f/300 (%.1f%%)",
                    len(revisions), session_id, overall_score, normalized_score,
                )
            else:
                logger.info("Double-pass review made no changes for %s", session_id)

        # ── Step 3: Generate final report ────────────────────────────────────
        # (Readiness tier is computed AFTER the report so the integrity
        #  red-flag signal from MODE 2 can feed the integrity override.)
        candidate = session["candidate"]
        try:
            report_data = await asyncio.to_thread(
                generate_final_report,
                client=client,
                candidate_name=candidate["candidate_name"],
                plant_location=candidate["plant_location"],
                assessment_date=candidate["assessment_date"],
                results=results,
            )
            # Override numeric fields with Python ground truth
            report_data["overall_score_out_of_300"]   = overall_score
            report_data["normalized_score_out_of_100"] = normalized_score
            report_data["competency_summary"]          = python_competency_summary

            # v2.4: expose base (pre-English-adjustment) numbers too so the
            # PDF can show the breakdown ("Base 200 → English-adjusted 188")
            report_data["base_score_out_of_300"]       = base_overall
            report_data["base_normalized_out_of_100"]  = base_normalized
            report_data["english_weight_pct"]          = ENGLISH_WEIGHT * 100

            # ── 5-tier deterministic readiness (computed in app) ─────────────
            # The skill prompt asks Claude to use these tier names too, but the
            # app is the single source of truth. Tier is computed from the
            # 0-300 total + weakest competency floor (v2.5), with an integrity
            # override driven by an EXPLICIT severe red flag in MODE 2 output.
            irf = report_data.get("integrity_red_flag") or {}
            integrity_override = bool(irf.get("present"))
            integrity_reason   = str(irf.get("evidence", ""))[:200] if integrity_override else ""

            readiness_info = _compute_readiness_tier(
                overall_score, python_competency_summary,
                integrity_override=integrity_override,
                integrity_reason=integrity_reason,
            )
            logger.info(
                "Readiness tier for %s: '%s' — %s%s",
                session_id, readiness_info["tier"], readiness_info["reason"],
                " [INTEGRITY OVERRIDE]" if integrity_override else "",
            )

            claude_readiness = (report_data.get("overall_readiness") or "").strip()
            report_data["overall_readiness"]      = readiness_info["tier"]
            report_data["readiness_explanation"]  = readiness_info["reason"]
            report_data["readiness_demoted_from"] = readiness_info.get("demoted_from")
            report_data["weakest_competency"]     = readiness_info.get("weakest_competency")
            report_data["weakest_competency_score"] = readiness_info.get("weakest_score")
            if claude_readiness and claude_readiness != readiness_info["tier"]:
                logger.info(
                    "Tier override for %s: Claude said '%s' → app computed '%s' (%s)",
                    session_id, claude_readiness, readiness_info["tier"],
                    readiness_info["reason"],
                )

            # Attach verbatim transcript appendix for PDF Section 12
            # Includes English proficiency per question for transparency
            report_data["transcript_appendix"] = [
                {
                    "question_number":      i + 1,
                    "competency":           r["competency"],
                    "situation":            r["situation"],
                    "transcript":           r["transcript"],
                    "score":                r["score"],          # English-adjusted
                    "base_score":           r.get("base_score", r["score"]),
                    "english_proficiency":  r.get("english_proficiency", 1.0),
                    "english_note":         r.get("english_note", ""),
                }
                for i, r in enumerate(results)
            ]

            session["report"] = report_data
            update_session(session_id, report=report_data)
            logger.info("Report generated for session %s", session_id)
        except Exception as exc:
            logger.error("Report generation failed for %s: %s", session_id, exc, exc_info=True)
            # An exhausted or rejected AI account is said in plain words: it is
            # fixed in the Anthropic console, not by rescoring again and again.
            message = account_problem(exc) or str(exc)
            session["status"] = "failed"
            session["error"]  = message
            # v4.20: clear processing_started_at so the watchdog doesn't re-fail us
            update_session(session_id, status="failed", error=message, processing_started_at=None)
            return

        # ── Step 4: Generate PDF ─────────────────────────────────────────────
        try:
            pdf_bytes = await asyncio.to_thread(generate_pdf, report_data=report_data, candidate=candidate)
            session["pdf_bytes"] = pdf_bytes
            update_session(session_id, pdf_bytes=pdf_bytes)
            logger.info("PDF generated (%d bytes) for session %s", len(pdf_bytes), session_id)
        except Exception as exc:
            logger.error("PDF failed for %s: %s", session_id, exc, exc_info=True)
            session["pdf_error"] = str(exc)
            update_session(session_id, pdf_error=str(exc))

        session["status"] = "completed"
        # v4.20: clear watchdog timestamp on successful completion
        update_session(session_id, status="completed", processing_started_at=None)
        logger.info("Session %s fully completed", session_id)

    except Exception as exc:
        logger.error("FATAL background task error for session %s: %s", session_id, exc, exc_info=True)
        message = account_problem(exc) or f"Unexpected error: {str(exc)}"
        session["status"] = "failed"
        session["error"]  = message
        update_session(session_id, status="failed", error=message, processing_started_at=None)


# ─── API: Submit All Answers ─────────────────────────────────────────────────
@app.post("/api/submit-all")
async def submit_all(req: SubmitAllRequest, background_tasks: BackgroundTasks):
    session = _get(req.session_id)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")
    if session.get("status") == "processing":
        return {"status": "already_processing"}
    await _refuse_if_stopped(req.session_id, session, req.answers, req.answer_meta)

    answers = req.answers
    if session.get("assessment_type") == PQI:
        # The browser's answers are laid over those already saved; a repeated
        # submit of a finished attempt changes nothing.
        if session.get("status") == "completed":
            return {"status": "completed", "total": len(session["questions"])}
        answers, meta = pqi_service.merge_submission(session, req.answers, req.answer_meta)
        session["answer_meta"] = meta
        update_session(req.session_id, answer_meta=meta)

    session["collected_answers"] = answers
    session["status"]            = "processing"
    session["progress"]          = 0
    update_session(req.session_id, collected_answers=answers, status="processing", progress=0,
                   processing_started_at=_now_utc())

    # Route through the shared pipeline semaphore so 11 candidates hitting
    # Submit simultaneously don't stampede the Anthropic rate limit and
    # kill each other's jobs. Excess submissions queue politely.
    background_tasks.add_task(_pipeline_guarded, req.session_id, "submit")
    if proctoring.configured():
        # Its own thread, not a background task: those run one after another,
        # and the scoring above takes minutes.
        asyncio.get_running_loop().run_in_executor(None, _camera_finished, req.session_id, session)
    logger.info(
        "Submitted session %s with %d answers (queued behind pipeline semaphore cap=%d)",
        req.session_id, len(req.answers), _PIPELINE_MAX_CONCURRENT,
    )
    return {"status": "processing", "total": len(session["questions"])}


# ─── API: Poll submission status ─────────────────────────────────────────────
@app.get("/api/submission-status/{session_id}")
async def submission_status(session_id: str):
    session = _get(session_id)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")
    return {
        "status":   session.get("status", "in_progress"),
        "progress": session.get("progress", 0),
        "total":    len(session.get("questions", [])),
        "error":    session.get("error"),
    }


# ─── API: Download PDF ──────────────────────────────────────────────────────
# Under /api/admin for a reason: on the HR platform the admin surface is gated
# by PATH. nginx matches ^/srt/(admin|api/admin), and only inside that match
# does it ask the portal who the caller is and attach X-Auth-Email. Everywhere
# else the header is deliberately cleared, so a caller cannot forge one.
#
# This endpoint used to sit at /api/download-pdf, outside that pattern. The
# console's other calls all go to /api/admin/... and were authorised; the
# download alone arrived with no identity and no token — SSO logins never set
# one — so every PDF came back "Unauthorized — admin only" to an admin who
# was signed in and looking at the dashboard that had just loaded fine.
#
# Any new admin endpoint belongs under this prefix for the same reason.
@app.get("/api/admin/download-pdf/{session_id}")
async def download_pdf(session_id: str, x_admin_token: str = Header(None), x_auth_email: str = Header(None)):
    if not _admin_identity(x_admin_token, x_auth_email):
        raise HTTPException(status_code=401, detail="Unauthorized — admin only")
    session = _get(session_id)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")
    pdf_bytes = session.get("pdf_bytes")
    if not pdf_bytes:
        detail = session.get("pdf_error", "PDF not ready yet")
        raise HTTPException(status_code=404, detail=detail)
    name = session["candidate"]["candidate_name"].replace(" ", "_")
    prefix = "RDC_PQI" if session.get("assessment_type") == PQI else "RDC_SBCA"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{prefix}_{name}.pdf"'},
    )


# ─── API: PQI — save each answer as it is written ────────────────────────────
# Candidate-facing, so NOT under /api/admin. It exposes nothing the candidate
# did not write, and accepts nothing after the attempt's server-side deadline.
@app.post("/api/save-answer")
async def save_answer_endpoint(req: SaveAnswerRequest):
    session = _get(req.session_id)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")
    if req.session_id in _watched or session.get("status") in HELD:
        await _refuse_if_stopped(req.session_id, session)
    try:
        pqi_service.save_answer(req.session_id, session, req.srt_id, req.text,
                                {"input": req.input, "language": req.language})
    except pqi_service.AnswerRejected as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc))
    return {"saved": True}


@app.get("/api/session-state/{session_id}")
async def session_state(session_id: str):
    """PQI: the questions, saved answers and time left, so a reopened page resumes."""
    session = _get(session_id)
    if not session or session.get("assessment_type") != PQI:
        raise HTTPException(status_code=404, detail="Session not found")
    return pqi_service.candidate_payload(session_id, session, resumed=False)


# ─── API: Admin — PQI master status and evaluation audit ─────────────────────
@app.get("/api/admin/pqi-master")
async def admin_pqi_master(x_admin_token: str = Header(None), x_auth_email: str = Header(None)):
    if not _admin_identity(x_admin_token, x_auth_email):
        raise HTTPException(status_code=401, detail="Unauthorized")
    return pqi_service.master_status()


@app.get("/api/admin/session-evaluations/{session_id}")
async def admin_session_evaluations(session_id: str, x_admin_token: str = Header(None),
                                    x_auth_email: str = Header(None)):
    """Every AI evaluation recorded for a PQI attempt, in order: first pass, reviews, errors."""
    if not _admin_identity(x_admin_token, x_auth_email):
        raise HTTPException(status_code=401, detail="Unauthorized")
    session = _get(session_id)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")
    if session.get("assessment_type") != PQI:
        raise HTTPException(status_code=400, detail="An evaluation audit is recorded for PQI attempts only.")
    return {
        "session_id":      session_id,
        "candidate":       session.get("candidate"),
        "master_version":  session.get("master_version"),
        "master_sha256":   session.get("master_sha256"),
        "rubric_version":  session.get("rubric_version"),
        "prompt_version":  session.get("prompt_version"),
        "evaluator_model": session.get("evaluator_model"),
        "generation_seed": session.get("generation_seed"),
        "generation_info": session.get("generation_info"),
        "evaluations":     list_evaluations(session_id),
    }


# The old path, kept so an open console tab or a bookmark still works.
# A redirect rather than a second copy of the handler: the point is to land on
# the gated path, which is the only place the identity gets attached. Carries
# ROOT_PATH because the redirect is followed by the browser, which knows the
# app as /srt and not as /.
@app.get("/api/download-pdf/{session_id}")
async def download_pdf_legacy(session_id: str):
    return RedirectResponse(
        f"{ROOT_PATH}/api/admin/download-pdf/{quote(session_id, safe='')}",
        status_code=307,
    )
