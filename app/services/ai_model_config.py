"""The AI configuration service: the one way an account's AI model configuration changes.

    AI Orchestration → Models: edit ──► draft rows (the desired configuration, PostgreSQL)
    Preview ──► diff(active version, draft) + validation
    Apply ────► validate ─► AIConfigVersion N+1 (frozen snapshot); cache invalidated → the next request uses it
                        └─► refused: nothing changes, version N stays active, the audit says why
    Roll back ──► an old snapshot becomes the draft and is applied as a *new* version (history is immutable)

Each route — LiteLLM, or OpenRouter directly — has its own setup: its own workers, tiers and versions, made only of its
own models (model_resolution.ROUTES). Everything here works on the setup of the route in use unless told otherwise, so
switching route swaps the whole setup and never mixes two.

On the LiteLLM route a model is served by the account's LiteLLM or by a saved connection (app.services.ai_connections),
the same one for the whole setup.

Nothing here changes LiteLLM: Job Hunt OS lists its models and sends it requests, and LiteLLM is configured in
LiteLLM. Workers never read the draft; app.services.model_resolution reads only the latest version. Every attempt to
change the configuration — including rejected ones — is written to the audit trail. Snapshots, audit entries and API
responses never contain a credential.
"""
from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import (
    AI_MODEL_TYPES,
    REASONING_EFFORTS,
    AIConfigAuditEntry,
    AIConfigVersion,
    AIConnection,
    AIModel,
    AIRoutingConfig,
    LiteLLMConnection,
    ModelTier,
    User,
    WorkerModelConfig,
)
from app.security import decrypt_secret, encrypt_secret
from app.services import ai_snapshot, model_capacity, model_health, model_resolution
from app.services.ai_workers import (
    DEFAULT_TIERS,
    ESCALATION_CONDITIONS,
    WORKERS,
    label,
)
from app.services.litellm_client import LiteLLMAPI, LiteLLMError, normalize_base_url
from app.services.prompt_budget import TRIMMED_WORKERS
from app.services.redaction import redact_text, redact_value
from app.settings import get_settings

log = logging.getLogger("jobhunt.ai_model_config")

# The table also accepts AUTO_ROUTER, which versions written before snapshot schema 2 used (app.services.ai_snapshot).
MODEL_MODES = ("FIXED", "TIER")
MODEL_TYPES = tuple(t for t in AI_MODEL_TYPES if t != "AUTO_ROUTER")
TIER_NAME = re.compile(r"^[A-Z][A-Z0-9_]{1,59}$")
MODEL_NAME = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._:/@+\- ]{0,198}[A-Za-z0-9._:/@+\-])?$")  # LiteLLM aliases may hold spaces
LIMITS = {"temperature": (0.0, 2.0), "max_output_tokens": (1, 200_000), "context_window": (512, 2_000_000),
          "prompt_token_budget": (256, 2_000_000), "timeout_seconds": (1, 3600), "retry_count": (0, 10), "max_concurrency": (1, 100),
          "rest_seconds": (10, 604_800), "embedding_dimensions": (1, 65_536)}
MAX_MODEL_FALLBACKS = 4
WORKER_FIELDS = ("model_mode", "primary_model", "tier_name", "fallback_model", "secondary_models", "temperature", "max_output_tokens",
                 "context_window", "prompt_token_budget", "reasoning_effort", "timeout_seconds", "retry_count",
                 "max_concurrency", "use_structured_output", "enabled", "escalation")
CAPABILITIES = ("supports_structured_output", "supports_tools", "supports_reasoning", "supports_vision")
OVERRIDABLE = (*CAPABILITIES, "context_window", "max_output_tokens", "embedding_dimensions")
FIELD_LABELS = {"mode": "mode", "primary_model": "model", "tier": "tier", "fallback_model": "fallback model", "secondary_models": "secondary models",
                "fallback_models": "model fallbacks", "rest_seconds": "rest time",
                "temperature": "temperature", "max_output_tokens": "max output tokens",
                "context_window": "context window", "prompt_token_budget": "prompt token budget",
                "reasoning_effort": "reasoning effort",
                "timeout_seconds": "timeout", "retry_count": "retries", "max_concurrency": "max concurrency",
                "use_structured_output": "structured output", "enabled": "enabled", "escalation": "escalation",
                "model": "model", "description": "description", "send_metadata": "request metadata", "model_type": "type",
                "connection_id": "connection", "upstream_model": "provider's model name",
                "display_name": "name", "overrides": "overrides"}


class AIConfigError(Exception):
    status_code = 422

    def __init__(self, message: str, **detail: Any):
        super().__init__(message)
        self.detail = {"message": message, **detail}


class NotFound(AIConfigError):
    status_code = 404


class ConfigConflict(AIConfigError):
    status_code = 409


class ValidationFailed(AIConfigError):
    status_code = 422


def utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _actor(db: Session, user_id: int) -> str:
    return db.scalar(select(User.email).where(User.id == user_id)) or f"user:{user_id}"


def audit(db: Session, user_id: int, action: str, *, result: str = "SUCCEEDED", source: str = "USER",
          actor: str = "", version_number: int | None = None, changes: list[Any] | None = None,
          error: str | None = None) -> None:
    """Add an audit entry to the session (the caller commits). Everything stored is redacted."""
    db.add(AIConfigAuditEntry(user_id=user_id, action=action, result=result, source=source, actor=actor[:320],
                              version_number=version_number, changes=redact_value(changes) if changes else None,
                              error=redact_text(error, 1000), created_at=utcnow()))


# ───────────── the LiteLLM connection ─────────────

def connection_for(db: Session, user_id: int) -> LiteLLMConnection:
    row = db.scalar(select(LiteLLMConnection).where(LiteLLMConnection.user_id == user_id))
    if row is not None:
        return row
    try:
        row = LiteLLMConnection(user_id=user_id, created_at=utcnow(), updated_at=utcnow())
        db.add(row)
        db.commit()
    except IntegrityError:  # created by a concurrent request
        db.rollback()
        row = db.scalar(select(LiteLLMConnection).where(LiteLLMConnection.user_id == user_id))
        if row is None:
            raise
    return row


def _first_account(db: Session) -> int | None:
    return db.scalar(select(func.min(User.id)))


def base_url(conn: LiteLLMConnection) -> str | None:
    """The account's saved base URL, else LITELLM_BASE_URL."""
    return normalize_base_url(conn.base_url) or normalize_base_url(get_settings().litellm_base_url)


def api_key(db: Session, conn: LiteLLMConnection) -> str | None:
    """The account's saved key; LITELLM_API_KEY only for the first account, like the other .env keys."""
    saved = decrypt_secret(conn.api_key_enc)
    if saved:
        return saved
    env = get_settings().litellm_api_key
    return env if env and conn.user_id == _first_account(db) else None


def gateway_settings(db: Session, user_id: int) -> tuple[str | None, str | None]:
    """(base URL, API key) the LLM layer sends requests with. Read-only: it runs inside workers' transactions, so it
    must never create a row (and commit their pending work) the way connection_for does."""
    conn = db.scalar(select(LiteLLMConnection).where(LiteLLMConnection.user_id == user_id))
    if conn is not None:
        return base_url(conn), api_key(db, conn)
    settings = get_settings()
    key = settings.litellm_api_key if settings.litellm_api_key and user_id == _first_account(db) else None
    return normalize_base_url(settings.litellm_base_url), key


def connection_ids(db: Session, user_id: int) -> set[int]:
    """The account's saved connections (app.services.ai_connections) that can serve a model."""
    return set(db.scalars(select(AIConnection.id).where(AIConnection.user_id == user_id,
                                                        AIConnection.removed_at.is_(None))).all())


def current_route(db: Session, user_id: int) -> str:
    """The route whose setup the account's workers use now (model_resolution.ROUTES). Read-only."""
    from app.services.ai_config import resolve as resolve_ai_config
    from app.services.user_settings import ai_overrides

    return model_resolution.route_of(resolve_ai_config(get_settings(), ai_overrides(db, user_id))["llm_provider"])


def _served(row: AIModel, route: str) -> bool:
    return model_resolution.on_route(row.litellm_model_name, {
        "provider": row.provider, "underlying_model": row.underlying_model, "connection_id": row.connection_id,
        "model_type": row.model_type, "source": row.source, "present_in_litellm": row.present_in_litellm}, route)


def _foreign(db: Session, user_id: int, route: str) -> set[str]:
    """Catalog models that belong to another route than this one."""
    return {m.litellm_model_name for m in db.scalars(select(AIModel).where(AIModel.user_id == user_id)).all()
            if not _served(m, route)}


def catalog_ready(db: Session, user_id: int) -> bool:
    """Whether catalog models can be asked at all: LiteLLM has an address, or a connection is saved. Read-only."""
    return bool(gateway_settings(db, user_id)[0]) or bool(connection_ids(db, user_id))


def gateway_status(db: Session, user_id: int) -> dict[str, Any]:
    """Which way workers send requests now, and what each way needs, for the Overview switch. Read-only.

    There are two routes: the LiteLLM gateway, or the one direct provider chosen in Settings (with its model).
    `direct_provider` is the one turning the gateway off returns to (app.ai_models_api.gateway_put)."""
    from app.services.ai_config import resolve as resolve_ai_config
    from app.services.user_settings import KEY_LABELS, ai_overrides, user_keys

    overrides = ai_overrides(db, user_id)
    current = resolve_ai_config(get_settings(), overrides)["llm_provider"]
    gateway = current == "litellm"
    if gateway:
        direct = (overrides.get("previous_provider") or "").strip().lower()
        if not direct or direct == "litellm":
            env = (get_settings().llm_provider or "").lower()
            direct = env if env and env != "litellm" else "openrouter"
    else:
        direct = current
    direct_model = resolve_ai_config(get_settings(), {**overrides, "llm_provider": direct})["model"]
    base, _key = gateway_settings(db, user_id)
    conn = db.scalar(select(LiteLLMConnection).where(LiteLLMConnection.user_id == user_id))
    return {"gateway_enabled": gateway,
            "direct_provider": direct, "direct_label": KEY_LABELS.get(direct, direct.title()),
            "direct_model": direct_model, "direct_ready": direct == "mock" or bool(user_keys(db, user_id).get(direct)),
            "litellm_ready": bool(base) or bool(connection_ids(db, user_id)), "litellm_base_url": base or "",
            "litellm_status": conn.status if conn else None,
            "litellm_version": conn.litellm_version if conn else None}


