"""The AI configuration service: the one way an account's AI model configuration changes.

    AI Orchestration → Models: edit ──► draft rows (the desired configuration, PostgreSQL)
    Preview ──► diff(active version, draft) + validation
    Apply ────► validate ─► AIConfigVersion N+1 (frozen snapshot); cache invalidated → the next request uses it
                        └─► refused: nothing changes, version N stays active, the audit says why
    Roll back ──► an old snapshot becomes the draft and is applied as a *new* version (history is immutable)

Every model here is an OpenRouter model, named by its OpenRouter id. A worker with no model of its own follows the
account's default model (app.services.ai_config).

Workers never read the draft; app.services.model_resolution reads only the latest version. Every attempt to
change the configuration — including rejected ones — is written to the audit trail. Snapshots, audit entries and API
responses never contain a credential.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import (
    AI_MODEL_TYPES,
    REASONING_EFFORTS,
    WORKER_MODEL_MODES,
    AIConfigAuditEntry,
    AIConfigState,
    AIConfigVersion,
    AIModel,
    ModelTier,
    User,
    WorkerModelConfig,
)
from app.services import ai_snapshot, model_capacity, model_resolution
from app.services.ai_config import is_free_model
from app.services.ai_workers import (
    DEFAULT_TIERS,
    ESCALATION_CONDITIONS,
    WORKERS,
    label,
)
from app.services.prompt_budget import TRIMMED_WORKERS
from app.services.redaction import redact_text, redact_value
from app.settings import get_settings

log = logging.getLogger("jobhunt.ai_model_config")

MODEL_MODES = WORKER_MODEL_MODES
MODEL_TYPES = AI_MODEL_TYPES
TIER_NAME = re.compile(r"^[A-Z][A-Z0-9_]{1,59}$")
MODEL_NAME = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._:/@+\-]{0,199})$")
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
                "model": "model", "description": "description", "model_type": "type",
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


# ───────────── the account's state: its lock and its edit counter ─────────────

def state_for(db: Session, user_id: int) -> AIConfigState:
    row = db.scalar(select(AIConfigState).where(AIConfigState.user_id == user_id))
    if row is not None:
        return row
    try:
        row = AIConfigState(user_id=user_id, created_at=utcnow(), updated_at=utcnow())
        db.add(row)
        db.commit()
    except IntegrityError:  # created by a concurrent request
        db.rollback()
        row = db.scalar(select(AIConfigState).where(AIConfigState.user_id == user_id))
        if row is None:
            raise
    return row


def locked_state(db: Session, user_id: int) -> AIConfigState:
    state = state_for(db, user_id)
    if db.get_bind().dialect.name == "sqlite":
        db.execute(update(AIConfigState).where(AIConfigState.id == state.id).values(id=state.id))
    return db.scalar(select(AIConfigState).where(AIConfigState.id == state.id).with_for_update()
                     .execution_options(populate_existing=True))


# ───────────── seeding ─────────────

def _next_version(db: Session, user_id: int) -> int:
    return int(db.scalar(select(func.max(AIConfigVersion.version_number))
                         .where(AIConfigVersion.user_id == user_id)) or 0) + 1


def ensure_seeded(db: Session, user_id: int) -> bool:
    """Create the account's AI setup if it has no version of one. True when this call did.

    Every worker starts with no model of its own, so it follows the default model; rows that already exist (an older
    release's setup, app/migrations 0077) are kept as they are and become version 1."""
    if db.scalar(select(AIConfigVersion.id).where(AIConfigVersion.user_id == user_id).limit(1)) is not None:
        return False
    state_for(db, user_id)  # commits on creation, so it must not happen halfway through the seed
    try:
        stamp = {"created_at": utcnow(), "updated_at": utcnow()}
        tiers = set(db.scalars(select(ModelTier.name).where(ModelTier.user_id == user_id)).all())
        for name, description in DEFAULT_TIERS:
            if name not in tiers:
                db.add(ModelTier(user_id=user_id, name=name, description=description, enabled=True, **stamp))
        workers = set(db.scalars(select(WorkerModelConfig.worker_type)
                                 .where(WorkerModelConfig.user_id == user_id)).all())
        for worker in WORKERS.values():
            if worker.worker_type not in workers:
                db.add(_blank_worker(user_id, worker.worker_type))
        db.flush()
        db.add(AIConfigVersion(user_id=user_id, version_number=1, configuration_snapshot=draft_snapshot(db, user_id),
                               changed_by="system", source="MIGRATION", change_summary="Initial AI model configuration",
                               changes=[], created_at=utcnow()))
        audit(db, user_id, "SEED", source="MIGRATION", actor="system", version_number=1)
        db.commit()
    except IntegrityError:  # another request seeded this account at the same time
        db.rollback()
        return False
    model_resolution.invalidate(user_id)
    return True


def _blank_worker(user_id: int, worker_type: str) -> WorkerModelConfig:
    """A worker with no model of its own. An optional one starts switched off."""
    worker = WORKERS[worker_type]
    return WorkerModelConfig(user_id=user_id, worker_type=worker_type, model_mode="FIXED",
                             use_structured_output=worker.capability == "CHAT", enabled=not worker.optional,
                             created_at=utcnow(), updated_at=utcnow())


# ───────────── snapshots ─────────────

def _effective(row: AIModel, name: str) -> Any:
    overrides = row.overrides or {}
    return overrides[name] if overrides.get(name) is not None else getattr(row, name)


def model_snapshot(row: AIModel) -> dict[str, Any]:
    return {"display_name": row.display_name or row.model_name, "enabled": row.enabled, "model_type": row.model_type,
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


def draft_snapshot(db: Session, user_id: int) -> dict[str, Any]:
    """The desired configuration, in the same shape a version stores."""
    models = db.scalars(select(AIModel).where(AIModel.user_id == user_id, AIModel.removed_at.is_(None))
                        .order_by(AIModel.model_name)).all()
    tiers = db.scalars(select(ModelTier).where(ModelTier.user_id == user_id).order_by(ModelTier.name)).all()
    workers = db.scalars(select(WorkerModelConfig).where(WorkerModelConfig.user_id == user_id)
                         .order_by(WorkerModelConfig.worker_type)).all()
    return ai_snapshot.upgrade({
        "schema": ai_snapshot.SCHEMA,
        "models": {m.model_name: model_snapshot(m) for m in models},
        "tiers": {t.name: {"description": t.description, "model": t.model_name, "enabled": t.enabled} for t in tiers},
        "workers": {w.worker_type: worker_snapshot(w) for w in workers}})


def active_version(db: Session, user_id: int) -> AIConfigVersion | None:
    """The latest applied configuration."""
    return db.scalar(select(AIConfigVersion).where(AIConfigVersion.user_id == user_id)
                     .order_by(AIConfigVersion.version_number.desc()).limit(1))


def snapshot_of(version: AIConfigVersion | None) -> dict[str, Any]:
    """A version's configuration in the current snapshot shape."""
    return ai_snapshot.upgrade(version.configuration_snapshot) if version else {}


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
    return " · ".join(path)


def diff(before: dict[str, Any], after: dict[str, Any]) -> list[dict[str, Any]]:
    """Every configured value that differs, plus each worker whose *effective* model changes as a result."""
    before, after = ai_snapshot.upgrade(before), ai_snapshot.upgrade(after)
    left, right = _flatten({k: v for k, v in (before or {}).items() if k != "schema"}), \
        _flatten({k: v for k, v in (after or {}).items() if k != "schema"})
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
    if entry and entry.get("model_type") != "EMBEDDING":
        errors.append(_issue(f"{base}.primary_model", f"{model} is not an embedding model"))
    elif not entry.get("embedding_dimensions"):
        errors.append(_issue(f"{base}.primary_model", f"The vector size of {model} is unknown: test "
                             "the model, or set its embedding dimensions"))


def validate(snapshot: dict[str, Any], *, require_free: bool = False) -> dict[str, Any]:
    """Errors block an Apply; warnings are shown and allowed. Hard blocks only where correctness requires them.

    `require_free`: the free-only guard is on, so a worker that could reach a paid model would be refused at run time."""
    errors: list[dict[str, str]] = []
    warnings: list[dict[str, str]] = []
    models = snapshot.get("models") or {}
    tiers = snapshot.get("tiers") or {}

    def check_model(path: str, name: str | None, *, what: str = "model") -> dict[str, Any] | None:
        if not name:
            return None
        entry = models.get(name)
        if entry is None:
            errors.append(_issue(path, f"{what.capitalize()} {name} is not one of your OpenRouter models"))
        elif not entry.get("enabled", True):
            errors.append(_issue(path, f"{what.capitalize()} {name} is disabled"))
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

    resolved: dict[str, str | None] = {}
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
        if mode == "TIER" and config.get("tier") and config["tier"] not in tiers:
            errors.append(_issue(f"{base}.tier", f"Tier {config['tier']} does not exist"))
        model, _configured, note = model_resolution.resolve_model(snapshot, worker_type)
        resolved[worker_type] = model
        if worker is not None and worker.capability == "EMBEDDING":
            _validate_embedder(base, config, model, models, check_model, errors, warnings)
            continue
        if model is None and not _configured:
            model = ""  # nobody assigned one: it follows the default model
        if model is None:
            errors.append(_issue(f"{base}.mode", f"{label(worker_type)} has no usable model "
                                                 f"({note or 'nothing assigned'})"))
            continue
        entry = check_model(f"{base}.primary_model" if mode == "FIXED" else f"{base}.tier", model)
        paid = [m for m in model_resolution.resolve(snapshot, worker_type).models() if not is_free_model(m)]
        if require_free and paid:
            warnings.append(_issue(f"{base}.primary_model", f"The free-only guard is on, so {label(worker_type)} "
                                   f"requests are refused while it can use {', '.join(paid)}"))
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
                                       "reasoning effort, so it will not be sent"))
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

    if resolved.get("REVIEWER") and resolved.get("REVIEWER") == resolved.get("TAILOR"):
        warnings.append(_issue("workers.REVIEWER", "Reviewer and Tailor use the same model; a different model "
                               "family gives a more independent review (optional)"))

    for name, entry in models.items():
        if entry.get("model_type") not in MODEL_TYPES:
            errors.append(_issue(f"models.{name}.model_type", "Unknown model type"))
    return {"errors": errors, "warnings": warnings}


