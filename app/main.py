from __future__ import annotations

import hashlib
import secrets
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

import httpx
from fastapi import (
    BackgroundTasks,
    Depends,
    FastAPI,
    File,
    Form,
    Header,
    HTTPException,
    Query,
    Request,
    UploadFile,
)
from fastapi.concurrency import run_in_threadpool
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field
from sqlalchemy import desc, select
from sqlalchemy.orm import Session

from app import auth
from app.agents_api import router as agents_router
from app.ai_models_api import router as ai_models_router
from app.application_api import router as application_router
from app.application_inbox_api import router as application_inbox_router
from app.auth import PASSWORD_MIN_LENGTH, CurrentUser, current_user, get_user_db
from app.auth import router as auth_router
from app.automation_api import router as automation_router
from app.db import engine
from app.db_migrations import run_migrations
from app.discovery_api import router as discovery_router
from app.failover_api import router as failover_router
from app.hunter_api import router as hunter_router
from app.infrastructure.browser import shutdown_browser_service
from app.job_description_api import router as job_description_router
from app.job_insights_api import router as job_insights_router
from app.models import (
    Application,
    CandidateProfile,
    Evidence,
    Job,
    KnowledgeAnswer,
    Resume,
    ResumeDocument,
    ResumeVariant,
    SavedSearch,
    SchedulerJob,
    SearchRun,
)
from app.monitoring_api import router as monitoring_router
from app.orchestration_api import router as orchestration_router
from app.outreach_api import router as outreach_router
from app.rag_api import router as rag_router
from app.resume_api import router as resume_router
from app.scheduler import build_scheduler
from app.scheduler_hooks import run_soon
from app.schemas import (
    ApifySearchIn,
    ApiKeysIn,
    ApplicationUpdateIn,
    ApproveIn,
    BulkTailorIn,
    EvidenceIn,
    KnowledgeIn,
    ManualJobIn,
    McpTokenIn,
    ProfileIn,
    ProfilePatch,
    RecruiterIn,
    SettingsIn,
    SettingsPatch,
    TailorTasksCancelIn,
    TailorTasksIn,
)
from app.security import SecretsUnavailable
from app.services import approval as approval_service
from app.services import (
    backoff,
    context_builder,
    document_text,
    evidence_tags,
    feedback_learning,
    mcp_tokens,
    preparation,
    ranker,
    resume_parsing,
    resume_verification,
    server_settings,
    tailor_tasks,
    tracing,
)
from app.services.ai_config import PROVIDERS as AI_PROVIDERS
from app.services.ai_config import STAGES as AI_STAGES
from app.services.ai_config import env_defaults as ai_env_defaults
from app.services.ai_config import resolve as resolve_ai_config
from app.services.ai_model_config import catalog_ready, route_changed
from app.services.approval import ApprovalRefused
from app.services.contacts import recruiters_of, set_primary_recruiter
from app.services.exports import markdown_to_simple_pdf
from app.services.knowledge import question_key
from app.services.model_resolution import route_of
from app.services.sources import (
    board_teams,
    import_greenhouse,
    import_lever,
    preview_board,
    refresh_apify_run,
    start_apify_search,
    upsert_job,
)
from app.services.structured_resume import clean_raw_text
from app.services.user_settings import (
    EXECUTION_MODES,
    PROCESSING_LIMITS,
    auto_tailor_for,
    execution_mode_for,
    key_status,
    lock_settings_row,
    processing_limits,
    processing_maximums,
    set_user_keys,
    settings_for,
    tailoring_length_for,
)
from app.services.workflow import (
    SKIP_TAILORING_STATUSES,
    approve_job,
    get_profile,
    skip_tailoring,
    tailor_job,
)
from app.settings import get_settings
from app.setup_guide_api import router as setup_guide_router
from app.tenancy import require_user_id
from app.workers_api import router as workers_router
from app.workspace import download_headers, packet_download_name
from app.workspace import router as workspace_router

run_migrations(engine)
server_settings.apply()  # the configuration an admin saved (Settings → AI agents & automation) over the environment's
settings = get_settings()
# One scheduler per process. Manual triggers use it even when the background loop is disabled.
scheduler = build_scheduler()
tailor_worker = tailor_tasks.build_worker()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    if scheduler.enabled:
        await scheduler.start()
    if tailor_worker.enabled:
        await tailor_worker.start()
    try:
        yield
    finally:
        await tailor_worker.stop()
        await scheduler.stop()
        # The shared browser starts lazily on first use (JD recovery); closing it here leaves no Chromium behind.
        await shutdown_browser_service()


app = FastAPI(title=settings.app_name, version="0.5.0", lifespan=lifespan)
app.state.scheduler = scheduler


@app.exception_handler(RequestValidationError)
async def safe_password_validation(request: Request, exc: RequestValidationError):
    if request.url.path == "/api/auth/password":
        errors = [{k: error[k] for k in ("loc", "msg", "type")} for error in exc.errors()]
        return JSONResponse(status_code=422, content={"detail": errors})
    return await request_validation_exception_handler(request, exc)


app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static")
app.include_router(auth_router)
app.include_router(workspace_router)
app.include_router(hunter_router)
app.include_router(monitoring_router)
app.include_router(orchestration_router)
app.include_router(workers_router)
app.include_router(resume_router)
app.include_router(job_description_router)
app.include_router(job_insights_router)
app.include_router(discovery_router)
app.include_router(ai_models_router)
app.include_router(failover_router)
app.include_router(application_inbox_router)
app.include_router(application_router)
app.include_router(setup_guide_router)
app.include_router(agents_router)
app.include_router(rag_router)
app.include_router(automation_router)
app.include_router(outreach_router)

# Reachable without signing in. Cron and admin routes are protected by their own secrets.
PUBLIC_PATHS = {"/health", "/login", "/signup", "/api/auth/login", "/api/auth/signup", "/api/auth/logout"}
TOKEN_PREFIXES = ("/api/cron/", "/api/admin/")
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


def _cross_site(request: Request) -> bool:
    origin = request.headers.get("origin")
    return bool(origin) and urlparse(origin).netloc != request.headers.get("host", "")