def connection_public(db: Session, conn: LiteLLMConnection) -> dict[str, Any]:
    key = api_key(db, conn)
    settings = get_settings()
    return {"base_url": base_url(conn), "base_url_saved": conn.base_url or "",
            "base_url_env": normalize_base_url(settings.litellm_base_url),
            "api_key_configured": bool(key), "api_key_hint": f"…{key[-4:]}" if key and len(key) >= 8 else "",
            "api_key_source": "settings" if conn.api_key_enc else ("env" if key else None),
            "status": conn.status, "litellm_version": conn.litellm_version,
            "last_checked_at": _iso(conn.last_checked_at), "last_latency_ms": conn.last_latency_ms,
            "last_error": conn.last_error, "last_successful_sync_at": _iso(conn.last_discovery_at),
            "draft_revision": conn.draft_revision,
            "secret_storage": bool(settings.secret_key)}


def update_connection(db: Session, user_id: int, *, base: str | None = None, key: str | None = None) -> LiteLLMConnection:
    """Save connection settings. None leaves a value unchanged; "" clears it (and falls back to .env)."""
    conn = _locked_connection(db, user_id)
    if base is not None:
        clean = base.strip()
        if clean and normalize_base_url(clean) is None:
            raise AIConfigError("The LiteLLM base URL must be an http(s) URL")
        conn.base_url = normalize_base_url(clean) if clean else None
        conn.status = "UNKNOWN"
    if key is not None:
        conn.api_key_enc = encrypt_secret(key.strip()) if key.strip() else None
        conn.status = "UNKNOWN"
    conn.updated_at = utcnow()
    audit(db, user_id, "CONNECTION", actor=_actor(db, user_id),
          changes=[{"path": "connection", "fields": [n for n, v in (("base_url", base), ("api_key", key))
                                                  if v is not None]}])
    db.commit()
    return conn


def api_for(db: Session, user_id: int, service: str = "admin") -> LiteLLMAPI:
    """A LiteLLM API for the account. Ends the session's transaction first: no transaction is held across the
    network calls that follow (SQLite has a single writer, and their telemetry is written from another session)."""
    conn = connection_for(db, user_id)
    url, key = base_url(conn), api_key(db, conn)
    db.commit()
    if not url:
        raise AIConfigError("Add the LiteLLM base URL first (AI Orchestration → Models & routing → Settings)")
    return LiteLLMAPI(url, key, user_id=user_id, service=service)


def test_connection(db: Session, user_id: int) -> dict[str, Any]:
    """Reachability, authentication, model discovery and latency. Makes no model call."""
    conn = connection_for(db, user_id)
    report: dict[str, Any] = {"reachable": False, "authenticated": False, "discovery": False, "latency_ms": None,
                              "models": 0, "litellm_version": None, "error": None}
    started = utcnow()
    try:
        with api_for(db, user_id) as api:
            clock = time.monotonic()
            ready = api.readiness()
            report["latency_ms"] = int((time.monotonic() - clock) * 1000)
            report["reachable"] = True
            report["litellm_version"] = ready.get("litellm_version") if isinstance(ready, dict) else None
            names = api.model_names()
            report["authenticated"] = True
            report["models"] = len(names)
            api.model_info()
            report["discovery"] = True
        status = "CONNECTED"
    except AIConfigError as exc:
        status, report["error"] = "DISCONNECTED", str(exc)
    except LiteLLMError as exc:
        status = {"AUTH_FAILED": "AUTH_FAILED", "UNAVAILABLE": "UNAVAILABLE"}.get(exc.status, "DISCONNECTED")
        if report["authenticated"]:  # discovery alone failed
            status = "CONNECTED"
        report["error"] = str(exc)
    conn = _locked_connection(db, user_id)
    conn.status, conn.last_checked_at, conn.last_latency_ms = status, started, report["latency_ms"]
    conn.litellm_version = report["litellm_version"] or conn.litellm_version
    conn.last_error = redact_text(report["error"], 1000)
    db.commit()
    return {**report, "status": status, "label": {"CONNECTED": "Connected", "AUTH_FAILED": "Authentication failed",
                                                  "UNAVAILABLE": "LiteLLM unavailable"}.get(status, "Disconnected")}


def _locked_connection(db: Session, user_id: int) -> LiteLLMConnection:
    conn = connection_for(db, user_id)
    if db.get_bind().dialect.name == "sqlite":
        db.execute(update(LiteLLMConnection).where(LiteLLMConnection.id == conn.id).values(id=conn.id))
    return db.scalar(select(LiteLLMConnection).where(LiteLLMConnection.id == conn.id).with_for_update()
                     .execution_options(populate_existing=True))


# ───────────── seeding (the migration from .env and saved stage models) ─────────────

def _seeded(db: Session, user_id: int, route: str) -> bool:
    return db.scalar(select(AIConfigVersion.id).where(AIConfigVersion.user_id == user_id,
                                                      AIConfigVersion.route == route).limit(1)) is not None


def _next_version(db: Session, user_id: int) -> int:
    """Versions are numbered per account, across its routes, so a number names one configuration."""
    return int(db.scalar(select(func.max(AIConfigVersion.version_number))
                         .where(AIConfigVersion.user_id == user_id)) or 0) + 1


def ensure_seeded(db: Session, user_id: int, route: str | None = None) -> bool:
    """Create the setup of a route (by default the one in use) if the account has none. True when this call did."""
    route = route or current_route(db, user_id)
    if _seeded(db, user_id, route):
        return False
    return _seed_openrouter(db, user_id) if route == model_resolution.OPENROUTER else _seed_litellm(db, user_id)


def route_changed(db: Session, user_id: int) -> None:
    """The account's AI provider changed: its workers use the new route's setup from the next request, and a screen
    that still shows the old one can save nothing over it. Commits."""
    _bump(db, user_id, None)
    db.commit()
    model_resolution.invalidate(user_id)
    ensure_seeded(db, user_id)


def _seed_openrouter(db: Session, user_id: int) -> bool:
    """The OpenRouter setup, from what the account's workers really use on that route today, so nothing changes model
    by having a setup of its own: an assignment to an OpenRouter model and its OpenRouter backups, else the stage model
    from Settings, else nothing — such a worker follows the default model. Worker settings that never applied there
    (temperature, limits, escalation) stay blank. OpenRouter models leave the LiteLLM setup, which cannot serve them."""
    from app.services.ai_config import resolve as resolve_ai_config
    from app.services.user_settings import ai_overrides

    litellm, openrouter = model_resolution.ROUTES
    ensure_seeded(db, user_id, litellm)
    connection_for(db, user_id)
    try:
        mixed = snapshot_of(active_version(db, user_id, litellm))
        ours = {m.litellm_model_name for m in db.scalars(select(AIModel).where(
            AIModel.user_id == user_id, AIModel.enabled.is_(True), AIModel.removed_at.is_(None))).all()
            if _served(m, openrouter)}
        ai = resolve_ai_config(get_settings(), {**ai_overrides(db, user_id), "llm_provider": openrouter})
        known = set(db.scalars(select(AIModel.litellm_model_name).where(AIModel.user_id == user_id)).all())
        imported: list[dict[str, Any]] = []
        stamp = {"created_at": utcnow(), "updated_at": utcnow()}
        tiers = {**{name: {"description": text} for name, text, _env in DEFAULT_TIERS}, **(mixed.get("tiers") or {})}
        for name, tier in tiers.items():
            model = tier.get("model") if tier.get("model") in ours and tier.get("enabled", True) else None
            db.add(ModelTier(user_id=user_id, route=openrouter, name=name, description=tier.get("description") or "",
                             litellm_model_name=model, enabled=True, **stamp))
        for worker in WORKERS.values():
            config = (mixed.get("workers") or {}).get(worker.worker_type) or {}
            assigned = model_resolution.resolve_model(mixed, worker.worker_type)[0]
            mode, primary, tier, backups = "FIXED", None, None, []
            if worker.capability == "CHAT" and assigned in ours:
                mode, primary, tier = config.get("mode") or "TIER", config.get("primary_model"), config.get("tier")
                backups = [b for b in dict.fromkeys((config.get("fallback_model"),
                                                     *(config.get("secondary_models") or [])))
                           if b in ours and b != assigned]
                if mode != "FIXED":
                    primary, tier = None, tier or model_resolution.DEFAULT_TIER
            elif worker.legacy_stage and ai["stage_models"].get(worker.legacy_stage) not in (None, "", ai["model"]):
                stage_model = ai["stage_models"][worker.legacy_stage]
                primary = assigned = model_resolution.OPENROUTER_PREFIX + stage_model
                if primary not in known:
                    known.add(primary)
                    db.add(AIModel(user_id=user_id, litellm_model_name=primary, display_name=stage_model,
                                   provider=openrouter, underlying_model=stage_model, source="OPENROUTER",
                                   model_type="CUSTOM", **stamp))
            if primary or tier:
                imported.append({"path": f"workers.{worker.worker_type}.primary_model", "after": assigned})
            db.add(WorkerModelConfig(user_id=user_id, route=openrouter, worker_type=worker.worker_type,
                                     model_mode=mode, primary_model=primary, tier_name=tier,
                                     fallback_model=backups[0] if backups else None,
                                     secondary_models=backups[1:] or None,
                                     use_structured_output=worker.capability == "CHAT",
                                     enabled=not worker.optional, **stamp))
        db.flush()
        number = _next_version(db, user_id)
        summary = "OpenRouter setup created from the models your workers use there"
        db.add(AIConfigVersion(user_id=user_id, route=openrouter, version_number=number,
                               configuration_snapshot=draft_snapshot(db, user_id, openrouter), changed_by="system",
                               source="MIGRATION", change_summary=summary, changes=imported, created_at=utcnow()))
        audit(db, user_id, "SEED", source="MIGRATION", actor="system", version_number=number, changes=imported)
        db.flush()
        _take_openrouter_out(db, user_id)
        db.commit()
    except IntegrityError:  # another request seeded this route at the same time
        db.rollback()
        return False
    model_resolution.invalidate(user_id)
    return True