# ───────────── editing the draft ─────────────

def _bump(db: Session, user_id: int, expected_revision: int | None) -> AIConfigState:
    state = locked_state(db, user_id)
    if expected_revision is not None and state.draft_revision != expected_revision:
        db.rollback()
        raise ConfigConflict("Someone else changed the AI configuration since you loaded it. Reload and try again.",
                             draft_revision=state.draft_revision)
    state.draft_revision += 1
    state.updated_at = utcnow()
    return state


def _clean_model_name(value: Any, field: str) -> str | None:
    if value in (None, ""):
        return None
    clean = str(value).strip()
    if not MODEL_NAME.match(clean):
        raise AIConfigError(f"{field}: {clean!r} is not a valid OpenRouter model id")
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
    state = _bump(db, user_id, expected_revision)
    row = db.scalar(select(WorkerModelConfig).where(WorkerModelConfig.user_id == user_id,
                                                    WorkerModelConfig.worker_type == worker_type))
    if row is None:
        row = _blank_worker(user_id, worker_type)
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
    return {"worker": worker_snapshot(row), "draft_revision": state.draft_revision}


def upsert_tier(db: Session, user_id: int, name: str, changes: dict[str, Any],
                expected_revision: int | None = None) -> dict[str, Any]:
    ensure_seeded(db, user_id)
    name = (name or "").strip().upper()
    if not TIER_NAME.match(name):
        raise AIConfigError("Tier names are upper-case letters, digits and underscores (e.g. FAST)")
    state = _bump(db, user_id, expected_revision)
    row = db.scalar(select(ModelTier).where(ModelTier.user_id == user_id, ModelTier.name == name))
    if row is None:
        row = ModelTier(user_id=user_id, name=name, description="", enabled=True, created_at=utcnow(),
                        updated_at=utcnow())
        db.add(row)
    if "model_name" in changes:
        row.model_name = _clean_model_name(changes["model_name"], f"tier {name}")
    if "description" in changes:
        row.description = str(changes["description"] or "")[:300]
    if "enabled" in changes:
        row.enabled = bool(changes["enabled"])
    row.updated_at = utcnow()
    db.commit()
    return {"tier": {"name": row.name, "description": row.description, "model": row.model_name,
                     "enabled": row.enabled}, "draft_revision": state.draft_revision}


