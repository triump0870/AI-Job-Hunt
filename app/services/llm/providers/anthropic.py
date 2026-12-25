"""Anthropic's Messages API. It has no JSON mode, so the prompt asks for JSON and the contract is checked here."""
from __future__ import annotations

from typing import Any

from app.services.llm.providers import base
from app.services.llm.providers.base import (
    ChatRequest,
    ChatResponse,
    ProviderError,
    as_int,
    as_text,
)
from app.services.llm_telemetry import Usage

MAX_TOKENS = 5000  # the API requires a limit


def usage_of(message: Any) -> Usage | None:
    usage = getattr(message, "usage", None)
    uncached = as_int(getattr(usage, "input_tokens", None))
    if uncached is None:
        return None
    read = as_int(getattr(usage, "cache_read_input_tokens", None))
    write = as_int(getattr(usage, "cache_creation_input_tokens", None))
    return Usage(input_tokens=uncached + (read or 0) + (write or 0),
                 output_tokens=as_int(getattr(usage, "output_tokens", None)), cache_read_tokens=read,
                 cache_write_tokens=write, uncached_input_tokens=uncached)


class AnthropicProvider:
    name = "anthropic"

    def __init__(self, api_key: str | None, base_url: str | None = None):
        self.api_key, self.base_url = api_key, base_url

    def enforcement(self, has_contract: bool) -> str:
        return "prompt_only"

    def check(self, request: ChatRequest) -> None:
        if not self.api_key:
            raise ProviderError(base.NOT_CONFIGURED,
                                "ANTHROPIC_API_KEY is missing: add your Anthropic API key in Settings")

    def chat(self, request: ChatRequest) -> ChatResponse:
        from anthropic import Anthropic

        client = Anthropic(api_key=self.api_key, timeout=request.timeout, max_retries=request.retries,
                           **({"base_url": self.base_url} if self.base_url else {}))
        try:
            message = client.messages.create(**{
                "model": request.model, "max_tokens": MAX_TOKENS, "system": request.system + base.JSON_INSTRUCTION,
                "messages": [{"role": "user", "content": request.user}], **request.params})
        except Exception as exc:
            raise base.sdk_error("Anthropic", request.model, exc) from exc
        response = ChatResponse(model=as_text(getattr(message, "model", None)), usage=usage_of(message))
        try:
            response.text = "".join(getattr(block, "text", "") for block in message.content)
        except (AttributeError, TypeError) as exc:
            response.problem = exc
        return response