def _take_openrouter_out(db: Session, user_id: int) -> None:
    """Models only OpenRouter serves leave the LiteLLM setup, as a new version of it. A worker that was on one goes
    back to its default tier. Does not commit."""
    litellm = model_resolution.LITELLM
    gone, dropped = _foreign(db, user_id, litellm), []
    for tier in db.scalars(select(ModelTier).where(ModelTier.user_id == user_id, ModelTier.route == litellm)).all():
        if tier.litellm_model_name in gone:
            dropped.append(tier.litellm_model_name)
            tier.litellm_model_name = None
    for row in db.scalars(select(WorkerModelConfig).where(WorkerModelConfig.user_id == user_id,
                                                          WorkerModelConfig.route == litellm)).all():
        worker = WORKERS.get(row.worker_type)
        if row.primary_model in gone:
            dropped.append(row.primary_model)
            row.primary_model = None
            if row.model_mode == "FIXED" and worker is not None and not worker.optional:
                row.model_mode, row.tier_name = "TIER", row.tier_name or worker.default_tier
        backups = [b for b in (row.fallback_model, *(row.secondary_models or [])) if b]
        kept = [b for b in backups if b not in gone]
        if kept != backups:
            dropped += [b for b in backups if b in gone]
            row.fallback_model, row.secondary_models = (kept[0] if kept else None), kept[1:] or None
        if (row.escalation or {}).get("model") in gone:
            dropped.append(row.escalation["model"])
            row.escalation = None
    if not dropped:
        return
    db.flush()
    before, after = snapshot_of(active_version(db, user_id, litellm)), draft_snapshot(db, user_id, litellm)
    number = _next_version(db, user_id)
    db.add(AIConfigVersion(user_id=user_id, route=litellm, version_number=number, configuration_snapshot=after,
                           changed_by="system", source="MIGRATION", created_at=utcnow(),
                           changes=redact_value(diff(before, after)),
                           change_summary="OpenRouter models moved to the OpenRouter setup: "
                                          + ", ".join(sorted(set(dropped)))[:1900]))


def _seed_litellm(db: Session, user_id: int) -> bool:
    """The LiteLLM setup, once, from the account's existing settings.

    Nothing an install relies on is discarded: stage models saved in Settings and RANK_MODEL / TAILOR_MODEL /
    REVIEW_MODEL / FOLLOWUP_MODEL keep working in direct-provider mode exactly as before, and in LiteLLM gateway
    mode they become the matching workers' FIXED assignments. The result is recorded as version 1 (MIGRATION).
    """
    from app.services.ai_config import resolve as resolve_ai_config
    from app.services.user_settings import ai_overrides

    settings = get_settings()
    connection_for(db, user_id)  # commits on creation, so it must not happen halfway through the seed
    try:
        imported: list[dict[str, Any]] = []
        tiers = {}
        for name, description, env_name in DEFAULT_TIERS:
            model = (getattr(settings, env_name, None) or "").strip() or None
            tiers[name] = model
            if db.scalar(select(ModelTier.id).where(ModelTier.user_id == user_id, ModelTier.name == name,
                                                    ModelTier.route == model_resolution.LITELLM)) is None:
                db.add(ModelTier(user_id=user_id, name=name, description=description, litellm_model_name=model,
                                 enabled=True, created_at=utcnow(), updated_at=utcnow()))
            if model:
                imported.append({"path": f"tiers.{name}.model", "after": model, "from": env_name.upper()})
        overrides = ai_overrides(db, user_id)
        effective = resolve_ai_config(settings, overrides)
        gateway = effective["llm_provider"] == "litellm"
        saved_stages = overrides.get("stage_models") or {}
        env_stages = {"rank": settings.rank_model, "tailor": settings.tailor_model, "review": settings.review_model,
                      "followup": settings.followup_model}
        referenced = {m for m in tiers.values() if m}
        existing = set(db.scalars(select(WorkerModelConfig.worker_type)
                                  .where(WorkerModelConfig.user_id == user_id,
                                         WorkerModelConfig.route == model_resolution.LITELLM)).all())
        for worker in WORKERS.values():
            if worker.worker_type in existing:
                continue
            legacy = None
            if worker.legacy_stage:
                legacy = (saved_stages.get(worker.legacy_stage) or "").strip() or \
                         (env_stages.get(worker.legacy_stage) or "").strip() or None
            if legacy and gateway:
                mode, primary = "FIXED", legacy
                referenced.add(legacy)
                imported.append({"path": f"workers.{worker.worker_type}.primary_model", "after": legacy,
                                 "from": "saved stage model" if saved_stages.get(worker.legacy_stage)
                                 else f"{worker.legacy_stage.upper()}_MODEL"})
            else:
                mode, primary = worker.default_mode, None
            db.add(WorkerModelConfig(user_id=user_id, worker_type=worker.worker_type, model_mode=mode,
                                     primary_model=primary, tier_name=None if worker.optional else worker.default_tier,
                                     use_structured_output=worker.capability == "CHAT",
                                     enabled=not worker.optional, created_at=utcnow(), updated_at=utcnow()))
        known = set(db.scalars(select(AIModel.litellm_model_name).where(AIModel.user_id == user_id)).all())
        for name in sorted(referenced - known):
            db.add(AIModel(user_id=user_id, display_name=name, litellm_model_name=name, source="SEED",
                           model_type="CUSTOM", created_at=utcnow(), updated_at=utcnow()))
        db.flush()
        snapshot = draft_snapshot(db, user_id, model_resolution.LITELLM)
        number = _next_version(db, user_id)
        summary = "Initial AI model configuration" + (
            f" imported from existing settings: {', '.join(i['path'] + '=' + str(i['after']) for i in imported)}"
            if imported else " from defaults")
        db.add(AIConfigVersion(user_id=user_id, version_number=number, configuration_snapshot=snapshot,
                               changed_by="system", source="MIGRATION", change_summary=summary[:2000],
                               changes=imported, created_at=utcnow()))
        audit(db, user_id, "SEED", source="MIGRATION", actor="system", version_number=number, changes=imported)
        db.commit()
    except IntegrityError:  # another request seeded this account at the same time
        db.rollback()
        return False
    return True


# ───────────── snapshots ─────────────

def _effective(row: AIModel, name: str) -> Any:
    overrides = row.overrides or {}
    return overrides[name] if overrides.get(name) is not None else getattr(row, name)


# Engines that run on the person's own machine, and OpenAI-compatible routes that may point anywhere.
LOCAL_ENGINES = frozenset({"ollama", "ollama_chat", "lm_studio", "llamafile", "vllm"})
SELF_HOSTABLE_ROUTES = frozenset({"openai_like", "custom_openai", "hosted_vllm"})
# Ollama names its hosted models "<name>:cloud" or "<name>:<size>-cloud", even when the local daemon relays them.
_OLLAMA_CLOUD_NAME = re.compile(r"[:-]cloud(?:$|-)", re.IGNORECASE)


def model_hosting(row: AIModel) -> str | None:
    """Where one model runs: LOCAL, CLOUD, or None when that is not known. Derived for display, never stored; a model
    with no reported provider stays unknown."""
    provider = (row.provider or "").lower()
    if provider == "litellm":
        return None
    # The real model name, never the alias: a person can call any model "local-cloud". The suffix is Ollama's naming,
    # so it says nothing about another engine, but it does settle a model whose provider nobody reported.
    if (not provider or provider.startswith("ollama")) and _OLLAMA_CLOUD_NAME.search(row.underlying_model or ""):
        return "CLOUD"
    if not provider or provider in SELF_HOSTABLE_ROUTES:
        return None
    return "LOCAL" if provider in LOCAL_ENGINES else "CLOUD"


def model_snapshot(row: AIModel) -> dict[str, Any]:
    return {"display_name": row.display_name or row.litellm_model_name, "enabled": row.enabled,
            "connection_id": row.connection_id, "upstream_model": row.upstream_model,
            "model_type": row.model_type, "provider": row.provider, "underlying_model": row.underlying_model,
            **{name: _effective(row, name) for name in OVERRIDABLE},
            "max_context_window": row.max_context_window, "overrides": dict(row.overrides or {}),
            "fallback_models": list(row.fallback_models or []), "rest_seconds": row.rest_seconds}


def worker_snapshot(row: WorkerModelConfig) -> dict[str, Any]:
    return {"mode": row.model_mode, "primary_model": row.primary_model, "tier": row.tier_name,
            "fallback_model": row.fallback_model, "secondary_models": list(row.secondary_models or []),
            "temperature": row.temperature,
            "max_output_tokens": row.max_output_tokens, "context_window": row.context_window,
            "prompt_token_budget": row.prompt_token_budget,
            "reasoning_effort": row.reasoning_effort, "timeout_seconds": row.timeout_seconds,
            "retry_count": row.retry_count, "max_concurrency": row.max_concurrency,
            "use_structured_output": row.use_structured_output, "enabled": row.enabled,
            "escalation": row.escalation or None}


def routing_snapshot(row: AIRoutingConfig | None) -> dict[str, Any]:
    """Whether requests carry Job Hunt OS metadata (worker, workflow, retry), which LiteLLM can log."""
    return {"send_metadata": True if row is None else row.send_metadata}


def draft_snapshot(db: Session, user_id: int, route: str | None = None) -> dict[str, Any]:
    """The desired configuration of a route (by default the one in use), in the same shape a version stores. It holds
    that route's models only."""
    route = route or current_route(db, user_id)
    every = db.scalars(select(AIModel).where(AIModel.user_id == user_id, AIModel.removed_at.is_(None))
                        .order_by(AIModel.litellm_model_name)).all()
    elsewhere = _foreign(db, user_id, route)
    models = {m.litellm_model_name: model_snapshot(m) for m in every if m.litellm_model_name not in elsewhere}
    for entry in models.values():  # a model on both routes keeps its fallbacks of each apart
        entry["fallback_models"] = [m for m in entry["fallback_models"] if m not in elsewhere]
    tiers = db.scalars(select(ModelTier).where(ModelTier.user_id == user_id, ModelTier.route == route)
                       .order_by(ModelTier.name)).all()
    workers = db.scalars(select(WorkerModelConfig).where(WorkerModelConfig.user_id == user_id,
                                                         WorkerModelConfig.route == route)
                         .order_by(WorkerModelConfig.worker_type)).all()
    routing = db.scalar(select(AIRoutingConfig).where(AIRoutingConfig.user_id == user_id))
    return ai_snapshot.upgrade({
        "schema": ai_snapshot.SCHEMA,
        "route": route,
        "models": models,
        "tiers": {t.name: {"description": t.description, "model": t.litellm_model_name, "enabled": t.enabled}
                  for t in tiers},
        "workers": {w.worker_type: worker_snapshot(w) for w in workers},
        "routing": routing_snapshot(routing)})