def update_model(db: Session, user_id: int, name: str, changes: dict[str, Any],
                 expected_revision: int | None = None) -> dict[str, Any]:
    ensure_seeded(db, user_id)
    row = db.scalar(select(AIModel).where(AIModel.user_id == user_id, AIModel.model_name == name))
    if row is None:
        raise NotFound(f"Model {name} is not in the registry")
    state = _bump(db, user_id, expected_revision)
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
            if value in (None, ""):
                row.fallback_models = None
                continue
            if not isinstance(value, (list, tuple)) or len(value) > MAX_MODEL_FALLBACKS:
                raise AIConfigError(f"Fallback models: a list of up to {MAX_MODEL_FALLBACKS} model names")
            names = [m for m in (_clean_model_name(v, "Fallback model") for v in value) if m]
            if name in names:
                raise AIConfigError("A model cannot fall back to itself")
            row.fallback_models = list(dict.fromkeys(names)) or None
        elif key == "rest_seconds":
            row.rest_seconds = None if value in (None, "") else _number(value, "rest_seconds", int)
        else:
            raise AIConfigError(f"Unknown model setting {key}")
    row.updated_at = utcnow()
    db.commit()
    return {"model": model_snapshot(row), "draft_revision": state.draft_revision, "dropped": dropped}


