"""An account's saved connections: the providers it reaches itself, and which of them serves each catalog model.

    connection   where and with which key (OpenRouter, OpenAI, Anthropic, another LiteLLM, any OpenAI-compatible URL)
    model        a stable name in the catalog → a connection and the name that provider knows it by

Workers, tiers, backups and history name only the model, so changing provider means moving models, not editing workers.
Moving one edits the draft and takes effect when it is applied, like every other model setting. A connection's own
address and key are not versioned: a change there applies to the next request.

A blank address is the preset's own. A blank key is then the one saved in Settings for that provider; with an address
of the person's own it is no key at all, so a Settings key is never sent anywhere but its own provider.
"""
from __future__ import annotations

import time
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import AIConnection, AIModel
from app.security import decrypt_secret, encrypt_secret
from app.services import ai_model_config as config
from app.services import model_health, model_market, model_resolution
from app.services.external_api import RateLimitedCooldown
from app.services.llm.providers.base import AUTH, UNREACHABLE, ProviderError
from app.services.llm.providers.connections import (
    CONNECTION_PRESETS,
    Connection,
    clean_url,
    list_models,
)
from app.services.redaction import redact_text
from app.settings import get_settings

FACTS = ("context_window", "max_context_window", "max_output_tokens", "embedding_dimensions", *config.CAPABILITIES)
MAX_CONNECTIONS = 20


def _rows(db: Session, user_id: int) -> list[AIConnection]:
    return list(db.scalars(select(AIConnection).where(
        AIConnection.user_id == user_id, AIConnection.removed_at.is_(None)).order_by(AIConnection.name)).all())


def _row(db: Session, user_id: int, connection_id: int) -> AIConnection:
    row = db.scalar(select(AIConnection).where(AIConnection.user_id == user_id, AIConnection.id == connection_id,
                                               AIConnection.removed_at.is_(None)))
    if row is None:
        raise config.NotFound("That connection does not exist")
    return row


def _ready(row: AIConnection, keys: dict[str, str | None]) -> Connection:
    preset = CONNECTION_PRESETS[row.preset]
    default = get_settings().openrouter_base_url if row.preset == "openrouter" else preset.default_url
    key = decrypt_secret(row.api_key_enc) or (None if row.base_url else keys.get(row.preset))
    return Connection(row.id, row.name, row.preset, row.base_url or default or "", key)


def ready_connections(db: Session, user_id: int) -> dict[int, Connection]:
    """The account's connections as the LLM layer uses them, keys included. Never return this from the API."""
    from app.services.user_settings import user_keys

    rows = _rows(db, user_id)
    keys = user_keys(db, user_id) if rows else {}
    return {row.id: _ready(row, keys) for row in rows}


def public(row: AIConnection, ready: Connection, models: list[str]) -> dict[str, Any]:
    key = ready.api_key
    return {"id": row.id, "name": row.name, "preset": row.preset, "label": CONNECTION_PRESETS[row.preset].label,
            "base_url": ready.base_url, "base_url_saved": row.base_url or "", "api_key_configured": bool(key),
            "api_key_hint": f"…{key[-4:]}" if key and len(key) >= 8 else "",
            "api_key_source": "connection" if row.api_key_enc else "settings" if key else None,
            "status": row.status, "last_checked_at": row.last_checked_at.isoformat() if row.last_checked_at else None,
            "last_latency_ms": row.last_latency_ms, "last_error": row.last_error, "models": models}


def overview(db: Session, user_id: int) -> dict[str, Any]:
    ready = ready_connections(db, user_id)
    models: dict[int, list[str]] = {}
    for name, connection_id in db.execute(select(AIModel.litellm_model_name, AIModel.connection_id).where(
            AIModel.user_id == user_id, AIModel.removed_at.is_(None), AIModel.connection_id.is_not(None))
            .order_by(AIModel.litellm_model_name)).all():
        models.setdefault(connection_id, []).append(name)
    return {"connections": [public(row, ready[row.id], models.get(row.id, [])) for row in _rows(db, user_id)],
            "presets": [{"name": p.name, "label": p.label, "default_url": p.default_url, "key_required": p.key_required}
                        for p in CONNECTION_PRESETS.values()]}