@app.middleware("http")
async def require_sign_in(request: Request, call_next):
    """Every page and API call needs a signed-in user, except the sign-in flow, static files and health."""
    path = request.url.path
    if request.method not in SAFE_METHODS and _cross_site(request):
        return JSONResponse({"detail": "Cross-site requests are not allowed"}, status_code=403)
    request.state.user = None
    if not (path == "/health" or path.startswith("/static/") or path.startswith(TOKEN_PREFIXES)):
        request.state.user = await run_in_threadpool(auth.authenticate, request)
    if request.state.user is None and not (path in PUBLIC_PATHS or path.startswith("/static/")
                                           or path.startswith(TOKEN_PREFIXES)):
        if path.startswith("/api/"):
            return JSONResponse({"detail": "Sign in required"}, status_code=401)
        return RedirectResponse("/login", status_code=303)
    # One correlation ID per request, so every third-party call this request makes can be found together
    # (app.services.tracing). Nothing downstream has to pass it around.
    user = request.state.user
    with tracing.trace("api", workflow_type="system", user_id=getattr(user, "id", None), inherit=False) as ctx:
        response = await call_next(request)
        response.headers["X-Trace-Id"] = ctx.trace_id
        return response


templates = Jinja2Templates(directory="app/templates")


def job_dict(j: Job) -> dict:
    return {
        "id": j.id, "title": j.title, "company": j.company, "location": j.location,
        "url": j.url, "source": j.source, "fit_score": j.fit_score,
        "fit_analysis": j.fit_analysis, "status": j.status, "discovered_at": j.discovered_at.isoformat(),
    }


def _asset_version() -> str:
    # Cache-bust static assets whenever any of them changes, not only on version bumps. Every script and stylesheet
    # counts: a hand-kept list once left resume_data.js out, and browsers kept running its old copy.
    static = Path(__file__).parent / "static"
    assets = [path for pattern in ("*.js", "*.css") for path in static.glob(pattern)]
    return f"{app.version}-{max((int(path.stat().st_mtime) for path in assets), default=0)}"


@app.get("/health")
def health():
    return {"ok": True, "time": datetime.now(UTC).isoformat()}


# ───────────── sign-in pages ─────────────

def _auth_page(request: Request, mode: str):
    if request.state.user is not None:
        return RedirectResponse("/", status_code=303)
    return templates.TemplateResponse(request=request, name="auth.html", context={
        "mode": mode, "endpoint": f"/api/auth/{mode}", "allow_signup": settings.allow_signup,
        "password_min": PASSWORD_MIN_LENGTH, "version": _asset_version()})


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    return _auth_page(request, "login")


@app.get("/signup", response_class=HTMLResponse)
def signup_page(request: Request):
    return _auth_page(request, "signup")


# ───────────── scheduler ─────────────

@app.get("/api/system/scheduler")
def scheduler_status(user: CurrentUser = Depends(current_user)):
    """Scheduler state on this instance plus each job's lease and last run, shared by all instances.

    Job results and errors span every account, so only the admin sees them.
    """
    status = scheduler.status()
    if not user.is_admin:
        for job in status["jobs"]:
            job.update(last_result=None, last_error=None, locked_by=None)
    return status


def require_admin(x_admin_token: str | None = Header(default=None)) -> None:
    expected = settings.admin_token
    if not expected:
        raise HTTPException(403, "Manual scheduler triggers are disabled until ADMIN_TOKEN is set")
    if not x_admin_token or not secrets.compare_digest(x_admin_token, expected):
        raise HTTPException(401, "Invalid admin token")


@app.post("/api/admin/scheduler/{job_name}/run", dependencies=[Depends(require_admin)])
async def scheduler_run(job_name: str):
    """Run one scheduled job now, with the same code and database lease as the scheduler."""
    name = job_name.replace("-", "_")
    if name not in scheduler.specs:
        raise HTTPException(404, f"Unknown scheduled job '{job_name}'. Jobs: {', '.join(scheduler.specs)}")
    outcome = await scheduler.run_job(name, trigger="manual")
    if outcome.status == "busy":
        raise HTTPException(409, outcome.error)
    return outcome.public()


# ───────────── workspace shell and settings ─────────────

@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request, db: Session = Depends(get_user_db)):
    # The workspace is a client-rendered app; the shell only carries boot data.
    app_setting = settings_for(db)
    profile = get_profile(db)
    return templates.TemplateResponse(request=request, name="dashboard.html", context={
        "app_setting": app_setting, "profile": profile, "max_upload_mb": settings.max_resume_upload_mb,
        "version": _asset_version(), "user": request.state.user.public(),
    })


@app.get("/api/settings")
def settings_get(db: Session = Depends(get_user_db)):
    value = settings_for(db)
    keys = key_status(db)
    configured = {name: keys[name]["configured"] for name in ("openrouter", "openai", "anthropic", "gemini", "apify")}
    overrides = (value.preferences or {}).get("ai") or {}
    effective = resolve_ai_config(settings, overrides)
    return {"llm_provider": effective["llm_provider"], "model": effective["model"],
            "application_mode": value.application_mode, "min_review_score": value.min_review_score,
            "execution_mode": execution_mode_for(db),
            # What this account runs at once, and the most the server will allow it to.
            **processing_limits(db), "processing_maximums": processing_maximums(),
            # How it backs off when a provider rate limits it, with the first few waits spelled out.
            "rate_limits": backoff.policy_for(db, value.user_id).public(),
            # Whether ranking queues qualified jobs for tailoring by itself (app.services.auto_tailor).
            "auto_tailor": auto_tailor_for(db),
            # The default length of tailored resumes (app.services.resume_length): pages, budgets and presets.
            "tailoring_length": tailoring_length_for(db),
            "ranking_interval_server_minutes": server_settings.value("ranking_interval_minutes"),
            "configured": {**configured, "mock": True, "litellm": catalog_ready(db, value.user_id)},
            "keys": keys,
            "secret_storage": bool(settings.secret_key),
            # Raw saved values (blank = inherit) plus the server defaults, for the editor.
            # In gateway mode the form shows the direct provider the gateway switch returns to, not "litellm".
            "ai": {"saved": {"llm_provider": (overrides.get("previous_provider") or ""
                                              if (overrides.get("llm_provider") or "") == "litellm"
                                              else overrides.get("llm_provider") or ""),
                             "model": overrides.get("model") or "",
                             "stage_models": overrides.get("stage_models") or {},
                             "require_free": overrides.get("require_free")},
                   "env": ai_env_defaults(settings), "effective": effective}}