def active_version(db: Session, user_id: int, route: str | None = None) -> AIConfigVersion | None:
    """The latest applied configuration of a route, by default the one in use."""
    route = route or current_route(db, user_id)
    return db.scalar(select(AIConfigVersion).where(AIConfigVersion.user_id == user_id, AIConfigVersion.route == route)
                     .order_by(AIConfigVersion.version_number.desc()).limit(1))


def snapshot_of(version: AIConfigVersion | None) -> dict[str, Any]:
    """A version's configuration in the current snapshot shape, whatever shape it was written in."""
    return {**ai_snapshot.upgrade(version.configuration_snapshot), "route": version.route} if version else {}


def _flatten(value: Any, prefix: tuple[str, ...] = ()) -> dict[tuple[str, ...], Any]:
    if isinstance(value, dict) and value and not (len(prefix) >= 3 and prefix[-1] in (
            "escalation", "overrides")):
        out: dict[tuple[str, ...], Any] = {}
        for key, item in value.items():
            out.update(_flatten(item, (*prefix, str(key))))
        return out
    return {prefix: value}


def _label(path: tuple[str, ...]) -> str:
    field = FIELD_LABELS.get(path[-1], path[-1].replace("_", " "))
    if path[0] == "workers" and len(path) >= 3:
        return f"{label(path[1])} · {field}"
    if path[0] == "tiers" and len(path) >= 3:
        return f"Tier {path[1]} · {field}"
    if path[0] == "models" and len(path) >= 3:
        return f"Model {path[1]} · {field}"
    if path[0] == "routing":
        return f"Requests · {field}"
    return " · ".join(path)


def diff(before: dict[str, Any], after: dict[str, Any]) -> list[dict[str, Any]]:
    """Every configured value that differs, plus each worker whose *effective* model changes as a result."""
    before, after = ai_snapshot.upgrade(before), ai_snapshot.upgrade(after)
    left, right = _flatten({k: v for k, v in (before or {}).items() if k not in ("schema", "route")}), \
        _flatten({k: v for k, v in (after or {}).items() if k not in ("schema", "route")})
    changes = []
    for path in sorted(set(left) | set(right)):
        if not path or left.get(path) == right.get(path):
            continue
        changes.append({"path": ".".join(path), "label": _label(path), "before": left.get(path),
                        "after": right.get(path),
                        "kind": "added" if path not in left else "removed" if path not in right else "changed"})
    for worker in sorted(set((before or {}).get("workers") or {}) | set((after or {}).get("workers") or {})):
        was = model_resolution.resolve_model(before or {}, worker)[0] if before else None
        now = model_resolution.resolve_model(after or {}, worker)[0]
        if was != now:
            changes.append({"path": f"effective.{worker}", "label": f"{label(worker)} · effective model",
                            "before": was, "after": now, "kind": "effective"})
    return changes


# ───────────── validation ─────────────

@dataclass
class LiveState:
    names: set[str] | None = None  # model names LiteLLM serves
    router_settings: dict[str, Any] | None = None
    error: str | None = None

    @property
    def known(self) -> bool:
        return self.names is not None


def load_live_from(url: str | None, key: str | None, user_id: int) -> LiveState:
    """What LiteLLM serves right now: model names, deployments and router settings. Never raises."""
    if not url:
        return LiveState(error="No LiteLLM base URL is configured")
    try:
        with LiteLLMAPI(url, key, user_id=user_id) as api:
            deployments = api.model_info()
            names = set(api.model_names()) | {d["model_name"] for d in deployments}
            try:
                router = api.router_settings()
            except LiteLLMError:
                router = None
        return LiveState(names=names, router_settings=router)
    except LiteLLMError as exc:
        return LiveState(error=str(exc))


# A model's issue paths end in one of these; the name before it may itself contain dots ("gpt-4.1").
MODEL_ISSUE_FIELD = re.compile(r"\.(fallback_models\.\d+|rest_seconds|model_type)$")


def _subject(path: str) -> str | None:
    """What an issue is about, named as the screens name it ("Ranker", "Tier FAST")."""
    head, _, rest = path.partition(".")
    if head == "workers" and rest:
        return label(rest.split(".", 1)[0])
    if head == "tiers" and rest:
        return f"Tier {rest.split('.', 1)[0]}"
    if head == "models" and rest:
        return f"Model {MODEL_ISSUE_FIELD.sub('', rest)}"
    if head == "connection":
        return "LiteLLM"
    return None


def _issue(path: str, message: str) -> dict[str, str]:
    issue = {"path": path, "message": message}
    if subject := _subject(path):
        issue["subject"] = subject
    return issue


def issue_text(issue: dict[str, str]) -> str:
    """An issue as one line, with what it is about in front unless the message already starts with it."""
    subject, message = issue.get("subject"), issue["message"]
    return message if not subject or message.startswith(subject) else f"{subject}: {message}"


def _in_range(value: Any, name: str) -> bool:
    low, high = LIMITS[name]
    return isinstance(value, (int, float)) and not isinstance(value, bool) and low <= value <= high


def _fallback_cycle(start: str, edges: dict[str, set[str]]) -> list[str] | None:
    """A fallback chain from `start` that returns to a model already in it."""
    stack = [(start, [start])]
    while stack:
        node, path = stack.pop()
        for nxt in edges.get(node, ()):
            if nxt in path:
                return [*path, nxt]
            if len(path) < 20:
                stack.append((nxt, [*path, nxt]))
    return None


def _router_fallback_edges(router_settings: dict[str, Any] | None) -> dict[str, set[str]]:
    edges: dict[str, set[str]] = {}
    for entry in (router_settings or {}).get("fallbacks") or []:
        if isinstance(entry, dict):
            for source, targets in entry.items():
                edges.setdefault(str(source), set()).update(str(t) for t in (targets or []))
    return edges


def _validate_embedder(base: str, config: dict[str, Any], model: str | None, models: dict[str, Any], check_model,
                       errors: list[dict[str, str]], warnings: list[dict[str, str]]) -> None:
    """An embedding worker: one FIXED embedding model of known vector size. Nothing else applies to it (no tiers,
    fallbacks or generation settings: a fallback of another size would make vectors that cannot be compared)."""
    if config.get("mode") != "FIXED":
        errors.append(_issue(f"{base}.mode", "An embedding worker uses one fixed model (FIXED mode)"))
        return
    if model is None:
        errors.append(_issue(f"{base}.primary_model", "Choose an embedding model, or switch the worker off"))
        return
    for name in ("fallback_model", "secondary_models", "escalation"):
        if config.get(name):
            errors.append(_issue(f"{base}.{name}", "An embedding worker has no fallback or escalation models: "
                                                   "vectors of another model cannot be compared"))
    entry = check_model(f"{base}.primary_model", model) or models.get(model) or {}
    if entry.get("connection_id") is not None:
        errors.append(_issue(f"{base}.primary_model", f"{model} is served by a saved connection; embeddings still go "
                                                      "through LiteLLM"))
    if entry and entry.get("model_type") != "EMBEDDING":
        errors.append(_issue(f"{base}.primary_model", f"{model} is not an embedding model (set its type to "
                                                      "EMBEDDING if it is one)"))
    elif not entry.get("embedding_dimensions"):
        errors.append(_issue(f"{base}.primary_model", f"The vector size of {model} is unknown: run model "
                             "discovery, test the model, or set its embedding dimensions"))


def _one_place(chains: dict[str, model_resolution.ResolvedWorker], errors: list[dict[str, str]]) -> None:
    """One setup, one place that serves it: LiteLLM, or one saved connection. Two never stand in for each other."""
    used = {base: worker.places() for base, worker in chains.items()}
    counts: dict[int | None, int] = {}
    for places in used.values():
        for place in places.values():
            counts[place] = counts.get(place, 0) + 1
    if len(counts) < 2:
        return
    home = max(counts, key=lambda place: (counts[place], place is None))
    for base, places in used.items():
        for name, place in places.items():
            if place != home:
                errors.append(_issue(f"{base}.primary_model", f"{name} is served by "
                                     f"{'LiteLLM' if place is None else 'a saved connection'}, but the rest of this "
                                     f"setup by {'LiteLLM' if home is None else 'another connection'}. Serve every "
                                     "model from one place"))