def drop_backup_uses(db: Session, user_id: int, name: str) -> list[str]:
    """Stop using a model as a backup: it leaves every worker's backups (the next one moving up, order kept) and
    every other model's own fallbacks. Edits the draft only (the caller commits; the apply versions it). A main
    model, a tier and escalation are left alone. Returns what changed, worded like
    `model_references`."""
    out: list[str] = []
    workers = db.scalars(select(WorkerModelConfig).where(WorkerModelConfig.user_id == user_id)).all()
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
    models = db.scalars(select(AIModel).where(AIModel.user_id == user_id, AIModel.model_name != name)).all()
    for row in sorted(models, key=lambda m: m.model_name):
        if name in (row.fallback_models or []):
            row.fallback_models = [m for m in row.fallback_models if m != name] or None
            row.updated_at = utcnow()
            out.append(f"{row.model_name}'s fallbacks")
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
    """Remove a model from Job Hunt OS: it leaves the configuration and every picker, and a refresh leaves it
    removed. Refused while anything still uses it. Commits."""
    from app.models import ModelRouteState

    ensure_seeded(db, user_id)
    row = db.scalar(select(AIModel).where(AIModel.user_id == user_id, AIModel.model_name == name,
                                          AIModel.removed_at.is_(None)))
    if row is None:
        raise NotFound(f"{name} is not in the model registry")
    state = _bump(db, user_id, expected_revision)
    dropped = drop_backup_uses(db, user_id, name)
    db.flush()
    references = model_references(draft_snapshot(db, user_id), name)
    if references:
        db.rollback()  # a refused removal keeps its backups too
        raise ConfigConflict(f"{name} is still used by: {', '.join(references)}. Change those first.",
                             references=references)
    row.removed_at, row.enabled, row.updated_at = utcnow(), False, utcnow()
    db.execute(delete(ModelRouteState).where(ModelRouteState.user_id == user_id, ModelRouteState.model == name))
    audit(db, user_id, "REMOVE", actor=_actor(db, user_id), changes=[{"model": name, "dropped_from": dropped}])
    db.commit()
    return {"removed": name, "draft_revision": state.draft_revision, "dropped": dropped}


def restore_model(db: Session, user_id: int, name: str, expected_revision: int | None = None) -> dict[str, Any]:
    """Bring a removed model back, enabled."""
    row = db.scalar(select(AIModel).where(AIModel.user_id == user_id, AIModel.model_name == name,
                                          AIModel.removed_at.is_not(None)))
    if row is None:
        raise NotFound(f"{name} is not a removed model")
    state = _bump(db, user_id, expected_revision)
    row.removed_at, row.enabled, row.updated_at = None, True, utcnow()
    audit(db, user_id, "RESTORE", actor=_actor(db, user_id), changes=[{"model": name}])
    db.commit()
    return {"restored": name, "draft_revision": state.draft_revision}