@app.put("/api/settings")
def settings_put(payload: SettingsIn, db: Session = Depends(get_user_db)):
    provider = payload.llm_provider.strip().lower()
    if provider and provider not in AI_PROVIDERS:
        raise HTTPException(422, "Unsupported LLM provider")
    if payload.application_mode not in {"manual_approval", "automatic"}:
        raise HTTPException(422, "Unsupported application mode")
    if payload.execution_mode is not None and payload.execution_mode not in EXECUTION_MODES:
        raise HTTPException(422, "Unsupported execution mode")
    unknown = set(payload.stage_models) - {stage for stage, _ in AI_STAGES}
    if unknown:
        raise HTTPException(422, f"Unknown stage(s): {', '.join(sorted(unknown))}")
    value = settings_for(db)
    execution_mode = payload.execution_mode or execution_mode_for(db)
    ai = {"llm_provider": provider, "model": payload.model.strip(),
          "stage_models": {k: v.strip()[:300] for k, v in payload.stage_models.items() if v.strip()},
          "require_free": payload.require_free}
    # The route (LiteLLM or direct) is chosen only with the gateway switch (PUT /api/settings/ai/gateway). While the
    # gateway is on, this form edits the direct provider that turning it off returns to — never the route itself.
    saved_ai = (value.preferences or {}).get("ai") or {}
    if resolve_ai_config(settings, saved_ai)["llm_provider"] == "litellm":
        ai["previous_provider"] = provider if provider != "litellm" else saved_ai.get("previous_provider", "")
        ai["llm_provider"] = "litellm"
    ceilings = processing_maximums()
    limits = {**processing_limits(db),
              **{name: min(asked, ceilings[name]) for name in PROCESSING_LIMITS
                 if (asked := getattr(payload, name)) is not None}}
    if payload.ranking_interval_minutes is not None:
        limits["ranking_interval_minutes"] = payload.ranking_interval_minutes
    # Anything the payload leaves out keeps what is saved; the policy itself clamps whatever is written.
    saved_backoff = (value.preferences or {}).get("rate_limits") or {}
    rate_limits = backoff.policy_from({**saved_backoff, **{
        key: given for key, given in (("enabled", payload.rate_limit_backoff),
                                      ("base_seconds", payload.rate_limit_base_seconds),
                                      ("multiplier", payload.rate_limit_multiplier),
                                      ("max_seconds", payload.rate_limit_max_seconds)) if given is not None}})
    # Turning automatic tailoring on marks the moment: only jobs ranked after it are queued (no backfill).
    auto_tailor = {**((value.preferences or {}).get("auto_tailor") or {})}
    was_on = bool(auto_tailor.get("enabled"))
    if payload.auto_tailor is not None:
        auto_tailor["enabled"] = payload.auto_tailor
    if payload.auto_tailor_min_fit_score is not None:
        auto_tailor["min_fit_score"] = payload.auto_tailor_min_fit_score or None
    if auto_tailor.get("enabled") and (not was_on or not auto_tailor.get("enabled_at")):
        auto_tailor["enabled_at"] = datetime.now(UTC).replace(tzinfo=None).isoformat()
    elif not auto_tailor.get("enabled"):
        auto_tailor.pop("enabled_at", None)
    # The default length of tailored resumes: a page target and edited budgets ([] restores a preset).
    tailoring = {**((value.preferences or {}).get("tailoring") or {})}
    if payload.tailoring_length is not None:
        if payload.tailoring_length.pages is not None:
            tailoring["pages"] = payload.tailoring_length.pages
        for pages, budget in (payload.tailoring_length.budgets or {}).items():
            tailoring["budgets"] = {**(tailoring.get("budgets") or {}), pages: budget}
            if not budget:
                tailoring["budgets"].pop(pages)
    value.preferences = {**(value.preferences or {}), "ai": ai, "execution_mode": execution_mode,
                         "processing": limits, "auto_tailor": auto_tailor, "tailoring": tailoring,
                         "rate_limits": {k: v for k, v in rate_limits.public().items() if k != "ladder"}}
    effective = resolve_ai_config(settings, ai)
    moved = route_of(resolve_ai_config(settings, saved_ai)["llm_provider"]) != route_of(effective["llm_provider"])
    value.llm_provider, value.model = effective["llm_provider"], effective["model"][:300]
    value.application_mode, value.min_review_score = payload.application_mode, payload.min_review_score
    db.commit()
    if moved:
        route_changed(db, value.user_id)
    return settings_get(db)


@app.put("/api/settings/keys")
def settings_keys_put(payload: ApiKeysIn, db: Session = Depends(get_user_db)):
    """Save or remove the signed-in user's own API keys. Omitted keys are unchanged; "" removes one."""
    try:
        set_user_keys(db, payload.model_dump())
    except SecretsUnavailable as exc:
        raise HTTPException(400, f"{exc}. Ask the server admin to set SECRET_KEY.") from exc
    return settings_get(db)


@app.patch("/api/settings")
def settings_patch(payload: SettingsPatch, db: Session = Depends(get_user_db)):
    """Merge independent settings editors without resetting other overrides."""
    row = settings_for(db)
    row = lock_settings_row(db, row)
    changes = payload.model_dump(exclude_unset=True)
    ai = dict((row.preferences or {}).get("ai") or {})
    stages = {**ai.get("stage_models", {}), **changes.pop("stage_models", {})}
    saved = backoff.policy_for(db, row.user_id)
    current = {**ai, "stage_models": stages, "application_mode": row.application_mode,
               "min_review_score": row.min_review_score, "execution_mode": execution_mode_for(db),
               **processing_limits(db),
               "rate_limit_backoff": saved.enabled, "rate_limit_base_seconds": saved.base_seconds,
               "rate_limit_multiplier": saved.multiplier, "rate_limit_max_seconds": saved.max_seconds,
               **changes}
    return settings_put(SettingsIn(**current), db)


# ───────────── Claude Desktop MCP tokens ─────────────

@app.get("/api/settings/mcp-tokens")
def mcp_tokens_list(db: Session = Depends(get_user_db)):
    return {"tokens": mcp_tokens.list_tokens(db)}