def validate(snapshot: dict[str, Any], *, live: LiveState | None = None, gateway: bool = True,
             connection_ready: bool = True, connections: set[int] | None = None,
             foreign: set[str] | None = None) -> dict[str, Any]:
    """Errors block an Apply; warnings are shown and allowed. Hard blocks only where correctness requires them.

    `connection_ready`: LiteLLM has an address. `connections`: the saved connections that can serve a model.
    `foreign`: catalog models of another route, which this setup may not name."""
    openrouter = snapshot.get("route") == model_resolution.OPENROUTER
    gateway = gateway and not openrouter
    foreign = foreign or set()
    connections = connections or set()
    errors: list[dict[str, str]] = []
    warnings: list[dict[str, str]] = []
    if gateway and not connection_ready and not connections:
        errors.append(_issue("connection", "LiteLLM gateway mode is on but no LiteLLM base URL is configured"))
    models = snapshot.get("models") or {}
    tiers = snapshot.get("tiers") or {}
    live = live or LiveState()

    def check_model(path: str, name: str | None, *, what: str = "model") -> dict[str, Any] | None:
        if not name:
            return None
        entry = models.get(name)
        if name in foreign or (openrouter and entry is None):
            errors.append(_issue(path, f"{what.capitalize()} {name} "
                                 + ("is not one of your OpenRouter models, and this route uses only those"
                                    if openrouter else "is an OpenRouter model LiteLLM does not serve; this route uses "
                                                       "only LiteLLM's models")))
            return None
        if openrouter:
            if not entry.get("enabled", True):
                errors.append(_issue(path, f"{what.capitalize()} {name} is disabled"))
            return entry
        served_by = (entry or {}).get("connection_id")
        if served_by is not None:
            if served_by not in connections:
                errors.append(_issue(path, f"The connection that served {name} was removed; choose another one"))
            if not entry.get("enabled", True):
                errors.append(_issue(path, f"{what.capitalize()} {name} is disabled"))
            return entry
        if gateway and not connection_ready and connections:  # an unused catalog model may stay unreachable
            (warnings if path.startswith("models.") else errors).append(_issue(
                path, f"{what.capitalize()} {name} goes to LiteLLM, which has no base URL; choose a connection for it"))
            return entry
        if entry is None:
            if live.known and name not in live.names:
                errors.append(_issue(path, f"{what.capitalize()} {name} does not exist in LiteLLM or the model "
                                           "registry"))
            elif not live.known:
                warnings.append(_issue(path, f"{what.capitalize()} {name} is not in the model registry; run model "
                                             "discovery"))
            return None
        if entry is not None and not entry.get("enabled", True):
            errors.append(_issue(path, f"{what.capitalize()} {name} is disabled"))
        if live.known and name not in live.names:
            errors.append(_issue(path, f"{what.capitalize()} {name} is not served by LiteLLM"))
        return entry

    def not_for_chat(path: str, entry: dict[str, Any] | None, name: str, worker_type: str) -> None:
        """A chat worker's fallback or secondary model must write text: failover sends it the same chat request."""
        if (entry or {}).get("model_type") == "EMBEDDING":
            errors.append(_issue(path, f"{name} is an embedding model; {label(worker_type)} needs a model that writes "
                                       "text"))

    for name, tier in tiers.items():
        if not TIER_NAME.match(name):
            errors.append(_issue(f"tiers.{name}", "Tier names are upper-case letters, digits and underscores"))
        if tier.get("enabled", True) and tier.get("model"):
            check_model(f"tiers.{name}.model", tier["model"])

    # A model's own fallbacks: usable models, never the model itself. Two models may name each other: a chain only
    # ever takes the primary model's own fallbacks (never a fallback's fallbacks), so it cannot loop.
    for name, entry in models.items():
        for index, target in enumerate(entry.get("fallback_models") or []):
            path = f"models.{name}.fallback_models.{index}"
            if target == name:
                errors.append(_issue(path, "A model cannot fall back to itself"))
            else:
                found = check_model(path, target, what="fallback model")
                if entry.get("model_type") != "EMBEDDING" and (found or {}).get("model_type") == "EMBEDDING":
                    errors.append(_issue(path, f"{target} is an embedding model; {name} writes text, so it cannot "
                                               "fall back to it"))
        rest = entry.get("rest_seconds")
        if rest is not None and not _in_range(rest, "rest_seconds"):
            low, high = LIMITS["rest_seconds"]
            errors.append(_issue(f"models.{name}.rest_seconds", f"Rest time must be between {low} and {high} seconds"))

    fallback_edges = _router_fallback_edges(live.router_settings)
    resolved: dict[str, str | None] = {}
    chains: dict[str, model_resolution.ResolvedWorker] = {}
    for worker_type, config in (snapshot.get("workers") or {}).items():
        base = f"workers.{worker_type}"
        worker = WORKERS.get(worker_type)
        if worker is None:
            warnings.append(_issue(base, f"{worker_type} is not a known worker"))
        mode = config.get("mode")
        if mode not in MODEL_MODES:
            errors.append(_issue(f"{base}.mode", f"Unknown model mode {mode}"))
            continue
        if not config.get("enabled", True):
            continue
        if mode == "FIXED" and not config.get("primary_model") and not openrouter:
            errors.append(_issue(f"{base}.primary_model", "FIXED mode needs a primary model"))
        if mode == "TIER" and config.get("tier") and config["tier"] not in tiers:
            errors.append(_issue(f"{base}.tier", f"Tier {config['tier']} does not exist"))
        model, _configured, note = model_resolution.resolve_model(snapshot, worker_type)
        resolved[worker_type] = model
        if worker is not None and worker.capability == "EMBEDDING":
            _validate_embedder(base, config, model, models, check_model, errors, warnings)
            continue
        if model is None and openrouter and not _configured:
            model = ""  # nobody assigned one: it follows the default model
        if model is None:
            (errors if gateway or openrouter else warnings).append(
                _issue(f"{base}.mode", f"{label(worker_type)} has no usable model ({note or 'nothing assigned'})"))
            continue
        entry = check_model(f"{base}.primary_model" if mode == "FIXED" else f"{base}.tier", model)
        chains[base] = model_resolution.resolve(snapshot, worker_type)
        caps = entry or {}
        if caps.get("model_type") == "EMBEDDING":
            errors.append(_issue(f"{base}.primary_model" if mode == "FIXED" else f"{base}.tier",
                                 f"{model} is an embedding model; {label(worker_type)} needs a model that writes text"))
        fallback = config.get("fallback_model")
        if fallback:
            if fallback == model:
                errors.append(_issue(f"{base}.fallback_model", f"The fallback model cannot be the primary model "
                                                                  f"({model})"))
            else:
                not_for_chat(f"{base}.fallback_model", check_model(f"{base}.fallback_model", fallback,
                                                                   what="fallback model"), fallback, worker_type)
                cycle = _fallback_cycle(model, {**fallback_edges, model: {*fallback_edges.get(model, set()), fallback}})
                if cycle:
                    errors.append(_issue(f"{base}.fallback_model", "Circular fallback: " + " → ".join(cycle)))
        seen = {model, fallback}
        for index, extra in enumerate(config.get("secondary_models") or []):
            path = f"{base}.secondary_models.{index}"
            if extra in seen:
                errors.append(_issue(path, "A model can appear only once in the primary, fallback and secondary models"))
                continue
            seen.add(extra)
            not_for_chat(path, check_model(path, extra, what="secondary model"), extra, worker_type)
        for name in ("temperature", "max_output_tokens", "context_window", "prompt_token_budget", "timeout_seconds",
                     "retry_count", "max_concurrency"):
            value = config.get(name)
            if value is not None and not _in_range(value, name):
                low, high = LIMITS[name]
                errors.append(_issue(f"{base}.{name}", f"{FIELD_LABELS[name].capitalize()} must be between {low} "
                                                       f"and {high}"))
        if config.get("context_window") and caps.get("context_window") and \
                config["context_window"] > caps["context_window"]:
            errors.append(_issue(f"{base}.context_window", f"{config['context_window']} tokens exceeds the "
                                 f"{caps['context_window']}-token context {model} runs with"))
        if config.get("prompt_token_budget") and worker_type not in TRIMMED_WORKERS:
            warnings.append(_issue(f"{base}.prompt_token_budget", f"{label(worker_type)} does not trim its prompt "
                                   "yet, so a prompt token budget has no effect"))
        window = config.get("context_window") or caps.get("context_window")
        if config.get("prompt_token_budget") and window and config["prompt_token_budget"] >= window:
            warnings.append(_issue(f"{base}.prompt_token_budget", f"A {config['prompt_token_budget']}-token prompt "
                                   f"budget is no smaller than the {window}-token context, so it never trims"))
        if config.get("max_output_tokens") and caps.get("max_output_tokens") and \
                config["max_output_tokens"] > caps["max_output_tokens"]:
            errors.append(_issue(f"{base}.max_output_tokens", f"{model} produces at most "
                                 f"{caps['max_output_tokens']} output tokens"))
        effort = config.get("reasoning_effort")
        if effort is not None:
            if effort not in REASONING_EFFORTS:
                errors.append(_issue(f"{base}.reasoning_effort", "Reasoning effort is low, medium or high"))
            elif caps.get("supports_reasoning") is False:
                errors.append(_issue(f"{base}.reasoning_effort", f"{model} does not support reasoning effort"))
            elif caps.get("supports_reasoning") is None:
                warnings.append(_issue(f"{base}.reasoning_effort", f"It is not known whether {model} supports "
                                       "reasoning effort, so it will not be sent until discovery confirms it"))
        if worker and worker.structured_output_required and model:
            if not config.get("use_structured_output", True):
                warnings.append(_issue(f"{base}.use_structured_output", f"{label(worker_type)} parses typed JSON; "
                                       "turning structured output off makes schema failures more likely"))
            if caps.get("supports_structured_output") is False:
                errors.append(_issue(f"{base}.primary_model", f"{model} cannot return structured output, which "
                                     f"{label(worker_type)} requires"))
            elif caps.get("supports_structured_output") is None:
                warnings.append(_issue(f"{base}.primary_model", f"Structured Output Required: it is unknown "
                                       f"whether {model} returns JSON reliably"))
        if worker and caps.get("context_window") and caps["context_window"] < worker.min_context_tokens:
            warnings.append(_issue(f"{base}.primary_model", f"This model may not satisfy {label(worker_type)} "
                                   f"requirements: {caps['context_window']}-token context, "
                                   f"{worker.min_context_tokens} recommended"))
        policy = config.get("escalation") or {}
        if policy:
            unknown = set(policy.get("conditions") or ()) - set(ESCALATION_CONDITIONS)
            if unknown:
                errors.append(_issue(f"{base}.escalation", f"Unknown escalation condition(s): {', '.join(unknown)}"))
            target = policy.get("model") or (model_resolution.tier_model(snapshot, policy.get("tier"))[0]
                                             if policy.get("tier") else None)
            if policy.get("conditions") and not target:
                errors.append(_issue(f"{base}.escalation", "Escalation needs a model or a mapped tier"))
            elif target and target == model:
                errors.append(_issue(f"{base}.escalation", "Escalating to the same model cannot improve an answer"))
            elif target:
                check_model(f"{base}.escalation", target, what="escalation model")
            threshold = policy.get("confidence_threshold")
            if threshold is not None and not (isinstance(threshold, (int, float)) and 0 <= threshold <= 1):
                errors.append(_issue(f"{base}.escalation", "The confidence threshold is between 0 and 1"))
            if "LOW_CONFIDENCE" in (policy.get("conditions") or ()) and threshold is None:
                errors.append(_issue(f"{base}.escalation", "LOW_CONFIDENCE needs a confidence threshold"))

    _one_place(chains, errors)
    if resolved.get("REVIEWER") and resolved.get("REVIEWER") == resolved.get("TAILOR"):
        warnings.append(_issue("workers.REVIEWER", "Reviewer and Tailor use the same model; a different model "
                               "family gives a more independent review (optional)"))

    for name, entry in models.items():
        if entry.get("model_type") not in MODEL_TYPES:
            errors.append(_issue(f"models.{name}.model_type", "Unknown model type"))
    return {"errors": errors, "warnings": warnings, "live_checked": live.known, "live_error": live.error}


