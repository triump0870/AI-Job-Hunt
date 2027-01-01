"""Effective AI settings: values saved in Settings win, `.env` fills every gap.

OpenRouter is the one provider; `mock` answers locally at no cost, for development and tests. Overrides live in each
user's `AppSetting.preferences["ai"]` (app.services.user_settings.ai_overrides). A blank or missing value means "not set
in the app" and falls back to the matching environment variable.

The model here is the default one: workers with a model of their own (AI Orchestration → Models & routing) use that.
"""

from __future__ import annotations

from typing import Any

PROVIDERS = ("openrouter", "mock")
STAGES = ("rank", "tailor", "review", "followup")


def _clean(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def is_free_model(model: str) -> bool:
    """OpenRouter's free router and explicit :free variants cost nothing per token."""
    clean = _clean(model)
    return clean in ("mock", "openrouter/free") or ":free" in clean.split("@", 1)[0]


def env_defaults(settings: Any) -> dict[str, Any]:
    """What the app would use with nothing saved in Settings."""
    provider = _clean(settings.llm_provider).lower()
    return {"llm_provider": provider if provider in PROVIDERS else "openrouter",
            "model": _clean(settings.openrouter_model),
            # OPENROUTER_MODEL_<STAGE>: the default model of the matching worker (app.services.ai_workers default_stage).
            "stage_models": {stage: model for stage in STAGES
                             if (model := _clean(getattr(settings, f"openrouter_model_{stage}", None)))},
            "backups": [m.strip() for m in settings.openrouter_fallback_models.split(",") if m.strip()],
            "require_free": bool(settings.openrouter_require_free)}


def resolve(settings: Any, overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    overrides = overrides or {}
    env = env_defaults(settings)
    provider = _clean(overrides.get("llm_provider")).lower()
    saved_provider = provider in PROVIDERS
    provider = provider if saved_provider else env["llm_provider"]
    saved_model, require_free = _clean(overrides.get("model")), overrides.get("require_free")
    return {
        "llm_provider": provider,
        "model": "mock" if provider == "mock" else saved_model or env["model"],
        "stage_models": {} if provider == "mock" else env["stage_models"],
        # Asked in order when the default model does not answer.
        "backups": [] if provider == "mock" else env["backups"],
        "require_free": env["require_free"] if require_free is None else bool(require_free),
        "sources": {"llm_provider": "settings" if saved_provider else "env",
                    "model": "settings" if saved_model else "env",
                    "require_free": "env" if require_free is None else "settings"},
    }


def default_chain(config: dict[str, Any], stage: str | None = None) -> tuple[str, ...]:
    """What a worker with no model of its own asks: its stage's model when the server sets one, else the default
    model, then the backups (`config` is `resolve`'s answer)."""
    first = config["stage_models"].get(stage or "") or config["model"]
    return tuple(m for m in dict.fromkeys((first, *config["backups"])) if m)