@app.post("/api/settings/mcp-tokens")
def mcp_tokens_create(payload: McpTokenIn, db: Session = Depends(get_user_db)):
    """Create a token for the local MCP server. The plaintext is returned only in this response."""
    row, token = mcp_tokens.create_token(db, payload.name)
    return {**mcp_tokens.token_dict(row), "token": token}


@app.delete("/api/settings/mcp-tokens/{token_id}")
def mcp_tokens_revoke(token_id: int, db: Session = Depends(get_user_db)):
    if not mcp_tokens.revoke_token(db, token_id):
        raise HTTPException(404, "Token not found")
    return {"revoked": True}


# ───────────── jobs ─────────────

@app.get("/api/jobs")
def list_jobs(db: Session = Depends(get_user_db)):
    return [job_dict(j) for j in db.scalars(select(Job).order_by(desc(Job.discovered_at))).all()]


@app.post("/api/jobs/manual")
def add_job(payload: ManualJobIn, db: Session = Depends(get_user_db)):
    ref = hashlib.sha256(f"{payload.company}|{payload.title}|{payload.url}".encode()).hexdigest()[:40]
    job, created = upsert_job(db, source="manual", source_ref=ref, title=payload.title,
                              company=payload.company, location=payload.location, url=payload.url,
                              description=payload.description)
    return {"created": created, "job": job_dict(job)}


class BoardImportIn(BaseModel):
    """Which part of a company board to import; empty means every open role."""
    teams: list[str] = Field(default_factory=list, max_length=20)
    roles: list[str] = Field(default_factory=list, max_length=20)
    # Import only these postings. Omitted = no restriction; an explicit empty list imports nothing.
    source_refs: list[str] | None = Field(default=None, max_length=5000)


def _board_import(importer, db: Session, token: str, label: str, payload: BoardImportIn | None = None):
    try:
        payload = payload or BoardImportIn()
        extra = {"source_refs": payload.source_refs} if payload.source_refs is not None else {}
        return importer(db, token, teams=payload.teams, roles=payload.roles, **extra)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 404:
            raise HTTPException(404, f"No public {label} board named '{token}'") from exc
        raise HTTPException(502, f"{label} returned HTTP {exc.response.status_code}") from exc
    except httpx.HTTPError as exc:
        raise HTTPException(502, f"Could not reach {label}: {exc.__class__.__name__}") from exc
    except Exception as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/import/lever/{site}")
def lever(site: str, payload: BoardImportIn | None = None, db: Session = Depends(get_user_db)):
    return _board_import(import_lever, db, site, "Lever", payload)


@app.post("/api/import/greenhouse/{board_token}")
def greenhouse(board_token: str, payload: BoardImportIn | None = None, db: Session = Depends(get_user_db)):
    return _board_import(import_greenhouse, db, board_token, "Greenhouse", payload)


@app.get("/api/import/{kind}/{token}/teams")
def board_team_list(kind: Literal["greenhouse", "lever"], token: str, db: Session = Depends(get_user_db)):
    """The teams a company board has open roles in (nothing is imported)."""
    label = "Lever" if kind == "lever" else "Greenhouse"
    return {"teams": _board_import(lambda _db, tok, **_: board_teams(kind, tok), db, token, label)}


@app.post("/api/import/{kind}/{token}/preview")
def board_preview(kind: Literal["greenhouse", "lever"], token: str, payload: BoardImportIn | None = None,
                  db: Session = Depends(get_user_db)):
    """The roles an import would add, so a person can review them first (nothing is imported)."""
    label = "Lever" if kind == "lever" else "Greenhouse"
    return _board_import(lambda _db, tok, **kw: preview_board(_db, kind, tok, kw["teams"], kw["roles"]),
                         db, token, label, payload)


@app.post("/api/search/apify")
def apify_search(payload: ApifySearchIn, db: Session = Depends(get_user_db)):
    values = payload.model_dump()
    locations = list(dict.fromkeys(location.strip() for location in payload.locations if location.strip()))
    if not locations:
        locations = [payload.location.strip()]
    runs = []
    try:
        for location in locations:
            run = start_apify_search(db, {**values, "location": location})
            runs.append({"id": run.id, "external_run_id": run.external_run_id,
                         "actor_id": run.actor_id, "status": run.status,
                         "location": location})
    except Exception as exc:
        raise HTTPException(400, str(exc)) from exc
    return {**runs[0], "runs": runs}


@app.get("/api/search/apify/runs/{run_id}")
def apify_run_status(run_id: int, reimport: bool = False, db: Session = Depends(get_user_db)):
    run = db.get(SearchRun, run_id)
    if not run:
        raise HTTPException(404, "Search run not found")
    try:
        return refresh_apify_run(db, run, reimport=reimport)
    except Exception as exc:
        raise HTTPException(400, str(exc)) from exc


@app.get("/api/search/apify/runs")
def apify_runs(db: Session = Depends(get_user_db)):
    runs = db.scalars(select(SearchRun).order_by(desc(SearchRun.id)).limit(50)).all()
    names = dict(db.execute(select(SavedSearch.id, SavedSearch.name)).all())
    return [
        {
            "id": r.id, "external_run_id": r.external_run_id, "actor_id": r.actor_id,
            "status": r.status, "item_count": r.item_count, "created_jobs": r.created_jobs,
            "created_at": r.created_at.isoformat(), "completed_at": r.completed_at.isoformat() if r.completed_at else None,
            "error": r.error, "saved_search_id": r.saved_search_id,
            "saved_search_name": names.get(r.saved_search_id, ""),
        }
        for r in runs
    ]


@app.post("/api/jobs/{job_id}/rank", status_code=202)
def rank(job_id: int, request: Request, background: BackgroundTasks, db: Session = Depends(get_user_db)):
    """Queue a (re-)ranking of one job. The ranker runs asynchronously; poll /api/ranking/tasks for the result."""
    if not db.get(Job, job_id):
        raise HTTPException(404, "Job not found")
    out = ranker.request_ranking(db, [job_id], force=True, actor=f"user:{require_user_id(db)}")
    if out["skipped"]:
        raise HTTPException(409, out["skipped"][0]["reason"])
    run_soon(background, request.app, "ranking")
    return out