def write_snapshot_to_draft(db: Session, user_id: int, snapshot: dict[str, Any]) -> None:
    """Make a stored snapshot the draft again (roll back). Discovered facts about models are left as they are."""
    snapshot = ai_snapshot.upgrade(snapshot)
    _bump(db, user_id, None)
    workers = {w.worker_type: w for w in db.scalars(select(WorkerModelConfig)
                                                    .where(WorkerModelConfig.user_id == user_id)).all()}
    for worker_type, config in (snapshot.get("workers") or {}).items():
        row = workers.get(worker_type) or WorkerModelConfig(user_id=user_id, worker_type=worker_type,
                                                            created_at=utcnow())
        row.model_mode, row.primary_model, row.tier_name = config.get("mode") or "FIXED", config.get("primary_model"), \
            config.get("tier")
        for name in ("fallback_model", "secondary_models", "temperature", "max_output_tokens", "context_window",
                     "prompt_token_budget", "reasoning_effort", "timeout_seconds", "retry_count", "max_concurrency",
                     "escalation"):
            setattr(row, name, config.get(name))
        row.use_structured_output = config.get("use_structured_output", True)
        row.enabled = config.get("enabled", True)
        row.updated_at = utcnow()
        db.add(row)
    tiers = {t.name: t for t in db.scalars(select(ModelTier).where(ModelTier.user_id == user_id)).all()}
    wanted = snapshot.get("tiers") or {}
    for name, row in tiers.items():
        if name not in wanted:
            db.delete(row)
    for name, tier in wanted.items():
        row = tiers.get(name) or ModelTier(user_id=user_id, name=name, created_at=utcnow())
        row.description, row.model_name, row.enabled = tier.get("description") or "", tier.get("model"), \
            tier.get("enabled", True)
        row.updated_at = utcnow()
        db.add(row)
    models = {m.model_name: m for m in db.scalars(select(AIModel).where(AIModel.user_id == user_id)).all()}
    wanted_models = snapshot.get("models") or {}
    for name, entry in wanted_models.items():
        row = models.get(name) or AIModel(user_id=user_id, model_name=name, source="USER",
                                          created_at=utcnow())
        row.display_name = entry.get("display_name") or name
        row.enabled = entry.get("enabled", True)
        row.model_type = entry.get("model_type") or "CUSTOM"
        row.overrides = entry.get("overrides") or None
        row.removed_at = None  # rolling back to a version that had it brings it back
        row.fallback_models = entry.get("fallback_models") or None
        row.rest_seconds = entry.get("rest_seconds")
        if row.id is None:  # a model this account no longer knew: what the version knew about it comes back too
            for key in ("max_context_window", *OVERRIDABLE):
                if entry.get(key) is not None:
                    setattr(row, key, entry[key])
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


def _check(db: Session, user_id: int) -> _Checked:
    """Read the draft and validate it."""
    from app.services.ai_config import resolve as resolve_ai_config
    from app.services.user_settings import ai_overrides

    ensure_seeded(db, user_id)
    state = state_for(db, user_id)
    active = active_version(db, user_id)
    draft, before = draft_snapshot(db, user_id), snapshot_of(active)
    guard = resolve_ai_config(get_settings(), ai_overrides(db, user_id))["require_free"]
    return _Checked(draft, diff(before, draft), validate(draft, require_free=guard), state.draft_revision,
                    active.version_number if active else 0)


def preview(db: Session, user_id: int) -> dict[str, Any]:
    checked = _check(db, user_id)
    return {"base_version": checked.version, "draft_revision": checked.revision, "changes": checked.changes,
            "validation": checked.report, "can_apply": not checked.report["errors"]}


def apply(db: Session, user_id: int, *, actor: str | None = None, source: str = "USER",
          expected_revision: int | None = None, expected_version: int | None = None,
          restored_from: int | None = None, summary: str | None = None) -> dict[str, Any]:
    """Validate the draft and make it the active configuration. See the module doc."""
    actor = actor or _actor(db, user_id)
    action = "ROLLBACK" if restored_from else "APPLY"
    checked = _check(db, user_id)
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

    # The state row is the account's lock: nothing may have moved while the draft was being validated.
    state = locked_state(db, user_id)
    current = active_version(db, user_id)
    if state.draft_revision != checked.revision or (current.version_number if current else 0) != checked.version:
        db.rollback()
        raise ConfigConflict("The configuration changed while it was being validated; preview again")
    number = _next_version(db, user_id)
    text = summary or (f"Restored v{restored_from}" if restored_from else _summary(checked.changes))
    db.add(AIConfigVersion(user_id=user_id, version_number=number, configuration_snapshot=checked.draft,
                           changed_by=actor[:320], source=source, change_summary=text[:2000],
                           changes=redact_value(checked.changes), restored_from_version=restored_from,
                           created_at=utcnow()))
    audit(db, user_id, action, source=source, actor=actor, version_number=number, changes=checked.changes)
    db.commit()
    model_resolution.invalidate(user_id)
    return {"status": "APPLIED", "version": number, "draft_revision": checked.revision,
            "warnings": checked.report["warnings"], "changes": checked.changes}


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
            "draft_revision": state_for(db, user_id).draft_revision}


