"""AI Orchestration → Models: the HTTP API over the AI configuration service (app.services.ai_model_config).

Edits change the draft (desired configuration) only; POST /apply makes the draft the active configuration, and
workers pick it up on their next request. Every write that changes the draft accepts the `revision` the client
last saw and answers 409 when someone else changed the draft since, so concurrent edits never overwrite each other
silently. No response ever contains an API key or any other credential.
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.auth import get_user_db
from app.security import SecretsUnavailable
from app.services import ai_model_config as config
from app.services import ai_registry, model_market
from app.services.external_api import RateLimitedCooldown
from app.tenancy import require_user_id

router = APIRouter(prefix="/api/settings/ai", tags=["ai models"])


class Revisioned(BaseModel):
    revision: int | None = Field(default=None, description="The draft revision this edit is based on")


class WorkerIn(Revisioned):
    model_mode: str | None = None
    primary_model: str | None = None
    tier_name: str | None = None
    fallback_model: str | None = None
    secondary_models: list[str] | None = None
    temperature: float | None = None
    max_output_tokens: int | None = None
    context_window: int | None = None
    prompt_token_budget: int | None = None
    reasoning_effort: str | None = None
    timeout_seconds: int | None = None
    retry_count: int | None = None
    max_concurrency: int | None = None
    use_structured_output: bool | None = None
    enabled: bool | None = None
    escalation: dict[str, Any] | None = None


class TierIn(Revisioned):
    model_name: str | None = None
    description: str | None = None
    enabled: bool | None = None


class ModelIn(Revisioned):
    display_name: str | None = None
    enabled: bool | None = None
    model_type: str | None = None
    overrides: dict[str, Any] | None = None
    fallback_models: list[str] | None = None
    rest_seconds: int | None = None


class ApplyIn(BaseModel):
    revision: int | None = Field(default=None, description="The draft revision that was previewed")
    base_version: int | None = Field(default=None, description="The active version the preview was based on")


class RestoreIn(BaseModel):
    base_version: int | None = None


class WorkerTestIn(BaseModel):
    configuration: str = Field(default="draft", pattern="^(draft|active)$")


def _call(fn, *args: Any, **kwargs: Any) -> Any:
    try:
        return fn(*args, **kwargs)
    except config.AIConfigError as exc:
        raise HTTPException(exc.status_code, exc.detail) from exc
    except SecretsUnavailable as exc:
        raise HTTPException(400, f"{exc}. Ask the server admin to set SECRET_KEY.") from exc
    except RateLimitedCooldown as exc:
        raise HTTPException(429, f"{exc}. Try again in a moment.") from exc


def _set(payload: BaseModel) -> dict[str, Any]:
    """Only the fields the client sent (explicit nulls clear a value)."""
    return {k: v for k, v in payload.model_dump(exclude_unset=True).items() if k != "revision"}


@router.get("")
def ai_overview(db: Session = Depends(get_user_db)):
    return _call(config.overview, db, require_user_id(db))


@router.get("/insights")
def ai_insights(db: Session = Depends(get_user_db)):
    """Per worker: context used, the models that did best, and models worth trying, each with the change that
    switches to it. Separate from the overview so the Workers tab paints first; read-only."""
    from app.services import worker_insights

    user_id = require_user_id(db)
    return worker_insights.report(db, user_id, config.draft_snapshot(db, user_id))


# ───────────── models ─────────────

@router.get("/openrouter/models")
def openrouter_models(rank: str = "cheapest", free: bool = False, structured: bool = False,
                      embedding: bool = False, db: Session = Depends(get_user_db)):
    """The top OpenRouter models not in the catalog yet, to pick from before adding them. Adds nothing."""
    criteria = model_market.PickCriteria(rank=rank, free=free, structured=structured, embedding=embedding)
    return _call(ai_registry.openrouter_candidates, db, require_user_id(db), criteria)


class OpenRouterSyncIn(BaseModel):
    ids: list[str] = Field(default_factory=list, max_length=ai_registry.OPENROUTER_MAX_PICK)


@router.post("/models/sync-openrouter")
def models_sync_openrouter(payload: OpenRouterSyncIn, db: Session = Depends(get_user_db)):
    """Add the chosen OpenRouter models to the catalog and refresh the OpenRouter models already in it."""
    return _call(ai_registry.discover_openrouter, db, require_user_id(db), payload.ids)


@router.put("/models/{name:path}")
def models_update(name: str, payload: ModelIn, db: Session = Depends(get_user_db)):
    return _call(config.update_model, db, require_user_id(db), name, _set(payload), payload.revision)


@router.post("/models/{name:path}/remove")
def models_remove(name: str, payload: Revisioned | None = None, db: Session = Depends(get_user_db)):
    """Remove a model from Job Hunt OS (409 with `references` while anything uses it)."""
    return _call(config.remove_model, db, require_user_id(db), name, (payload or Revisioned()).revision)


@router.post("/models/{name:path}/restore")
def models_restore(name: str, payload: Revisioned | None = None, db: Session = Depends(get_user_db)):
    return _call(config.restore_model, db, require_user_id(db), name, (payload or Revisioned()).revision)


@router.post("/models/{name:path}/test")
def models_test(name: str, db: Session = Depends(get_user_db)):
    return _call(ai_registry.test_model, db, require_user_id(db), name)


# ───────────── workers, tiers ─────────────

@router.put("/workers/{worker_type}")
def workers_update(worker_type: str, payload: WorkerIn, db: Session = Depends(get_user_db)):
    return _call(config.update_worker, db, require_user_id(db), worker_type.upper(), _set(payload), payload.revision)


@router.post("/workers/{worker_type}/test")
def workers_test(worker_type: str, payload: WorkerTestIn | None = None, db: Session = Depends(get_user_db)):
    use_draft = (payload or WorkerTestIn()).configuration == "draft"
    return _call(ai_registry.test_worker, db, require_user_id(db), worker_type.upper(),
                                   use_draft=use_draft)


@router.put("/tiers/{name}")
def tiers_upsert(name: str, payload: TierIn, db: Session = Depends(get_user_db)):
    return _call(config.upsert_tier, db, require_user_id(db), name, _set(payload), payload.revision)


@router.post("/preview")
def preview(db: Session = Depends(get_user_db)):
    return _call(config.preview, db, require_user_id(db))


@router.post("/apply")
def apply(payload: ApplyIn, db: Session = Depends(get_user_db)):
    return _call(config.apply, db, require_user_id(db),
                                   expected_revision=payload.revision, expected_version=payload.base_version)


@router.post("/discard")
def discard(db: Session = Depends(get_user_db)):
    """Put the draft back to the active version (the screen calls it when an immediate save could not be applied)."""
    return _call(config.discard_draft, db, require_user_id(db))


@router.get("/versions")
def versions(db: Session = Depends(get_user_db)):
    return {"versions": _call(config.versions, db, require_user_id(db))}


@router.get("/versions/{version_id}")
def version_detail(version_id: int, db: Session = Depends(get_user_db)):
    from sqlalchemy import select

    from app.models import AIConfigVersion

    row = db.scalar(select(AIConfigVersion).where(AIConfigVersion.id == version_id,
                                                  AIConfigVersion.user_id == require_user_id(db)))
    if row is None:
        raise HTTPException(404, "That configuration version does not exist")
    return config.version_dict(row, include_snapshot=True)


@router.post("/versions/{version_id}/restore")
def version_restore(version_id: int, payload: RestoreIn | None = None, db: Session = Depends(get_user_db)):
    return _call(config.restore, db, require_user_id(db), version_id,
                                   expected_version=(payload or RestoreIn()).base_version)