@app.post("/api/jobs/rank-batch", status_code=202)
def rank_batch(request: Request, background: BackgroundTasks, db: Session = Depends(get_user_db)):
    """Queue every job that has no ranking yet."""
    ids = db.scalars(select(Job.id).where(Job.fit_score.is_(None), Job.state.in_(ranker.RANK_WAITING_STATES))
                     .order_by(Job.id).limit(5000)).all()
    out = ranker.request_ranking(db, ids, force=False, only_unranked=True, actor=f"user:{require_user_id(db)}")
    run_soon(background, request.app, "ranking")
    return out


@app.get("/api/ranking/tasks")
def ranking_tasks(job_ids: str = "", db: Session = Depends(get_user_db)):
    """The latest ranking task of each listed job (comma-separated ids)."""
    try:
        ids = [int(part) for part in job_ids.split(",") if part.strip()][:500]
    except ValueError as exc:
        raise HTTPException(422, "job_ids must be comma-separated integers") from exc
    tasks = ranker.task_summaries(db, ids)
    return {"tasks": tasks, "active": sum(t["status"] in ("PENDING", "PROCESSING") for t in tasks)}


@app.get("/api/ranking/tracker")
def ranking_tracker(request: Request, q: str = Query("", max_length=200), location: str = Query("all", max_length=200),
                    db: Session = Depends(get_user_db)):
    """The ranking tracker: this account's waiting, running, retrying and recently finished ranking work.
    `q` and `location` narrow the lists (never the counts)."""
    out = ranker.tracker(db, require_user_id(db), q=q, location=location)
    worker = getattr(request.app.state, "scheduler", None)
    row = db.get(SchedulerJob, "ranking")
    live = bool(row and row.lock_expires_at and row.lock_expires_at > datetime.now(UTC).replace(tzinfo=None))
    # Only schedule facts: the job's results and errors span every account, so they stay admin-only.
    out["worker"] = {"enabled": bool(worker and worker.enabled and worker.interval("ranking") > 0),
                     "interval_minutes": worker.interval("ranking") if worker else 0, "running": live,
                     "next_run_at": row.next_run_at.isoformat() if row and row.next_run_at else None,
                     "last_finished_at": row.last_finished_at.isoformat() if row and row.last_finished_at else None}
    return out


class RankingRemoveIn(BaseModel):
    ids: list[int] = Field(min_length=1, max_length=5000)


@app.post("/api/ranking/remove")
def remove_from_ranking(payload: RankingRemoveIn, db: Session = Depends(get_user_db)):
    """Take jobs out of the ranking queue. Asking to rank one again later puts it back."""
    return ranker.remove_from_ranking(db, payload.ids, actor=f"user:{require_user_id(db)}")


@app.post("/api/ranking/finished/clear")
def clear_finished_rankings(db: Session = Depends(get_user_db)):
    """Clear the tracker's finished list. Only the view changes; ranking history is kept."""
    ranker.clear_finished(db, require_user_id(db))
    return {"ok": True}


@app.delete("/api/ranking/finished/clear")
def show_finished_rankings(db: Session = Depends(get_user_db)):
    """Show every ranking finished in the last 24 hours again."""
    ranker.clear_finished(db, require_user_id(db), clear=False)
    return {"ok": True}


