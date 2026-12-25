"""A LiteLLM proxy: OpenAI-shaped requests over the instrumented client (app.services.litellm_client), plus what only
LiteLLM has: `metadata` in the body, and the x-litellm-* facts on every answer.

One request asks one model once: `num_retries` is always 0 and no `fallbacks` are sent, because retries and backups
are Job Hunt OS's (app.services.llm.client). Fallbacks somebody configured in LiteLLM itself still work, and an answer
that came from one says so (x-litellm-attempted-fallbacks)."""
from __future__ import annotations

import logging
import re
from typing import Any

from app.services import rate_limits
from app.services.external_api import RateLimitedCooldown
from app.services.litellm_client import (
    LiteLLMAPI,
    LiteLLMAuthError,
    LiteLLMError,
    LiteLLMRejected,
    LiteLLMUnavailable,
    LiteLLMUnsupported,
)
from app.services.llm.providers import base
from app.services.llm.providers.base import (
    ChatRequest,
    ChatResponse,
    EmbedRequest,
    EmbedResponse,
    ProviderError,
    as_int,
    as_text,
)
from app.services.llm.providers.openai_compatible import messages
from app.services.llm_telemetry import Usage

log = logging.getLogger("jobhunt.llm")
UNKNOWN_MODEL = re.compile(r"invalid model|model not found|no deployments|not allowed to access model", re.IGNORECASE)


def chat_error(model: str, exc: LiteLLMError) -> ProviderError:
    """A failed completion by kind. Unlike embed_error it also reads the message: the proxy answers for providers
    whose own refusals reach us only as text."""
    text, status, limit = str(exc), exc.http_status, exc.rate_limit
    detail = f"LiteLLM request failed for model={model}: {text}"
    kind = base.FAILED
    if isinstance(exc, LiteLLMAuthError):
        kind, detail = base.AUTH, f"LiteLLM refused the API key saved in AI Orchestration → Models: {text}"
    elif status == 429:
        kind = base.RATE_LIMIT
        if getattr(limit, "kind", None) == rate_limits.TOO_LARGE:
            # larger than the model's whole per-minute limit (Groq): no wait makes it fit, so it is never retried
            detail += (" — waiting cannot help: shorten the prompt (a prompt token budget) or use a model with a "
                       "higher limit")
    elif status in (408, 504) or "did not answer in time" in text or "Timeout" in text:
        kind = base.TIMEOUT
    elif status == 413 or base.CONTEXT_OVERFLOW.search(text):
        kind = base.TOO_LARGE
    elif isinstance(exc, LiteLLMUnsupported) or (isinstance(exc, LiteLLMRejected) and UNKNOWN_MODEL.search(text)):
        kind = base.MODEL_MISSING
    elif isinstance(exc, LiteLLMUnavailable) and status is None:
        kind = base.UNREACHABLE
    return ProviderError(kind, detail, http_status=status, rate_limit=limit)


def embed_error(exc: LiteLLMError) -> ProviderError:
    kind = (base.AUTH if isinstance(exc, LiteLLMAuthError) else base.MODEL_MISSING if isinstance(exc, LiteLLMUnsupported)
            else base.FAILED if not isinstance(exc, LiteLLMRejected)
            else base.RATE_LIMIT if exc.http_status == 429 else base.REJECTED)
    return ProviderError(kind, str(exc), http_status=exc.http_status, rate_limit=exc.rate_limit)


def usage_of(usage: Any, reported_cost: float | None) -> Usage | None:
    """Token usage from the answer's JSON; the cost is what the gateway itself reported, if anything."""
    if not isinstance(usage, dict) or as_int(usage.get("prompt_tokens")) is None:
        return None
    prompt = as_int(usage["prompt_tokens"])
    cached = as_int((usage.get("prompt_tokens_details") or {}).get("cached_tokens"))
    return Usage(input_tokens=prompt, output_tokens=as_int(usage.get("completion_tokens")), cache_read_tokens=cached,
                 uncached_input_tokens=prompt - (cached or 0), reported_cost=reported_cost,
                 reasoning_tokens=as_int((usage.get("completion_tokens_details") or {}).get("reasoning_tokens")))


def timings(facts: dict[str, Any]) -> tuple[int | None, int | None]:
    """(gateway overhead, the model call's own duration) in ms. The second is what LiteLLM spent on the request minus
    its overhead; when either header is absent it stays unknown (never inferred from our wall-clock latency)."""
    own = None
    try:
        overhead, total = facts.get("overhead_duration_ms"), facts.get("response_duration_ms")
        if overhead is None or overhead < 0:
            return None, None
        own = int(overhead)
        return own, int(total - overhead) if total is not None and total >= overhead else None
    except Exception:
        log.warning("could not read gateway timings", exc_info=True)
        return own, None


class LiteLLM:
    name = "litellm"

    def __init__(self, base_url: str, api_key: str | None, user_id: int | None):
        self.base_url, self.api_key, self.user_id = base_url, api_key, user_id

    def enforcement(self, has_contract: bool) -> str:
        return "json_mode"

    def accept(self, params: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
        return params, []  # `drop_params` lets the proxy drop what a provider cannot take

    def check(self, request: ChatRequest) -> None:
        pass

    def chat(self, request: ChatRequest) -> ChatResponse:
        body: dict[str, Any] = {"model": request.model, "messages": messages(request, json_instruction=True),
                                **request.params, "timeout": request.timeout, "num_retries": 0}
        if request.metadata is not None:
            body["metadata"] = request.metadata
        with LiteLLMAPI(self.base_url, self.api_key, user_id=self.user_id, service="llm",
                        timeout=request.timeout + 15) as api:  # LiteLLM gives up first, and says why
            try:
                chat = api.chat(body, metadata={k: v for k, v in request.telemetry.items() if v is not None})
            except RateLimitedCooldown:
                raise
            except LiteLLMError as exc:
                error = chat_error(request.model, exc)
                error.request_id = api.client.last_request_id
                raise error from exc
        facts = chat.litellm
        answer = chat.body if isinstance(chat.body, dict) else {}
        choice = (answer.get("choices") or [{}])[0] or {}
        overhead, generation = timings(facts)
        fallbacks = facts.get("attempted_fallbacks")
        return ChatResponse(
            text=(choice.get("message") or {}).get("content") or "{}",
            model=facts.get("model_name") or as_text(answer.get("model")),
            usage=usage_of(answer.get("usage"), facts.get("response_cost")),
            service_tier=as_text(answer.get("service_tier")), request_id=chat.request_id, latency_ms=chat.latency_ms,
            call_id=facts.get("call_id"), model_group=facts.get("model_group"),
            fallback_used=fallbacks > 0 if fallbacks is not None else None,
            overhead_ms=overhead, generation_ms=generation)

    def embed(self, request: EmbedRequest) -> EmbedResponse:
        try:
            with LiteLLMAPI(self.base_url, self.api_key, user_id=self.user_id, service="embedding",
                            timeout=request.timeout) as api:
                answer = api.embeddings(request.model, request.texts, operation=request.operation,
                                        timeout=request.timeout,
                                        metadata={"dimensions": request.dimensions, **request.telemetry})
        except LiteLLMError as exc:
            raise embed_error(exc) from exc
        return EmbedResponse(answer.vectors, model=answer.litellm.get("model_name") or answer.model,
                             input_tokens=answer.input_tokens, latency_ms=answer.latency_ms,
                             request_id=answer.request_id)
