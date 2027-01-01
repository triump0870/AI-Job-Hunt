"""OpenRouter: chat completions and embeddings over the instrumented client, with the account's own key.

One request asks one model once: retries and backups belong to app.services.llm.client, so no `models` list is sent and
OpenRouter never answers from a model nobody chose. Each answer reports its own cost."""
from __future__ import annotations

import re
import time
from typing import Any

import httpx

from app.services import rate_limits
from app.services.ai_config import is_free_model
from app.services.external_api import NO_CAPTURE, RateLimitedCooldown, external_client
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
from app.services.llm_telemetry import Usage
from app.services.redaction import redact_text

MISSING_KEY = "OPENROUTER_API_KEY is missing: add your OpenRouter API key in Settings → API keys"
UNKNOWN_MODEL = re.compile(r"model[_ ]not[_ ]found|not a valid model|invalid model|no such model|no endpoints found|"
                           r"model\b.{0,200}\b(?:does not exist|not found)", re.IGNORECASE)
# Tests replace the network with an httpx.MockTransport; the instrumented client is kept.
_transport: httpx.BaseTransport | None = None


def use_transport(transport: httpx.BaseTransport | None) -> None:
    global _transport
    _transport = transport


def _message(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return redact_text(response.text[:300], 300) or ""
    detail = body.get("error") or body.get("detail") or body.get("message") if isinstance(body, dict) else body
    if isinstance(detail, dict):
        # "Provider returned error" says nothing on its own: the provider behind the model said the rest.
        upstream = detail.get("metadata") if isinstance(detail.get("metadata"), dict) else {}
        said = " — ".join(str(x) for x in (detail.get("message"), upstream.get("raw")) if x)
        detail = said or detail
    return redact_text(str(detail), 300) or ""


def _failure(model: str, status: int | None, text: str, limit: Any = None) -> ProviderError:
    kind = (base.AUTH if status == 401
            else base.RATE_LIMIT if status == 429
            else base.TIMEOUT if status in (408, 504)
            else base.TOO_LARGE if status == 413 or base.CONTEXT_OVERFLOW.search(text)
            else base.MODEL_MISSING if status == 404 or (status == 400 and UNKNOWN_MODEL.search(text))
            else base.FAILED)
    detail = (f"OpenRouter refused the API key: {text}" if kind == base.AUTH
              else f"OpenRouter request failed for model={model}: {text or f'HTTP {status}'}")
    return ProviderError(kind, detail, http_status=status, rate_limit=limit)


def _usage(usage: Any) -> Usage | None:
    """Token usage and cost as the answer states them; what it does not state stays unknown."""
    if not isinstance(usage, dict) or as_int(usage.get("prompt_tokens")) is None:
        return None
    prompt, cost = as_int(usage["prompt_tokens"]), usage.get("cost")
    cached = as_int((usage.get("prompt_tokens_details") or {}).get("cached_tokens"))
    return Usage(input_tokens=prompt, output_tokens=as_int(usage.get("completion_tokens")), cache_read_tokens=cached,
                 uncached_input_tokens=prompt - (cached or 0),
                 reported_cost=float(cost) if isinstance(cost, (int, float)) and not isinstance(cost, bool) else None,
                 reasoning_tokens=as_int((usage.get("completion_tokens_details") or {}).get("reasoning_tokens")))


class OpenRouter:
    name = "openrouter"

    def __init__(self, api_key: str | None, user_id: int | None, settings: Any):
        self.api_key, self.user_id, self.settings = api_key, user_id, settings

    def enforcement(self, params: dict[str, Any], has_contract: bool) -> str:
        """JSON mode, not a JSON Schema: support for one varies by model, and the contract is always checked here."""
        return "json_mode" if "response_format" in params else "prompt_only"

    def check(self, request: ChatRequest) -> None:
        if not self.api_key:
            raise ProviderError(base.NOT_CONFIGURED, MISSING_KEY)
        if request.require_free and not is_free_model(request.model):
            raise ProviderError(base.NOT_CONFIGURED, f"{request.model} is not free and the free-only guard is on")

    def _post(self, path: str, body: dict[str, Any], *, model: str, timeout: float, service: str,
              extensions: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
        """(the JSON answer, its external-call row). Every failure is a ProviderError that names the row."""
        with self._client(timeout, service) as client:
            try:
                response = client.request("POST", path, json=body, extensions=extensions)
            except RateLimitedCooldown:
                raise
            except httpx.HTTPError as exc:
                timed_out = isinstance(exc, httpx.TimeoutException)
                raise ProviderError(base.TIMEOUT if timed_out else base.UNREACHABLE,
                                    f"OpenRouter {'did not answer in time' if timed_out else 'is unreachable'} "
                                    f"({type(exc).__name__})", request_id=client.last_request_id) from exc
        row = response.extensions.get("jobhunt_request_id")

        def failed(status: int | None) -> ProviderError:
            limit = rate_limits.classify(response.text, response.headers) if status == 429 else None
            error = _failure(model, status, _message(response), limit)
            error.request_id = row
            return error

        if response.status_code >= 300:
            raise failed(response.status_code)
        try:
            answer = response.json()
        except ValueError as exc:
            raise ProviderError(base.FAILED, "OpenRouter returned a non-JSON answer", request_id=row,
                                http_status=response.status_code) from exc
        answer = answer if isinstance(answer, dict) else {}
        problem = answer.get("error")
        if problem and not answer.get("choices") and not answer.get("data"):  # an upstream failure inside a 200
            raise failed(as_int(problem.get("code")) if isinstance(problem, dict) else None)
        return answer, row

    def _client(self, timeout: float, service: str) -> Any:
        headers = {"X-Title": self.settings.openrouter_app_name}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        if self.settings.openrouter_site_url:
            headers["HTTP-Referer"] = self.settings.openrouter_site_url
        extra = {"transport": _transport} if _transport is not None else {}
        return external_client("OPENROUTER", service=service, operation="request", user_id=self.user_id,
                               timeout=timeout, headers=headers, base_url=self.settings.openrouter_base_url, **extra)

    def chat(self, request: ChatRequest) -> ChatResponse:
        body = {"model": request.model, "messages": [
            {"role": "system", "content": request.system + base.JSON_INSTRUCTION},
            {"role": "user", "content": request.user}], **request.params, "usage": {"include": True}}
        if "reasoning_effort" in body:
            body["reasoning"] = {"effort": body.pop("reasoning_effort")}
        if "max_tokens" not in body and self.settings.openrouter_max_tokens:
            body["max_tokens"] = self.settings.openrouter_max_tokens
        started = time.monotonic()
        answer, row = self._post("/chat/completions", body, model=request.model, timeout=request.timeout,
                                 service="llm", extensions={
                                     "operation": "chat_completion",
                                     "metadata": {k: v for k, v in request.telemetry.items() if v is not None}})
        out = ChatResponse(model=as_text(answer.get("model")), service_tier=as_text(answer.get("service_tier")),
                           request_id=row, usage=_usage(answer.get("usage")), generation_id=as_text(answer.get("id")),
                           latency_ms=int((time.monotonic() - started) * 1000))
        try:
            out.text = answer["choices"][0]["message"]["content"] or "{}"
        except (KeyError, IndexError, TypeError) as exc:
            out.problem = exc
        return out

    def embed(self, request: EmbedRequest) -> EmbedResponse:
        """Vectors for the texts, in order. Neither the texts nor the vectors are ever captured."""
        if not self.api_key:
            raise ProviderError(base.NOT_CONFIGURED, MISSING_KEY)
        if request.require_free and not is_free_model(request.model):
            raise ProviderError(base.NOT_CONFIGURED, f"{request.model} is not free and the free-only guard is on")

        def report(response: httpx.Response, call: Any) -> None:
            call.note(inputs=len(request.texts))
            try:
                answer = response.json() if response.status_code < 300 else {}
            except ValueError:
                answer = {}
            usage = _usage(answer.get("usage")) if isinstance(answer, dict) else None
            if usage is not None:
                call.note(answered_model=as_text(answer.get("model")))
                call.record_usage(cost=usage.reported_cost, source="provider_reported")

        started = time.monotonic()
        answer, row = self._post("/embeddings", {"model": request.model, "input": request.texts},
                                 model=request.model, timeout=request.timeout, service="embedding", extensions={
                                     "operation": request.operation, "on_response": report, NO_CAPTURE: True,
                                     "metadata": {"model": request.model, "dimensions": request.dimensions,
                                                  **request.telemetry}})
        rows = sorted((r for r in answer.get("data") or [] if isinstance(r, dict)), key=lambda r: r.get("index", 0))
        try:
            vectors = [[float(x) for x in r["embedding"]] for r in rows]
        except (KeyError, TypeError, ValueError) as exc:
            raise ProviderError(base.FAILED, "OpenRouter returned a vector that is not numbers", request_id=row) from exc
        if len(vectors) != len(request.texts):
            raise ProviderError(base.FAILED, f"OpenRouter returned {len(vectors)} vectors for {len(request.texts)} "
                                "inputs", request_id=row)
        usage = _usage(answer.get("usage"))
        return EmbedResponse(vectors, model=as_text(answer.get("model")),
                             input_tokens=usage.input_tokens if usage else None, request_id=row,
                             latency_ms=int((time.monotonic() - started) * 1000))