def _unrestore(db: Session, user_id: int, snapshot: dict[str, Any], since: datetime | None) -> None:
    """A model restored after the active version and absent from it is removed again: Undo puts a refused Restore back."""
    restored = {(c or {}).get("model") for r in db.scalars(select(AIConfigAuditEntry).where(
        AIConfigAuditEntry.user_id == user_id, AIConfigAuditEntry.action == "RESTORE",
        *([AIConfigAuditEntry.created_at >= since] if since else []))).all() for c in (r.changes or [])}
    wanted = snapshot.get("models") or {}
    for row in db.scalars(select(AIModel).where(AIModel.user_id == user_id, AIModel.removed_at.is_(None))).all():
        if row.model_name in restored and row.model_name not in wanted:
            row.removed_at, row.enabled, row.updated_at = utcnow(), False, utcnow()


# ───────────── reading it all back ─────────────

def version_dict(row: AIConfigVersion, include_snapshot: bool = False) -> dict[str, Any]:
    out = {"id": row.id, "version": row.version_number, "changed_by": row.changed_by, "source": row.source,
           "summary": row.change_summary, "changes": row.changes or [],
           "restored_from_version": row.restored_from_version, "created_at": _iso(row.created_at)}
    if include_snapshot:
        out["snapshot"] = row.configuration_snapshot
    return out


def versions(db: Session, user_id: int, limit: int = 50) -> list[dict[str, Any]]:
    ensure_seeded(db, user_id)
    rows = db.scalars(select(AIConfigVersion).where(AIConfigVersion.user_id == user_id)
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
    """Everything AI Orchestration → Models shows, in one response. Makes no request to OpenRouter."""
    ensure_seeded(db, user_id)
    state = state_for(db, user_id)
    active = active_version(db, user_id)
    draft = draft_snapshot(db, user_id)
    every = db.scalars(select(AIModel).where(AIModel.user_id == user_id).order_by(AIModel.model_name)).all()
    models = [m for m in every if m.removed_at is None]
    removed = [{"name": m.model_name, "removed_at": _iso(m.removed_at)}
               for m in every if m.removed_at is not None]
    used = usage_by_model(db, user_id, draft)
    from app.services import ai_config
    from app.services.user_settings import ai_overrides, user_keys

    ai = ai_config.resolve(get_settings(), ai_overrides(db, user_id))
    return {
        "llm_provider": ai["llm_provider"], "default_model": ai["model"],
        "key_configured": ai["llm_provider"] == "mock" or bool(user_keys(db, user_id).get("openrouter")),
        "draft_revision": state.draft_revision,
        "active_version": active.version_number if active else 0,
        "draft": draft, "active": snapshot_of(active),
        "pending_changes": diff(snapshot_of(active), draft),
        "workers": [{"worker_type": w.worker_type, "label": w.label, "description": w.description,
                     "structured_output_required": w.structured_output_required,
                     "min_context_tokens": w.min_context_tokens,
                     "capability": w.capability, "optional": w.optional,
                     "default_model": None if w.capability == "EMBEDDING" else next(
                         iter(ai_config.default_chain(ai, w.default_stage)), None),
                     "trims_prompt": w.worker_type in TRIMMED_WORKERS,
                     "config": draft["workers"].get(w.worker_type),
                     "resolved": dict(zip(("model", "assignment", "note"),
                                          model_resolution.resolve_model(draft, w.worker_type), strict=True))}
                    for w in WORKERS.values()],
        "models": [{"name": m.model_name, **model_snapshot(m), "source": m.source, "health_status": m.health_status,
                    "health_checked_at": _iso(m.health_checked_at), "health_latency_ms": m.health_latency_ms,
                    "health_error": m.health_error, "last_synced_at": _iso(m.last_synced_at),
                    "discovered": {name: getattr(m, name) for name in OVERRIDABLE},
                    "used_by": sorted(used.get(m.model_name, []))} for m in models],
        "removed_models": removed,
        "request_size": model_capacity.report(db, user_id, draft),  # requests too big for their model, and fixes
        "tiers": draft["tiers"],
    }
