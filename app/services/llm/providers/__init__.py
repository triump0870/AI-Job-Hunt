"""Adapters, one per way of talking to a provider. The port they implement is in base.py."""
from __future__ import annotations

from typing import Any

from app.services.llm.providers.anthropic import AnthropicProvider
from app.services.llm.providers.base import NOT_CONFIGURED, ChatProvider, ProviderError
from app.services.llm.providers.connections import connected
from app.services.llm.providers.gemini import Gemini
from app.services.llm.providers.litellm import LiteLLM
from app.services.llm.providers.mock import Mock
from app.services.llm.providers.openai_compatible import OpenAICompatible
from app.services.llm.providers.presets import PRESETS

__all__ = ["LiteLLM", "Mock", "connected", "direct"]


def direct(provider: str, keys: dict[str, str | None], settings: Any) -> ChatProvider:
    """The adapter for a provider the account calls itself, with its own key."""
    if provider in PRESETS:
        return OpenAICompatible(PRESETS[provider], keys.get(provider), settings)
    if provider == "anthropic":
        return AnthropicProvider(keys.get(provider))
    if provider == "gemini":
        return Gemini(keys.get(provider))
    if provider == "mock":
        return Mock()
    raise ProviderError(NOT_CONFIGURED, f"Unsupported LLM_PROVIDER={provider}")