# ───────────── editing the draft ─────────────

def _bump(db: Session, user_id: int, expected_revision: int | None) -> LiteLLMConnection:
    conn = _locked_connection(db, user_id)
    if expected_revision is not None and conn.draft_revision != expected_revision:
        db.rollback()
        raise ConfigConflict("Someone else changed the AI configuration since you loaded it. Reload and try again.",
                             draft_revision=conn.draft_revision)
    conn.draft_revision += 1
    conn.updated_at = utcnow()
    return conn


def _clean_model_name(value: Any, field: str) -> str | None:
    if value in (None, ""):
        return None
    clean = str(value).strip()
    if not MODEL_NAME.match(clean):
        raise AIConfigError(f"{field}: {clean!r} is not a valid LiteLLM model name")
    return clean


def _number(value: Any, name: str, kind: type) -> Any:
    if value in (None, ""):
        return None
    try:
        number = kind(value)
    except (TypeError, ValueError) as exc:
        raise AIConfigError(f"{FIELD_LABELS.get(name, name)} must be a number") from exc
    low, high = LIMITS[name]
    if not low <= number <= high:
        raise AIConfigError(f"{FIELD_LABELS.get(name, name).capitalize()} must be between {low} and {high}")
    return number


def clean_escalation(value: Any) -> dict[str, Any] | None:
    if not value:
        return None
    if not isinstance(value, dict):
        raise AIConfigError("escalation must be an object")
    conditions = [str(c).upper() for c in value.get("conditions") or []]
    unknown = set(conditions) - set(ESCALATION_CONDITIONS)
    if unknown:
        raise AIConfigError(f"Unknown escalation condition(s): {', '.join(sorted(unknown))}")
    threshold = value.get("confidence_threshold")
    if threshold not in (None, ""):
        try:
            threshold = float(threshold)
        except (TypeError, ValueError) as exc:
            raise AIConfigError("The confidence threshold must be a number between 0 and 1") from exc
        if not 0 <= threshold <= 1:
            raise AIConfigError("The confidence threshold must be between 0 and 1")
    else:
        threshold = None
    tier = (str(value.get("tier") or "").strip().upper() or None)
    policy = {"model": _clean_model_name(value.get("model"), "escalation model"), "tier": tier,
              "conditions": conditions, "confidence_threshold": threshold}
    return policy if conditions else None


def update_worker(db: Session, user_id: int, worker_type: str, changes: dict[str, Any],
                  expected_revision: int | None = None) -> dict[str, Any]:
    ensure_seeded(db, user_id)
    if worker_type not in WORKERS:
        raise NotFound(f"Unknown worker {worker_type}")
    route = current_route(db, user_id)
    conn = _bump(db, user_id, expected_revision)
    row = db.scalar(select(WorkerModelConfig).where(WorkerModelConfig.user_id == user_id,
                                                    WorkerModelConfig.route == route,
                                                    WorkerModelConfig.worker_type == worker_type))
    if row is None:
        worker = WORKERS[worker_type]
        unassigned = worker.optional or route == model_resolution.OPENROUTER
        row = WorkerModelConfig(user_id=user_id, route=route, worker_type=worker_type,
                                model_mode="FIXED" if unassigned else worker.default_mode,
                                tier_name=None if unassigned else worker.default_tier,
                                use_structured_output=worker.capability == "CHAT",
                                created_at=utcnow(), updated_at=utcnow())
        db.add(row)
    for name, value in changes.items():
        if name not in WORKER_FIELDS:
            raise AIConfigError(f"Unknown worker setting {name}")
        if name == "model_mode":
            if value not in MODEL_MODES:
                raise AIConfigError(f"Model mode is one of {', '.join(MODEL_MODES)}")
        elif name in ("primary_model", "fallback_model"):
            value = _clean_model_name(value, FIELD_LABELS.get(name, name))
        elif name == "secondary_models":
            if value in (None, ""):
                value = None
            elif isinstance(value, (list, tuple)) and len(value) <= 8:
                value = [m for m in (_clean_model_name(v, "Secondary model") for v in value) if m] or None
            else:
                raise AIConfigError("Secondary models: a list of up to 8 model names")
        elif name == "tier_name":
            value = (str(value).strip().upper() or None) if value not in (None, "") else None
        elif name == "temperature":
            value = _number(value, name, float)
        elif name in ("max_output_tokens", "context_window", "prompt_token_budget", "timeout_seconds", "retry_count",
                      "max_concurrency"):
            value = _number(value, name, int)
        elif name == "reasoning_effort":
            value = (str(value).lower() or None) if value not in (None, "") else None
            if value is not None and value not in REASONING_EFFORTS:
                raise AIConfigError("Reasoning effort is low, medium or high")
        elif name in ("use_structured_output", "enabled"):
            value = bool(value)
        elif name == "escalation":
            value = clean_escalation(value)
        setattr(row, name, value)
    row.updated_at = utcnow()
    db.commit()
    return {"worker": worker_snapshot(row), "draft_revision": conn.draft_revision}


def upsert_tier(db: Session, user_id: int, name: str, changes: dict[str, Any],
                expected_revision: int | None = None) -> dict[str, Any]:
    ensure_seeded(db, user_id)
    name = (name or "").strip().upper()
    if not TIER_NAME.match(name):
        raise AIConfigError("Tier names are upper-case letters, digits and underscores (e.g. FAST)")
    conn = _bump(db, user_id, expected_revision)
    route = current_route(db, user_id)
    row = db.scalar(select(ModelTier).where(ModelTier.user_id == user_id, ModelTier.route == route,
                                            ModelTier.name == name))
    if row is None:
        row = ModelTier(user_id=user_id, route=route, name=name, description="", enabled=True, created_at=utcnow(),
                        updated_at=utcnow())
        db.add(row)
    if "litellm_model_name" in changes:
        row.litellm_model_name = _clean_model_name(changes["litellm_model_name"], f"tier {name}")
    if "description" in changes:
        row.description = str(changes["description"] or "")[:300]
    if "enabled" in changes:
        row.enabled = bool(changes["enabled"])
    row.updated_at = utcnow()
    db.commit()
    return {"tier": {"name": row.name, "description": row.description, "model": row.litellm_model_name,
                     "enabled": row.enabled}, "draft_revision": conn.draft_revision}


def update_model(db: Session, user_id: int, name: str, changes: dict[str, Any],
                 expected_revision: int | None = None) -> dict[str, Any]:
    ensure_seeded(db, user_id)
    row = db.scalar(select(AIModel).where(AIModel.user_id == user_id, AIModel.litellm_model_name == name))
    if row is None:
        raise NotFound(f"Model {name} is not in the registry")
    conn = _bump(db, user_id, expected_revision)
    dropped: list[str] = []
    for key, value in changes.items():
        if key == "display_name":
            row.display_name = str(value or name)[:200]
        elif key == "enabled":
            if row.enabled and not value:
                dropped = drop_backup_uses(db, user_id, name)
                audit(db, user_id, "DISABLE", actor=_actor(db, user_id),
                      changes=[{"model": name, "dropped_from": dropped}])
            row.enabled = bool(value)
        elif key == "model_type":
            if value not in MODEL_TYPES:
                raise AIConfigError(f"Model type is one of {', '.join(MODEL_TYPES)}")
            row.model_type = value
        elif key == "overrides":
            if not isinstance(value, dict) or set(value) - set(OVERRIDABLE):
                raise AIConfigError(f"Overrides may set {', '.join(OVERRIDABLE)}")
            clean = {}
            for k, v in value.items():
                if v in (None, ""):
                    continue
                clean[k] = bool(v) if k in CAPABILITIES else _number(v, k, int)
            row.overrides = clean or None
        elif key == "fallback_models":
            elsewhere = _foreign(db, user_id, current_route(db, user_id))
            others = [m for m in row.fallback_models or [] if m in elsewhere]  # its fallbacks on the other route
            if value in (None, ""):
                row.fallback_models = others or None
                continue
            if not isinstance(value, (list, tuple)) or len(value) > MAX_MODEL_FALLBACKS:
                raise AIConfigError(f"Fallback models: a list of up to {MAX_MODEL_FALLBACKS} model names")
            names = [m for m in (_clean_model_name(v, "Fallback model") for v in value) if m]
            if name in names:
                raise AIConfigError("A model cannot fall back to itself")
            if elsewhere.intersection(names):
                raise AIConfigError(f"{', '.join(sorted(elsewhere.intersection(names)))}: not on the route in use, so "
                                    "it cannot be a fallback here")
            row.fallback_models = [*dict.fromkeys(names), *others] or None
        elif key == "rest_seconds":
            row.rest_seconds = None if value in (None, "") else _number(value, "rest_seconds", int)
        else:
            raise AIConfigError(f"Unknown model setting {key}")
    row.updated_at = utcnow()
    db.commit()
    return {"model": model_snapshot(row), "draft_revision": conn.draft_revision, "dropped": dropped}


