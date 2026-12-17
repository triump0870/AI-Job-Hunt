"""What differs between OpenAI-compatible providers, as data. A new one is an entry here, not a new code path."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from app.services.ai_config import is_free_model
from app.services.llm.providers.base import ChatRequest


def _nothing(*_args: Any) -> dict[str, Any]:
    return {}


@dataclass(frozen=True)
class Preset:
    name: str
    label: str  # in messages a person reads
    missing_key: str
    json_instruction: bool = False  # also ask for JSON in the prompt: some of its models ignore JSON mode
    reports_cost: bool = False  # otherwise the price catalog prices the call
    names_stage: bool = False  # say the stage in a failure message
    client_options: Callable[[Any], dict[str, Any]] = _nothing  # settings → SDK client options
    body: Callable[[ChatRequest, tuple[str, ...], Any], dict[str, Any]] = _nothing
    fallback_models: Callable[[Any], list[str]] = lambda _settings: []  # the server's own, after the request's


def is_free_openrouter_model(model: str) -> bool:
    # The free router itself and explicit :free variants have zero token price.
    return is_free_model("openrouter", model)


def _openrouter_client(settings: Any) -> dict[str, Any]:
    headers = {"X-Title": settings.openrouter_app_name}
    if settings.openrouter_site_url:
        headers["HTTP-Referer"] = settings.openrouter_site_url
    return {"base_url": settings.openrouter_base_url, "default_headers": headers}


def _openrouter_body(_request: ChatRequest, fallbacks: tuple[str, ...], settings: Any) -> dict[str, Any]:
    # OpenRouter extensions: model-level fallbacks, and usage accounting so each response reports its cost.
    extra: dict[str, Any] = {"usage": {"include": True}}
    if fallbacks:
        extra["models"] = list(fallbacks)
    return {"max_tokens": settings.openrouter_max_tokens, "extra_body": extra}


OPENAI = Preset("openai", "OpenAI", "OPENAI_API_KEY is missing: add your OpenAI API key in Settings")
OPENROUTER = Preset(
    "openrouter", "OpenRouter", "OPENROUTER_API_KEY is missing: add your OpenRouter API key in Settings",
    json_instruction=True, reports_cost=True, names_stage=True, client_options=_openrouter_client,
    body=_openrouter_body,
    fallback_models=lambda s: [m.strip() for m in s.openrouter_fallback_models.split(",") if m.strip()])

PRESETS = {preset.name: preset for preset in (OPENAI, OPENROUTER)}