def save(db: Session, user_id: int, changes: dict[str, Any], connection_id: int | None = None) -> dict[str, Any]:
    """Create a connection, or change one. An omitted field is unchanged; an empty address or key goes back to the
    preset's own. The provider of a connection cannot be changed: its models would silently mean something else."""
    row = _row(db, user_id, connection_id) if connection_id is not None else None
    if row is None:
        preset = CONNECTION_PRESETS.get(str(changes.get("preset") or "").lower())
        if preset is None:
            raise config.AIConfigError(f"Choose a provider: {', '.join(CONNECTION_PRESETS)}")
        if len(_rows(db, user_id)) >= MAX_CONNECTIONS:
            raise config.AIConfigError(f"An account can have {MAX_CONNECTIONS} connections")
        row = AIConnection(user_id=user_id, preset=preset.name, name=preset.label, status="UNKNOWN",
                           created_at=config.utcnow())
        db.add(row)
    elif "preset" in changes and changes["preset"] != row.preset:
        raise config.AIConfigError("A connection keeps its provider: add another connection instead")
    preset = CONNECTION_PRESETS[row.preset]
    if changes.get("name") is not None:
        row.name = str(changes["name"]).strip()[:100] or preset.label
    if changes.get("base_url") is not None:
        given = str(changes["base_url"]).strip()
        row.base_url = clean_url(given) if given else None
        if given and (row.base_url is None or len(row.base_url) > 500):
            raise config.AIConfigError("The address must be an http(s) URL without a login, query or fragment")
    if not row.base_url and not preset.default_url:
        raise config.AIConfigError(f"{preset.label} needs a base URL")
    if changes.get("api_key") is not None:
        key = str(changes["api_key"]).strip()
        row.api_key_enc = encrypt_secret(key) if key else None
    moved = {"base_url", "api_key"} & {k for k, v in changes.items() if v is not None}
    if moved:
        row.status, row.last_error = "UNKNOWN", None
    row.updated_at = config.utcnow()
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        raise config.ConfigConflict(f"There is already a connection named {changes.get('name') or preset.label}") \
            from exc
    if moved and connection_id is not None:  # what was learned at the old address or key no longer applies
        for name in db.scalars(select(AIModel.litellm_model_name).where(
                AIModel.user_id == user_id, AIModel.connection_id == row.id)).all():
            model_health.forget(db, user_id, name)
    config.audit(db, user_id, "CONNECTION", actor=config._actor(db, user_id), changes=[
        {"connection": row.name, "preset": row.preset, "fields": sorted(k for k, v in changes.items() if v is not None)}])
    db.commit()
    model_health.forgotten(user_id)
    return next(c for c in overview(db, user_id)["connections"] if c["id"] == row.id)


def remove(db: Session, user_id: int, connection_id: int) -> dict[str, Any]:
    """Refused while a model uses it, in the draft or in the configuration running now. The key is erased."""
    row = _row(db, user_id, connection_id)
    used = set(db.scalars(select(AIModel.litellm_model_name).where(
        AIModel.user_id == user_id, AIModel.removed_at.is_(None), AIModel.connection_id == row.id)).all())
    active = config.snapshot_of(config.active_version(db, user_id, model_resolution.LITELLM)).get("models") or {}
    used |= {name for name, entry in active.items() if entry.get("connection_id") == row.id}
    if used:
        raise config.ConfigConflict(f"{row.name} still serves {', '.join(sorted(used))}. Move or remove those models "
                                    "and apply the change first.", references=sorted(used))
    row.removed_at = row.updated_at = config.utcnow()
    row.api_key_enc = None
    config.audit(db, user_id, "CONNECTION", actor=config._actor(db, user_id),
                 changes=[{"connection": row.name, "removed": True}])
    db.commit()
    return {"removed": connection_id}