def drop_backup_uses(db: Session, user_id: int, name: str) -> list[str]:
    """Stop using a model as a backup: it leaves every worker's backups (the next one moving up, order kept) and
    every other model's own fallbacks. Edits the draft only (the caller commits; the apply versions it). A main
    model, a tier and escalation are left alone. Returns what changed, worded like
    `model_references`."""
    out: list[str] = []
    route = current_route(db, user_id)
    workers = db.scalars(select(WorkerModelConfig).where(WorkerModelConfig.user_id == user_id,
                                                         WorkerModelConfig.route == route)).all()
    for row in sorted(workers, key=lambda w: w.worker_type):
        if row.worker_type in ai_snapshot.RETIRED_WORKERS:
            continue
        backups = [b for b in (row.fallback_model, *(row.secondary_models or [])) if b]
        if name not in backups:
            continue
        out += [f"{label(row.worker_type)} (backup {i})" for i, b in enumerate(backups, 1) if b == name]
        rest = [b for b in backups if b != name]
        row.fallback_model = rest[0] if rest else None
        row.secondary_models = rest[1:] or None
        row.updated_at = utcnow()
    models = db.scalars(select(AIModel).where(AIModel.user_id == user_id, AIModel.litellm_model_name != name)).all()
    for row in sorted(models, key=lambda m: m.litellm_model_name):
        if name in (row.fallback_models or []):
            row.fallback_models = [m for m in row.fallback_models if m != name] or None
            row.updated_at = utcnow()
            out.append(f"{row.litellm_model_name}'s fallbacks")
    return out


def model_references(snapshot: dict[str, Any], name: str) -> list[str]:
    """Every place a configuration still uses a model, in words a person can act on. Empty: nothing uses it."""
    out: list[str] = []
    for worker_type, config in sorted((snapshot.get("workers") or {}).items()):
        who = label(worker_type)
        if config.get("mode") == "FIXED" and config.get("primary_model") == name:
            out.append(f"{who} (its model)")
        backups = [config.get("fallback_model"), *(config.get("secondary_models") or [])]
        out += [f"{who} (backup {i})" for i, b in enumerate(backups, 1) if b == name]
        if (config.get("escalation") or {}).get("model") == name:
            out.append(f"{who} (quality escalation)")
    out += [f"tier {tier}" for tier, entry in sorted((snapshot.get("tiers") or {}).items()) if entry.get("model") == name]
    out += [f"{other}'s fallbacks" for other, entry in sorted((snapshot.get("models") or {}).items())
            if other != name and name in (entry.get("fallback_models") or [])]
    return out


def remove_model(db: Session, user_id: int, name: str, expected_revision: int | None = None) -> dict[str, Any]:
    """Remove a model from Job Hunt OS: it leaves the configuration and every picker, and a sync leaves it removed.
    It stays in LiteLLM. Refused while anything still uses it. Commits."""
    from app.models import ModelRouteState

    ensure_seeded(db, user_id)
    row = db.scalar(select(AIModel).where(AIModel.user_id == user_id, AIModel.litellm_model_name == name,
                                          AIModel.removed_at.is_(None)))
    if row is None:
        raise NotFound(f"{name} is not in the model registry")
    conn = _bump(db, user_id, expected_revision)
    dropped = drop_backup_uses(db, user_id, name)
    db.flush()
    route = current_route(db, user_id)
    references = model_references(draft_snapshot(db, user_id, route), name)
    for other in model_resolution.ROUTES:  # a model both routes serve
        if other != route:
            references += [f"{use} in the other route's setup"
                           for use in model_references(draft_snapshot(db, user_id, other), name)
                           if not use.endswith("'s fallbacks")]
    if references:
        db.rollback()  # a refused removal keeps its backups too
        raise ConfigConflict(f"{name} is still used by: {', '.join(references)}. Change those first.",
                             references=references)
    row.removed_at, row.enabled, row.updated_at = utcnow(), False, utcnow()
    db.execute(delete(ModelRouteState).where(ModelRouteState.user_id == user_id, ModelRouteState.model == name))
    audit(db, user_id, "REMOVE", actor=_actor(db, user_id), changes=[{"model": name, "dropped_from": dropped}])
    db.commit()
    return {"removed": name, "draft_revision": conn.draft_revision, "dropped": dropped}


def restore_model(db: Session, user_id: int, name: str, expected_revision: int | None = None) -> dict[str, Any]:
    """Bring a removed model back, enabled."""
    row = db.scalar(select(AIModel).where(AIModel.user_id == user_id, AIModel.litellm_model_name == name,
                                          AIModel.removed_at.is_not(None)))
    if row is None:
        raise NotFound(f"{name} is not a removed model")
    conn = _bump(db, user_id, expected_revision)
    row.removed_at, row.enabled, row.updated_at = None, True, utcnow()
    audit(db, user_id, "RESTORE", actor=_actor(db, user_id), changes=[{"model": name}])
    db.commit()
    return {"restored": name, "draft_revision": conn.draft_revision}


def write_snapshot_to_draft(db: Session, user_id: int, snapshot: dict[str, Any]) -> None:
    """Make a stored snapshot the draft again (roll back). Discovered facts about models are left as they are."""
    snapshot = ai_snapshot.upgrade(snapshot)
    route = snapshot.get("route") or current_route(db, user_id)
    elsewhere = _foreign(db, user_id, route)
    _bump(db, user_id, None)
    workers = {w.worker_type: w for w in db.scalars(select(WorkerModelConfig)
                                                    .where(WorkerModelConfig.user_id == user_id,
                                                           WorkerModelConfig.route == route)).all()}
    for worker_type, config in (snapshot.get("workers") or {}).items():
        row = workers.get(worker_type) or WorkerModelConfig(user_id=user_id, route=route,
                                                            worker_type=worker_type, created_at=utcnow())
        row.model_mode, row.primary_model, row.tier_name = config.get("mode") or "TIER", config.get("primary_model"), \
            config.get("tier")
        for name in ("fallback_model", "secondary_models", "temperature", "max_output_tokens", "context_window",
                     "prompt_token_budget", "reasoning_effort", "timeout_seconds", "retry_count", "max_concurrency",
                     "escalation"):
            setattr(row, name, config.get(name))
        row.use_structured_output = config.get("use_structured_output", True)
        row.enabled = config.get("enabled", True)
        row.updated_at = utcnow()
        db.add(row)
    tiers = {t.name: t for t in db.scalars(select(ModelTier).where(ModelTier.user_id == user_id,
                                                                       ModelTier.route == route)).all()}
    wanted = snapshot.get("tiers") or {}
    for name, row in tiers.items():
        if name not in wanted:
            db.delete(row)
    for name, tier in wanted.items():
        row = tiers.get(name) or ModelTier(user_id=user_id, route=route, name=name, created_at=utcnow())
        row.description, row.litellm_model_name, row.enabled = tier.get("description") or "", tier.get("model"), \
            tier.get("enabled", True)
        row.updated_at = utcnow()
        db.add(row)
    routing = db.scalar(select(AIRoutingConfig).where(AIRoutingConfig.user_id == user_id)) or \
        AIRoutingConfig(user_id=user_id, created_at=utcnow())
    routing.send_metadata = (snapshot.get("routing") or {}).get("send_metadata", True)
    routing.updated_at = utcnow()
    db.add(routing)
    models = {m.litellm_model_name: m for m in db.scalars(select(AIModel).where(AIModel.user_id == user_id)).all()}
    wanted_models = snapshot.get("models") or {}
    # Removed connections included: their rows stay, and validation then says the connection is gone.
    saved = set(db.scalars(select(AIConnection.id).where(AIConnection.user_id == user_id)).all())
    for name, entry in wanted_models.items():
        row = models.get(name) or AIModel(user_id=user_id, litellm_model_name=name, source="USER",
                                          created_at=utcnow())
        row.display_name = entry.get("display_name") or name
        row.enabled = entry.get("enabled", True)
        target = (entry.get("connection_id") if entry.get("connection_id") in saved else None,
                  entry.get("upstream_model") if entry.get("connection_id") in saved else None)
        moved = row.id is not None and target != (row.connection_id, row.upstream_model)
        row.connection_id, row.upstream_model = target
        row.model_type = entry.get("model_type") or "CUSTOM"
        row.overrides = entry.get("overrides") or None
        row.removed_at = None  # rolling back to a version that had it brings it back
        others = [m for m in row.fallback_models or [] if m in elsewhere]
        row.fallback_models = [*(entry.get("fallback_models") or []), *others] or None
        row.rest_seconds = entry.get("rest_seconds")
        if row.id is None or moved:  # served from elsewhere again: what was known about it there comes back too
            for key in ("provider", "underlying_model", "max_context_window", *OVERRIDABLE):
                if moved or entry.get(key) is not None:
                    setattr(row, key, entry.get(key))
        if moved:
            row.health_status, row.health_error, row.health_checked_at = "UNKNOWN", None, None
        row.updated_at = utcnow()
        db.add(row)
    db.flush()


# ───────────── preview, apply, roll back ─────────────

@dataclass
class _Checked:
    """A validated draft: what was checked, and against which revision and version."""

    draft: dict[str, Any]
    changes: list[dict[str, Any]]
    report: dict[str, Any]
    revision: int
    version: int
    route: str


def _check(db: Session, user_id: int, live: LiveState | None) -> _Checked:
    """Read the draft, then validate it against the models LiteLLM serves with no database transaction open.

    SQLite has one writer, and telemetry for the LiteLLM calls made here is written from its own session, so no
    transaction (and certainly no row lock) may be held across network I/O.
    """
    route = current_route(db, user_id)
    ensure_seeded(db, user_id, route)
    conn = connection_for(db, user_id)
    active = active_version(db, user_id, route)
    draft, before = draft_snapshot(db, user_id, route), snapshot_of(active)
    revision, version = conn.draft_revision, active.version_number if active else 0
    gateway, url, key = gateway_status(db, user_id)["gateway_enabled"], base_url(conn), api_key(db, conn)
    connections, foreign = connection_ids(db, user_id), _foreign(db, user_id, route)
    db.commit()  # end the read transaction before talking to LiteLLM
    if route == model_resolution.OPENROUTER:
        live = LiveState()  # nothing of LiteLLM's applies here
    live = live or load_live_from(url, key, user_id)
    report = validate(draft, live=live, gateway=gateway, connection_ready=bool(url),
                      connections=connections, foreign=foreign)
    return _Checked(draft, diff(before, draft), report, revision, version, route)


def preview(db: Session, user_id: int, live: LiveState | None = None) -> dict[str, Any]:
    checked = _check(db, user_id, live)
    return {"base_version": checked.version, "draft_revision": checked.revision, "changes": checked.changes,
            "validation": checked.report, "can_apply": not checked.report["errors"]}


