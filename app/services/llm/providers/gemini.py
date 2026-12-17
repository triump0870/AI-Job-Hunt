"""Gemini through Google's SDK. Its OpenAI-compatible endpoint would make this a preset, once JSON output and usage
reporting there have been checked with a real key."""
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


def usage_of(answer: Any) -> Usage | None:
    meta = getattr(answer, "usage_metadata", None)
    prompt = as_int(getattr(meta, "prompt_token_count", None))
    if prompt is None:
        return None
    cached = as_int(getattr(meta, "cached_content_token_count", None))
    return Usage(input_tokens=prompt, output_tokens=as_int(getattr(meta, "candidates_token_count", None)),
                 cache_read_tokens=cached, uncached_input_tokens=prompt - (cached or 0))


class Gemini:
    name = "gemini"

    def __init__(self, api_key: str | None):
        self.api_key = api_key

    def enforcement(self, has_contract: bool) -> str:
        return "json_mode"

    def check(self, request: ChatRequest) -> None:
        if not self.api_key:
            raise ProviderError(base.NOT_CONFIGURED, "GEMINI_API_KEY is missing: add your Gemini API key in Settings")

    def chat(self, request: ChatRequest) -> ChatResponse:
        from google import genai

        client = genai.Client(api_key=self.api_key, http_options={"timeout": request.timeout * 1000})
        try:
            answer = client.models.generate_content(
                model=request.model, contents=request.user,
                config={"system_instruction": request.system, "response_mime_type": "application/json",
                        **request.params})
        except Exception as exc:
            raise base.sdk_error("Gemini", request.model, exc) from exc
        return ChatResponse(text=getattr(answer, "text", None) or "{}",
                            model=as_text(getattr(answer, "model_version", None)), usage=usage_of(answer))