def models_of(db: Session, user_id: int, connection_id: int) -> dict[str, Any]:
    """The models the provider lists, which also tests the address and the key. Makes no model call."""
    ready = _ready_one(db, user_id, connection_id)
    db.commit()  # no transaction is held across the network
    started, clock, error, body = config.utcnow(), time.monotonic(), None, {}
    status = "CONNECTED"
    try:
        body = list_models(ready, user_id, get_settings())
    except RateLimitedCooldown:
        raise
    except ProviderError as exc:
        error = redact_text(str(exc), 500)
        status = {AUTH: "AUTH_FAILED", UNREACHABLE: "UNAVAILABLE"}.get(exc.kind, "DISCONNECTED")
    row = _row(db, user_id, connection_id)
    row.status, row.last_error, row.last_checked_at = status, error, started
    row.last_latency_ms = int((time.monotonic() - clock) * 1000)
    db.commit()
    names = sorted({str(m["id"]) for m in body.get("data") or [] if isinstance(m, dict) and m.get("id")})
    return {"success": error is None, "status": status, "error": error, "latency_ms": row.last_latency_ms,
            "models": names}


def _ready_one(db: Session, user_id: int, connection_id: int) -> Connection:
    _row(db, user_id, connection_id)
    return ready_connections(db, user_id)[connection_id]


def _known_facts(user_id: int, preset: str, upstream: str) -> dict[str, Any]:
    """What OpenRouter's public list says about one of its models; for anyone else the facts stay unknown."""
    if preset != "openrouter" or not get_settings().model_market_enabled:
        return {}
    state = model_market.load(user_id, ["openrouter"])["openrouter"]
    listed = model_market.parse_openrouter(state.data) if state.data is not None else []
    row = next((m for m in listed if m.model_id == upstream), None)
    return {} if row is None else {
        "context_window": row.context_window, "max_output_tokens": row.max_output_tokens,
        "supports_structured_output": row.structured_output, "supports_tools": row.tools,
        "supports_reasoning": row.reasoning, "supports_vision": row.vision}


def connect_model(db: Session, user_id: int, name: str, connection_id: int | None, upstream: str | None = None,
                  expected_revision: int | None = None) -> dict[str, Any]:
    """Serve a catalog model through a connection, adding the model if it is new; None gives it back to LiteLLM.
    Edits the draft. What was known about the old target is dropped when the model behind the name changes."""
    config.ensure_seeded(db, user_id)
    name = config._clean_model_name(name, "Model") or ""
    if not name:
        raise config.AIConfigError("Name the model")
    upstream = (upstream or "").strip() or None
    if upstream and len(upstream) > 300:
        raise config.AIConfigError("The provider's model name is too long")
    connection = _row(db, user_id, connection_id) if connection_id is not None else None
    if connection is None and upstream:
        raise config.AIConfigError("LiteLLM knows a model by its name in the catalog; only a connection takes another")
    target = (upstream or name) if connection else None
    preset = connection.preset if connection else None
    db.commit()  # the public model list may be read next
    facts = _known_facts(user_id, preset, target) if target else {}
    conn = config._bump(db, user_id, expected_revision)
    row = db.scalar(select(AIModel).where(AIModel.user_id == user_id, AIModel.litellm_model_name == name))
    if row is None:
        if target is None:
            db.rollback()
            raise config.NotFound(f"Model {name} is not in the registry")
        row = AIModel(user_id=user_id, litellm_model_name=name, display_name=name, source="USER",
                      model_type="CUSTOM", created_at=config.utcnow())
        db.add(row)
    elif row.model_type == "EMBEDDING" and target is not None:
        db.rollback()
        raise config.AIConfigError("Embedding models still go through LiteLLM")
    same = target is not None and target in (row.upstream_model, row.underlying_model)
    row.connection_id, row.upstream_model = connection_id, target
    row.removed_at, row.enabled = None, True if row.removed_at else (row.enabled is not False)
    if not same:
        for fact in FACTS:
            setattr(row, fact, None)
    for fact, value in facts.items():
        setattr(row, fact, value)
    row.provider = preset if preset not in ("custom", "litellm") else None
    row.underlying_model = target
    row.health_status, row.health_error, row.health_checked_at, row.health_latency_ms = "UNKNOWN", None, None, None
    row.updated_at = config.utcnow()
    config.audit(db, user_id, "MODEL_CONNECTION", actor=config._actor(db, user_id), changes=[
        {"model": name, "connection": connection.name if connection else "LiteLLM", "upstream_model": target}])
    db.commit()
    return {"model": config.model_snapshot(row), "draft_revision": conn.draft_revision}