def apply(db: Session, user_id: int, *, actor: str | None = None, source: str = "USER",
          expected_revision: int | None = None, expected_version: int | None = None,
          restored_from: int | None = None, summary: str | None = None, live: LiveState | None = None) -> dict[str, Any]:
    """Validate the draft and make it the active configuration. See the module doc."""
    actor = actor or _actor(db, user_id)
    action = "ROLLBACK" if restored_from else "APPLY"
    checked = _check(db, user_id, live)
    if expected_version is not None and expected_version != checked.version:
        raise ConfigConflict(f"The active configuration is now v{checked.version}; preview again before applying",
                             active_version=checked.version)
    if expected_revision is not None and expected_revision != checked.revision:
        raise ConfigConflict("The configuration was edited after it was previewed; preview again",
                             draft_revision=checked.revision)
    if not checked.changes:
        return {"status": "UNCHANGED", "version": checked.version,
                "message": "Nothing changed since the active version"}
    if checked.report["errors"]:
        audit(db, user_id, action, result="REJECTED", source=source, actor=actor, changes=checked.changes,
              error="; ".join(issue_text(e) for e in checked.report["errors"])[:1000])
        db.commit()
        raise ValidationFailed("The configuration is not valid", validation=checked.report)

    # The connection row is the account's lock: nothing may have moved while the draft was being validated.
    conn = _locked_connection(db, user_id)
    current = active_version(db, user_id, checked.route)
    if conn.draft_revision != checked.revision or (current.version_number if current else 0) != checked.version:
        db.rollback()
        raise ConfigConflict("The configuration changed while it was being validated; preview again")
    number = _next_version(db, user_id)
    text = summary or (f"Restored v{restored_from}" if restored_from else _summary(checked.changes))
    db.add(AIConfigVersion(user_id=user_id, route=checked.route, version_number=number,
                           configuration_snapshot=checked.draft,
                           changed_by=actor[:320], source=source, change_summary=text[:2000],
                           changes=redact_value(checked.changes), restored_from_version=restored_from,
                           created_at=utcnow()))
    audit(db, user_id, action, source=source, actor=actor, version_number=number, changes=checked.changes)
    moved = _moved_models(snapshot_of(current), checked.draft)
    for name in moved:
        model_health.forget(db, user_id, name)
    db.commit()
    model_resolution.invalidate(user_id)
    if moved:
        model_health.forgotten(user_id)
    return {"status": "APPLIED", "version": number, "draft_revision": checked.revision,
            "warnings": checked.report["warnings"], "changes": checked.changes}


def _moved_models(before: dict[str, Any], after: dict[str, Any]) -> list[str]:
    """Models served from somewhere else than before: their health so far says nothing about the new place."""
    was = before.get("models") or {}
    return [name for name, entry in (after.get("models") or {}).items() if name in was and any(
        entry.get(key) != was[name].get(key) for key in ("connection_id", "upstream_model"))]


def _summary(changes: list[dict[str, Any]]) -> str:
    effective = [c for c in changes if c["kind"] == "effective"]
    shown = effective or changes
    text = "; ".join(f"{c['label']}: {c['before']} → {c['after']}" for c in shown[:6])
    return text + (f" (+{len(shown) - 6} more)" if len(shown) > 6 else "")


def restore(db: Session, user_id: int, version_id: int, *, actor: str | None = None,
            expected_version: int | None = None) -> dict[str, Any]:
    """Roll back to an older version by applying its snapshot as a new version. The draft is kept if it fails."""
    target = db.scalar(select(AIConfigVersion).where(AIConfigVersion.user_id == user_id,
                                                     AIConfigVersion.id == version_id))
    if target is None:
        raise NotFound("That configuration version does not exist")
    if target.route != current_route(db, user_id):
        raise AIConfigError(f"v{target.version_number} belongs to your other route. Switch route first to restore it.")
    saved = draft_snapshot(db, user_id)
    write_snapshot_to_draft(db, user_id, snapshot_of(target))
    db.commit()
    try:
        return apply(db, user_id, actor=actor, expected_version=expected_version,
                     restored_from=target.version_number, summary=f"Restored v{target.version_number}")
    except AIConfigError:
        db.rollback()
        write_snapshot_to_draft(db, user_id, saved)
        db.commit()
        raise


def discard_draft(db: Session, user_id: int) -> dict[str, Any]:
    """Throw away edits that were never applied: the draft becomes the active version again. Creates no version.

    The settings screen saves by applying straight away; when that apply is refused, this puts
    the draft back so a refused edit is never left waiting. Commits."""
    ensure_seeded(db, user_id)
    active = active_version(db, user_id)
    if active is None:
        raise NotFound("There is no applied configuration to go back to")
    snapshot = snapshot_of(active)
    write_snapshot_to_draft(db, user_id, snapshot)
    _unrestore(db, user_id, snapshot, active.created_at)
    db.commit()
    return {"status": "DISCARDED", "active_version": active.version_number,
            "draft_revision": connection_for(db, user_id).draft_revision}


def _unrestore(db: Session, user_id: int, snapshot: dict[str, Any], since: datetime | None) -> None:
    """A model restored after the active version and absent from it is removed again: Undo puts a refused Restore back."""
    restored = {(c or {}).get("model") for r in db.scalars(select(AIConfigAuditEntry).where(
        AIConfigAuditEntry.user_id == user_id, AIConfigAuditEntry.action == "RESTORE",
        *([AIConfigAuditEntry.created_at >= since] if since else []))).all() for c in (r.changes or [])}
    wanted = snapshot.get("models") or {}
    for row in db.scalars(select(AIModel).where(AIModel.user_id == user_id, AIModel.removed_at.is_(None))).all():
        if row.litellm_model_name in restored and row.litellm_model_name not in wanted:
            row.removed_at, row.enabled, row.updated_at = utcnow(), False, utcnow()


# ───────────── reading it all back ─────────────

def version_dict(row: AIConfigVersion, include_snapshot: bool = False) -> dict[str, Any]:
    out = {"id": row.id, "version": row.version_number, "changed_by": row.changed_by, "source": row.source,
           "summary": row.change_summary, "changes": row.changes or [], "sync_result": row.sync_result,
           "restored_from_version": row.restored_from_version, "created_at": _iso(row.created_at)}
    if include_snapshot:
        out["snapshot"] = row.configuration_snapshot
    return out


def versions(db: Session, user_id: int, limit: int = 50) -> list[dict[str, Any]]:
    ensure_seeded(db, user_id)
    rows = db.scalars(select(AIConfigVersion).where(AIConfigVersion.user_id == user_id,
                                                    AIConfigVersion.route == current_route(db, user_id))
                      .order_by(AIConfigVersion.version_number.desc()).limit(limit)).all()
    return [version_dict(r) for r in rows]


def usage_by_model(db: Session, user_id: int, snapshot: dict[str, Any]) -> dict[str, list[str]]:
    """Which workers use each model under a configuration (primary, fallback, escalation)."""
    out: dict[str, list[str]] = {}
    for worker_type, config in (snapshot.get("workers") or {}).items():
        names = {model_resolution.resolve_model(snapshot, worker_type)[0], config.get("fallback_model"),
                 *(config.get("secondary_models") or ()),
                 model_resolution.escalation_model(snapshot, config.get("escalation"))}
        for name in names - {None}:
            out.setdefault(name, []).append(worker_type)
    return out


def overview(db: Session, user_id: int) -> dict[str, Any]:
    """Everything AI Orchestration → Models shows, in one response. Makes no LiteLLM call."""
    ensure_seeded(db, user_id)
    conn = connection_for(db, user_id)
    active = active_version(db, user_id)
    draft = draft_snapshot(db, user_id)
    route = draft["route"]
    every = [m for m in db.scalars(select(AIModel).where(AIModel.user_id == user_id)
                                   .order_by(AIModel.litellm_model_name)).all() if _served(m, route)]
    models = [m for m in every if m.removed_at is None]
    removed = [{"name": m.litellm_model_name, "removed_at": _iso(m.removed_at)}
               for m in every if m.removed_at is not None]
    used = usage_by_model(db, user_id, draft)
    from app.services.ai_config import resolve as resolve_ai_config
    from app.services.user_settings import ai_overrides

    ai = resolve_ai_config(get_settings(), ai_overrides(db, user_id))
    return {
        "gateway_enabled": ai["llm_provider"] == "litellm", "llm_provider": ai["llm_provider"],
        "gateway": gateway_status(db, user_id),
        "route": route,  # whose setup this is
        # Whether the workers use it: another direct provider has no catalog and uses the models in Settings.
        "route_in_use": ai["llm_provider"] in model_resolution.ROUTES,
        "connection": connection_public(db, conn),
        "active_version": active.version_number if active else 0,
        "draft": draft, "active": snapshot_of(active),
        "pending_changes": diff(snapshot_of(active), draft),
        "workers": [{"worker_type": w.worker_type, "label": w.label, "description": w.description,
                     "structured_output_required": w.structured_output_required,
                     "min_context_tokens": w.min_context_tokens,
                     "capability": w.capability, "optional": w.optional,
                     "trims_prompt": w.worker_type in TRIMMED_WORKERS,
                     "config": draft["workers"].get(w.worker_type),
                     "resolved": dict(zip(("model", "assignment", "note"),
                                          model_resolution.resolve_model(draft, w.worker_type), strict=True))}
                    for w in WORKERS.values()],
        "models": [{"name": m.litellm_model_name, **model_snapshot(m), "hosting": model_hosting(m),
                    "present_in_litellm": m.present_in_litellm, "source": m.source, "health_status": m.health_status,
                    "health_checked_at": _iso(m.health_checked_at), "health_latency_ms": m.health_latency_ms,
                    "health_error": m.health_error, "last_synced_at": _iso(m.last_synced_at),
                    "discovered": {name: getattr(m, name) for name in OVERRIDABLE},
                    "used_by": sorted(used.get(m.litellm_model_name, []))} for m in models],
        "removed_models": removed,
        "request_size": model_capacity.report(db, user_id, draft),  # requests too big for their model, and fixes
        "tiers": draft["tiers"],
    }