@app.get("/api/jobs/{job_id}/rankings")
def job_rankings(job_id: int, db: Session = Depends(get_user_db)):
    """Every ranking version of a job, newest first. Earlier versions are never overwritten."""
    job = db.get(Job, job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    return {"job_id": job.id, "state": job.state.value,
            "rankings": [ranker.ranking_dict(r) for r in sorted(job.rankings, key=lambda r: -r.version)],
            "tasks": [ranker.task_dict(t) for t in sorted(job.ranking_tasks, key=lambda t: -t.id)]}


@app.post("/api/jobs/{job_id}/tailor")
def tailor(job_id: int, pages: int | None = Query(None, ge=1, le=3), db: Session = Depends(get_user_db)):
    """Tailor one job now. `pages` is its page target (1, 2 or 3); omitted, the default in Settings."""
    job = db.get(Job, job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    try:
        return _packet_response(db, job, tailor_job(db, job, pages=pages))
    except Exception as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/jobs/{job_id}/skip-tailoring")
def skip_tailor(job_id: int, db: Session = Depends(get_user_db)):
    """Send the master resume unchanged for a job that needs no tailoring. It is still reviewed before approval."""
    job = db.get(Job, job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    if job.status not in SKIP_TAILORING_STATUSES:
        raise HTTPException(409, "Only shortlisted or tailored jobs that are not yet approved can skip tailoring")
    try:
        return _packet_response(db, job, skip_tailoring(db, job))
    except Exception as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/jobs/bulk-tailor")
def bulk_tailor(payload: BulkTailorIn, db: Session = Depends(get_user_db)):
    """Tailor (or skip tailoring for) selected Tailor-queue jobs a batch at a time; call again with `remaining`.

    Only shortlisted, tailored or sent-back jobs are processed, and jobs that already have a packet are
    skipped unless `regenerate` is set. One job failing does not stop the batch.
    """
    wanted = list(dict.fromkeys(payload.ids))
    jobs = {j.id: j for j in db.scalars(select(Job).where(Job.id.in_(wanted))).all()}
    has_packet = set(db.scalars(select(ResumeVariant.job_id).where(ResumeVariant.job_id.in_(wanted))).all())
    queue = [i for i in wanted if i in jobs and jobs[i].status in SKIP_TAILORING_STATUSES
             and (payload.regenerate or i not in has_packet)]
    # The Tailor works from the Ranker's analysis: unranked jobs are reported, not sent to a model to fail.
    not_ranked = [i for i in queue if payload.mode != "skip" and not context_builder.is_ranked(jobs[i])]
    queue = [i for i in queue if i not in not_ranked]
    batch, remaining = queue[:payload.batch_size], queue[payload.batch_size:]
    run = skip_tailoring if payload.mode == "skip" else tailor_job
    done, errors = [], []
    for job_id in batch:
        try:
            out = _packet_response(db, jobs[job_id], run(db, jobs[job_id]))
            done.append({"id": job_id, "reviewer_score": out["reviewer_score"], "auto_approved": out["auto_approved"],
                         "untailored": out["untailored"]})
        except Exception as exc:
            db.rollback()
            errors.append({"id": job_id, "error": str(exc)[:300]})
    found = [i for i in wanted if i in jobs]
    return {"done": done, "errors": errors, "remaining": remaining, "not_ranked": not_ranked,
            "skipped": len(found) - len(queue) - len(not_ranked), "missing": len(wanted) - len(found)}


def _packet_response(db: Session, job: Job, resume: ResumeVariant) -> dict:
    return tailor_tasks.packet_outcome(db, job, resume)


@app.post("/api/tailor-tasks")
def queue_tailor_tasks(payload: TailorTasksIn, db: Session = Depends(get_user_db)):
    """Queue tailoring (or skip tailoring) for jobs; a background worker runs them, so the page can be left."""
    return tailor_tasks.enqueue(db, payload.ids, payload.mode, payload.regenerate, pages=payload.pages,
                               revise=payload.revise)


@app.get("/api/tailor-tasks")
def list_tailor_tasks(db: Session = Depends(get_user_db)):
    from app.services import workers

    items = tailor_tasks.list_tasks(db)
    workers.attach_tailoring_models(db, require_user_id(db), items)  # model and route per active task (read only)
    return items


@app.post("/api/tailor-tasks/cancel")
def cancel_tailor_tasks(payload: TailorTasksCancelIn, db: Session = Depends(get_user_db)):
    return {"cancelled": tailor_tasks.cancel_queued(db, payload.ids)}


@app.post("/api/tailor-tasks/clear")
def clear_tailor_tasks(db: Session = Depends(get_user_db)):
    """Hide finished tailoring tasks from the lists, as Running workers' Clear finished does. Nothing is deleted, so
    the job history and the Tailoring and Reviewing performance keep them."""
    from sqlalchemy import func

    from app.models import TailorTask
    from app.services import workers

    user_id = require_user_id(db)
    hidden = db.scalar(select(func.count()).select_from(TailorTask).where(
        TailorTask.user_id == user_id, TailorTask.status.in_(tailor_tasks.FINISHED))) or 0
    workers.clear_finished(db, user_id, "tailoring")
    return {"cleared": hidden}


@app.get("/api/jobs/{job_id}/resume.pdf")
def resume_pdf(job_id: int, db: Session = Depends(get_user_db)):
    resume = approval_service.export_variant(db, job_id)  # the approved version once approved, never a newer one
    if not resume:
        raise HTTPException(404, "No tailored resume for this job")
    _check_export(db, job_id)
    data = markdown_to_simple_pdf(resume.markdown)
    return Response(data, media_type="application/pdf",
                    headers=download_headers(packet_download_name(db, job_id, "pdf")))


def _check_export(db: Session, job_id: int) -> None:
    """An approved packet downloads only as it was approved (app.services.approval)."""
    try:
        approval_service.check_export(db, job_id)
    except approval_service.PacketChanged as exc:
        raise HTTPException(409, str(exc)) from exc


@app.post("/api/jobs/{job_id}/approve")
def approve(job_id: int, payload: ApproveIn | None = None, db: Session = Depends(get_user_db)):
    """Approve a reviewed packet. A score below your minimum needs `override=true`, which is recorded.

    The minimum can be waived for one packet; review itself cannot be skipped. A packet the reviewer never
    scored has nothing to weigh up, so it is still refused.
    """
    payload = payload or ApproveIn()
    job = db.get(Job, job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    if not job.resumes:
        raise HTTPException(400, "Tailor and review a resume before approval")
    latest = max(job.resumes, key=lambda item: item.version)
    min_score = settings_for(db).min_review_score
    if latest.reviewer_score is None:
        raise HTTPException(400, "Review the tailored resume before approving it")
    below = latest.reviewer_score < min_score
    if below and not payload.override:
        # Structured so the screen can offer the override instead of only reporting the refusal.
        raise HTTPException(400, {"message": f"Resume review score must be at least {min_score}",
                                  "reviewer_score": latest.reviewer_score, "min_review_score": min_score,
                                  "can_override": True})
    try:
        app_obj = approve_job(db, job, override=below, note=payload.note, by_person=True)
    except ApprovalRefused as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    feedback_learning.record(db, job, "APPROVED")  # teaches the domain filter what a good job looks like
    feedback_learning.after_feedback(db, job.user_id)
    db.commit()
    return {"application_id": app_obj.id, "status": app_obj.status, "apply_url": job.url,
            "approval_override": app_obj.approval_override, "reviewer_score": latest.reviewer_score,
            "min_review_score": min_score}


@app.post("/api/jobs/{job_id}/applied")
def applied(job_id: int, payload: RecruiterIn, db: Session = Depends(get_user_db)):
    from app.services import apply_queue

    job = db.get(Job, job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    if job.application is None:
        # A person reporting an application made before approving it here: approve the packet first (as before).
        try:
            approve_job(db, job)
        except ApprovalRefused as exc:
            raise HTTPException(409, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
    # The one recorder MCP uses too: account lock, approved digest, duplicates and other clients' claims.
    result = apply_queue.record_submission(
        db, job, claim_token=payload.claim_token, client="apply_kit", confirmation_id=payload.confirmation_id,
        submitted_by="you", submitted_via="apply_kit" if payload.claim_token else "manual")
    if result.status == "NOT_APPROVED":
        raise HTTPException(400, "Application must be approved before marking applied")
    if not result.ok:
        raise HTTPException(409, {"message": result.reason or "Not recorded", "status": result.status,
                                  "duplicate_of_job_id": result.duplicate_job_id})
    app_obj = result.application
    if result.status == "ALREADY_APPLIED":
        return {"status": app_obj.status, "followup_due_at": app_obj.followup_due_at, "already_applied": True}
    feedback_learning.record(db, job, "APPLIED")
    # Only overwrite what the confirmation step actually supplied.
    if payload.recruiter_name or payload.recruiter_email:
        set_primary_recruiter(app_obj, payload.recruiter_name or app_obj.recruiter_name,
                              payload.recruiter_email or app_obj.recruiter_email)
    app_obj.notes = payload.notes or app_obj.notes
    db.commit()
    return {"status": app_obj.status, "followup_due_at": app_obj.followup_due_at}


@app.get("/api/applications")
def application_list(db: Session = Depends(get_user_db)):
    rows = db.scalars(select(Application).order_by(desc(Application.id))).all()
    return [{"id": item.id, "job_id": item.job_id, "status": item.status,
             "notes": item.notes, "recruiter_name": item.recruiter_name,
             "recruiter_email": item.recruiter_email, "recruiters": recruiters_of(item),
             "approved_resume_id": item.approved_resume_id} for item in rows]


@app.get("/api/jobs/{job_id}/application-detail")
def application_detail(job_id: int, db: Session = Depends(get_user_db)):
    job = db.get(Job, job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    resume = db.scalar(select(ResumeVariant).where(ResumeVariant.job_id == job.id)
                       .order_by(desc(ResumeVariant.version)).limit(1))
    app_obj = job.application
    questions = db.scalars(select(KnowledgeAnswer).where(KnowledgeAnswer.source_job_id == job.id)).all()
    return {"job": {**job_dict(job), "description": job.description},
            "resume": None if not resume else {"id": resume.id, "version": resume.version,
                "markdown": resume.markdown, "cover_letter": resume.cover_letter,
                "reviewer_score": resume.reviewer_score, "reviewer_notes": resume.reviewer_notes},
            "application": None if not app_obj else {"id": app_obj.id, "status": app_obj.status,
                "notes": app_obj.notes, "recruiter_name": app_obj.recruiter_name,
                "recruiter_email": app_obj.recruiter_email, "recruiters": recruiters_of(app_obj)},
            "questions": [{"id": q.id, "question": q.question, "answer": q.answer,
                            "verified": q.verified, "sensitive": q.sensitive} for q in questions]}


@app.patch("/api/applications/{application_id}")
def application_update(application_id: int, payload: ApplicationUpdateIn, db: Session = Depends(get_user_db)):
    item = db.get(Application, application_id)
    if not item:
        raise HTTPException(404, "Application not found")
    item.notes = payload.notes
    set_primary_recruiter(item, payload.recruiter_name, payload.recruiter_email)
    if payload.status:
        if payload.status not in {"pending_approval", "rejected"}:
            raise HTTPException(422, "Only pending approval or rejected may be set here")
        if item.status == "approved":
            # The approval no longer stands: withdraw it as send-back and reject do (snapshot revoked; back to
            # pending approval also takes the canonical state READY_TO_APPLY -> REVIEWED).
            if payload.status == "pending_approval":
                approval_service.revoke(db, item.job, "Moved back to pending approval")
            else:
                approval_service.withdraw(db, item, "Rejected after approval")
        item.status = payload.status
        item.job.status = payload.status
        # A preparation graph run waiting for this packet's decision records it (never blocks, never raises).
        preparation.on_decision(db, item.job, "rejected" if payload.status == "rejected" else "revise")
    db.commit()
    return {"ok": True, "status": item.status}


# ───────────── profile, resumes, evidence, knowledge ─────────────

@app.get("/api/profile")
def profile_get(db: Session = Depends(get_user_db)):
    p = get_profile(db)
    return {c.name: getattr(p, c.name) for c in CandidateProfile.__table__.columns if c.name not in {"updated_at", "user_id"}}


@app.put("/api/profile")
def profile_put(payload: ProfileIn, db: Session = Depends(get_user_db)):
    p = get_profile(db)
    values = payload.model_dump(exclude_none=True)
    text = values.pop("master_resume", None)
    for key, value in values.items():
        setattr(p, key, value)
    created = _save_resume_text(db, p, text)
    db.commit()
    return {"ok": True, **created}


def _save_resume_text(db: Session, profile: CandidateProfile, text: str | None) -> dict:
    """Edited resume text is a new version of its own. It is never made active here and never written over the
    master text, which mirrors the active version (resume_verification.set_active)."""
    if text is not None and not text.strip():
        # Text never clears a resume (the master text mirrors the active one): delete a resume to remove it.
        raise HTTPException(422, "Resume text is empty. To remove a resume, delete it in Settings → Resumes.")
    if text is None or text.strip() == (profile.master_resume or "").strip():
        return {}
    db.flush()
    version = resume_verification.save_text_version(db, profile, text)
    return {"created_resume_id": version.id, "created_resume_version": version.version,
            "created_resume_active": version.is_active} if version is not None else {}


@app.patch("/api/profile")
def profile_patch(payload: ProfilePatch, db: Session = Depends(get_user_db)):
    """Save supplied fields only, preserving newer resume text and other editors."""
    row = get_profile(db)
    row = lock_settings_row(db, row)
    changes = payload.model_dump(exclude_unset=True)
    if "search_preferences" in changes:
        changes["search_preferences"] = {**(row.search_preferences or {}), **changes["search_preferences"]}
    text = changes.pop("master_resume", None)
    for key, value in changes.items():
        setattr(row, key, value)
    created = _save_resume_text(db, row, text)
    db.commit()
    return {**profile_get(db), **created}


@app.post("/api/profile/resume")
async def resume_upload(file: UploadFile = File(...), version_of: int | None = Form(None),
                        db: Session = Depends(get_user_db)):
    """Upload a resume file: a new resume, or (`version_of`, any version's id) a new version of that resume."""
    allowed = {"text/plain", "application/pdf",
               "application/vnd.openxmlformats-officedocument.wordprocessingml.document"}
    if file.content_type not in allowed:
        raise HTTPException(415, "Upload a TXT, PDF, or DOCX resume")
    data = await file.read(settings.max_resume_upload_mb * 1024 * 1024 + 1)
    if len(data) > settings.max_resume_upload_mb * 1024 * 1024:
        raise HTTPException(413, f"Resume exceeds {settings.max_resume_upload_mb} MB")
    if not data:
        raise HTTPException(400, "Resume is empty")
    extraction = None  # how the file was read, recorded with its version (resume extraction V2)
    try:
        if resume_parsing.extraction_v2(db, require_user_id(db)):
            from app.services.resume_extraction import pipeline
            from app.services.resume_extraction import store as extraction_store

            extraction = pipeline.extract(file.content_type, data,
                                          learned=extraction_store.learned(db, require_user_id(db)))
            extracted = extraction.text
        else:
            extracted = document_text.extract(file.content_type, data, v2=False)
    except Exception as exc:
        raise HTTPException(422, f"Could not read resume: {exc}") from exc
    extracted = clean_raw_text(extracted)
    if not extracted.strip():
        raise HTTPException(422, "No readable text was found in the resume")
    digest = hashlib.sha256(data).hexdigest()
    root = Path(settings.upload_dir) / str(require_user_id(db))  # each account's files in its own folder
    root.mkdir(parents=True, exist_ok=True)
    path = root / digest
    path.write_bytes(data)
    document = ResumeDocument(original_filename=Path(file.filename or "resume").name,
                              media_type=file.content_type, storage_path=str(path), checksum=digest,
                              size=len(data), extracted_text=extracted, active=False)
    existing = db.scalar(select(ResumeDocument).where(ResumeDocument.checksum == digest))
    if existing:
        existing.extracted_text, existing.storage_path = extracted, str(path)
        document = existing
    else:
        db.add(document)
    profile = get_profile(db)
    db.flush()
    # A new resume version (or the existing one for this exact file), parsed and unverified until reviewed. It does
    # not replace the active resume: only the account's first resume becomes active by itself.
    target = db.get(Resume, version_of) if version_of else None
    if version_of and target is None:
        raise HTTPException(404, "Resume not found")
    version = resume_verification.record_version(db, profile, extracted, document=document, source="upload",
                                                 extraction=extraction)
    if target is not None:
        try:
            resume_verification.add_to_family(db, version, target)
        except resume_verification.UnknownItem as exc:
            raise HTTPException(404, "Resume not found") from exc
    db.commit()
    db.refresh(document)
    return {"id": document.id, "filename": document.original_filename, "size": document.size,
            "resume_id": version.id, "resume_version": version.version, "is_active": version.is_active,
            "family_id": resume_verification.family_of(version)}


@app.get("/api/profile/resume")
def resume_download(db: Session = Depends(get_user_db)):
    document = db.scalar(select(ResumeDocument).where(ResumeDocument.active.is_(True)).order_by(desc(ResumeDocument.id)))
    if not document or not Path(document.storage_path).is_file():
        raise HTTPException(404, "No uploaded resume")
    return FileResponse(document.storage_path, media_type=document.media_type,
                        filename=document.original_filename)


@app.get("/api/evidence")
def evidence_get(db: Session = Depends(get_user_db)):
    items = db.scalars(select(Evidence).order_by(desc(Evidence.id))).all()
    resumes = evidence_tags.describe(db, db.info["user_id"], list(items)) if db.info.get("user_id") else {}
    return [{"id": e.id, "company": e.company, "role": e.role, "claim": e.claim,
             "context": e.context, "skills": e.skills, "tags": e.tags, "verified": e.verified, "source": e.source,
             **resumes.get(e.id, {"resumes": [], "all_resumes": e.source != "resume"})} for e in items]


@app.post("/api/evidence")
def evidence_post(payload: EvidenceIn, db: Session = Depends(get_user_db)):
    e = Evidence(**payload.model_dump(exclude={"resume_ids"}))
    db.add(e)
    db.flush()
    if payload.resume_ids:  # the resumes it belongs to; none = every resume
        try:
            evidence_tags.set_resumes(db, db.info["user_id"], e.id, payload.resume_ids)
        except evidence_tags.TagError as exc:
            db.rollback()
            raise HTTPException(404, str(exc)) from exc
    db.commit()
    db.refresh(e)
    return {"id": e.id}


@app.get("/api/knowledge")
def knowledge_get(db: Session = Depends(get_user_db)):
    rows = db.scalars(select(KnowledgeAnswer).order_by(desc(KnowledgeAnswer.updated_at))).all()
    return [{"id": q.id, "question": q.question, "answer": q.answer, "category": q.category,
             "answer_type": q.answer_type, "verified": q.verified, "sensitive": q.sensitive,
             "source_job_id": q.source_job_id, "use_count": q.use_count, "answer_options": q.answer_options or [],
             "asked_by": _asked_by(q.request_context)} for q in rows]


def _asked_by(context: dict | None) -> dict | None:
    """Which job's application form asked a question saved for you to answer."""
    if not context:
        return None
    return {key: context.get(key) for key in ("job_id", "company", "title", "field_label", "required", "note",
                                              "requested_at")}


@app.post("/api/knowledge")
def knowledge_post(payload: KnowledgeIn, db: Session = Depends(get_user_db)):
    key = question_key(payload.question)
    item = db.scalar(select(KnowledgeAnswer).where(KnowledgeAnswer.question_key == key))
    if item:
        if item.verified and item.answer != payload.answer and not payload.verified:
            raise HTTPException(409, "A verified answer already exists; verify the replacement explicitly")
        for field, value in payload.model_dump().items():
            setattr(item, field, value)
    else:
        item = KnowledgeAnswer(question_key=key, **payload.model_dump())
        db.add(item)
    db.commit()
    db.refresh(item)
    return {"id": item.id, "verified": item.verified}


@app.delete("/api/knowledge/{item_id}")
def knowledge_delete(item_id: int, db: Session = Depends(get_user_db)):
    item = db.get(KnowledgeAnswer, item_id)
    if not item:
        raise HTTPException(404, "Knowledge answer not found")
    db.delete(item)
    db.commit()
    return {"ok": True}


# ───────────── cron (external schedulers) ─────────────

def _check_cron_secret(x_cron_secret: str | None) -> None:
    if settings.cron_secret and not secrets.compare_digest(x_cron_secret or "", settings.cron_secret):
        raise HTTPException(401, "Invalid cron secret")


async def _cron_run(name: str) -> dict:
    outcome = await scheduler.run_job(name, trigger="cron")
    if outcome.status == "busy":
        raise HTTPException(409, outcome.error)
    return outcome.public()


@app.post("/api/cron/followups")
async def cron_followups(x_cron_secret: str | None = Header(default=None)):
    """Draft due follow-ups for every account, with each account's own AI key."""
    _check_cron_secret(x_cron_secret)
    return await _cron_run("followups")


@app.post("/api/cron/searches")
async def cron_searches(x_cron_secret: str | None = Header(default=None)):
    """Start the saved searches of every account whose schedule is not manual."""
    _check_cron_secret(x_cron_secret)
    return await _cron_run("hunter")
