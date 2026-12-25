"""Any provider that speaks OpenAI's chat completions, through the OpenAI SDK. What differs is in presets.py."""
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
from app.services.llm.providers.presets import Preset, is_free_openrouter_model
from app.services.llm_telemetry import Usage


def messages(request: ChatRequest, *, json_instruction: bool) -> list[dict[str, str]]:
    return [{"role": "system", "content": request.system + (base.JSON_INSTRUCTION if json_instruction else "")},
            {"role": "user", "content": request.user}]


def usage_of(response: Any) -> Usage | None:
    usage = getattr(response, "usage", None)
    prompt = as_int(getattr(usage, "prompt_tokens", None))
    if usage is None or prompt is None:
        return None
    cached = as_int(getattr(getattr(usage, "prompt_tokens_details", None), "cached_tokens", None))
    extra = getattr(usage, "model_extra", None) or {}
    cost = getattr(usage, "cost", None) if getattr(usage, "cost", None) is not None else extra.get("cost")
    return Usage(input_tokens=prompt, output_tokens=as_int(getattr(usage, "completion_tokens", None)),
                 cache_read_tokens=cached, uncached_input_tokens=prompt - (cached or 0),
                 reported_cost=float(cost) if isinstance(cost, (int, float)) else None,
                 reasoning_tokens=as_int(getattr(getattr(usage, "completion_tokens_details", None),
                                                 "reasoning_tokens", None)))


class OpenAICompatible:
    def __init__(self, preset: Preset, api_key: str | None, settings: Any):
        self.preset, self.api_key, self.settings = preset, api_key, settings
        self.name = preset.name

    def enforcement(self, has_contract: bool) -> str:
        return "json_mode"  # not a JSON Schema: support varies by model, and the contract is always checked here

    def _fallbacks(self, request: ChatRequest) -> tuple[str, ...]:
        models = dict.fromkeys([*request.fallbacks, *self.preset.fallback_models(self.settings)])
        return tuple(m for m in models if m != request.model)

    def check(self, request: ChatRequest) -> None:
        if not self.api_key:
            raise ProviderError(base.NOT_CONFIGURED, self.preset.missing_key)
        if not request.require_free:
            return
        # Avoid accidental spend when the user intends to run on free inference: every model that could answer.
        paid = [m for m in (request.model, *self._fallbacks(request)) if not is_free_openrouter_model(m)]
        if paid:
            raise ProviderError(base.NOT_CONFIGURED,
                                "OPENROUTER_REQUIRE_FREE=true but paid/non-free model(s) were configured: "
                                + ", ".join(paid) + ". Use openrouter/free or a :free model, or turn off the "
                                "free-only guard in Settings.")

    def chat(self, request: ChatRequest) -> ChatResponse:
        from openai import OpenAI

        client = OpenAI(api_key=self.api_key, timeout=request.timeout, max_retries=request.retries,
                        **self.preset.client_options(self.settings))
        try:
            answer = client.chat.completions.create(
                model=request.model, messages=messages(request, json_instruction=self.preset.json_instruction),
                response_format={"type": "json_object"}, **request.params,
                **self.preset.body(request, self._fallbacks(request), self.settings))
        except Exception as exc:
            label = f"{self.preset.label} (task={request.task})" if self.preset.names_stage else self.preset.label
            raise base.sdk_error(label, request.model, exc) from exc
        response = ChatResponse(model=as_text(getattr(answer, "model", None)), usage=usage_of(answer),
                                service_tier=as_text(getattr(answer, "service_tier", None)))
        if response.usage and not self.preset.reports_cost:
            response.usage.reported_cost = None
        try:
            response.text = answer.choices[0].message.content or "{}"
        except (AttributeError, IndexError, TypeError) as exc:
            response.problem = exc
        return response
