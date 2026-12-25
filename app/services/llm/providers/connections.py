"""Providers an account reaches through a saved connection (app.services.ai_connections): an address, a key, and a
preset saying what is special about them. A new OpenAI-compatible provider is an entry in CONNECTION_PRESETS.

One request asks one model once: retries and backups belong to app.services.llm.client."""
from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import httpx

from app.services import rate_limits
from app.services.external_api import (
    RateLimitedCooldown,
    external_client,
    external_operation,
)
from app.services.llm.providers import base
from app.services.llm.providers.anthropic import AnthropicProvider
from app.services.llm.providers.base import (
    ChatProvider,
    ChatRequest,
    ChatResponse,
    ProviderError,
    as_int,
    as_text,
)
from app.services.llm.providers.litellm import LiteLLM, usage_of
from app.services.llm.providers.openai_compatible import messages
from app.services.llm.providers.presets import is_free_openrouter_model
from app.services.redaction import redact_text

ANTHROPIC_VERSION = "2023-06-01"
UNKNOWN_MODEL = re.compile(r"model[_ ]not[_ ]found|not a valid model|invalid model|no such model|"
                           r"model\b.{0,200}\b(?:does not exist|not found)", re.IGNORECASE)
# Tests replace the network with an httpx.MockTransport; the instrumented client is kept.
_transport: httpx.BaseTransport | None = None


def use_transport(transport: httpx.BaseTransport | None) -> None:
    global _transport
    _transport = transport


@dataclass(frozen=True)
class ConnectionPreset:
    name: str  # also the provider recorded with every request, which prices it
    label: str
    default_url: str | None = None  # None: the person must give one
    key_required: bool = False
    max_tokens_field: str = "max_tokens"
    reports_cost: bool = False
    key_check: str | None = None  # a path that needs the key, when the model list does not


CONNECTION_PRESETS = {p.name: p for p in (
    ConnectionPreset("openrouter", "OpenRouter", "https://openrouter.ai/api/v1", key_required=True,
                     reports_cost=True, key_check="/key"),
    ConnectionPreset("openai", "OpenAI", "https://api.openai.com/v1", key_required=True,
                     max_tokens_field="max_completion_tokens"),
    ConnectionPreset("anthropic", "Anthropic", "https://api.anthropic.com", key_required=True),
    ConnectionPreset("litellm", "LiteLLM"),
    # Ollama, Groq, vLLM, LM Studio: anything that speaks OpenAI's chat completions.
    ConnectionPreset("custom", "OpenAI-compatible"),
)}


@dataclass(frozen=True)
class Connection:
    """A saved connection ready to use. `api_key` never reaches a log: repr leaves it out."""

    id: int
    name: str
    preset: str
    base_url: str
    api_key: str | None = None

    def __repr__(self) -> str:
        return f"Connection(id={self.id}, name={self.name!r}, preset={self.preset!r})"


def clean_url(value: str | None) -> str | None:
    """An http(s) address without a trailing slash, or None. An address may not carry a login, query or fragment."""
    clean = (value or "").strip().rstrip("/")
    try:
        parts = urlsplit(clean)
        if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password:
            return None
        parts.port  # noqa: B018  raises when it is not a number
    except ValueError:
        return None
    return None if parts.query or parts.fragment else clean


def _message(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return redact_text(response.text[:300], 300) or ""
    detail = body.get("error") or body.get("detail") or body.get("message") if isinstance(body, dict) else body
    if isinstance(detail, dict):
        detail = detail.get("message") or detail
    return redact_text(str(detail), 300) or ""


def _failure(label: str, model: str, status: int | None, text: str, limit: Any = None) -> ProviderError:
    kind = (base.AUTH if status == 401
            else base.RATE_LIMIT if status == 429
            else base.TIMEOUT if status in (408, 504)
            else base.TOO_LARGE if status == 413 or base.CONTEXT_OVERFLOW.search(text)
            else base.MODEL_MISSING if status == 404 or (status == 400 and UNKNOWN_MODEL.search(text))
            else base.FAILED)
    detail = (f"{label} refused the API key: {text}" if kind == base.AUTH
              else f"{label} request failed for model={model}: {text or f'HTTP {status}'}")
    return ProviderError(kind, detail, http_status=status, rate_limit=limit)


class OpenAICompatibleConnection:
    def __init__(self, connection: Connection, user_id: int | None, settings: Any):
        self.connection, self.user_id, self.settings = connection, user_id, settings
        self.preset = CONNECTION_PRESETS[connection.preset]
        self.name = self.preset.name
        self.label = connection.name

    def enforcement(self, has_contract: bool) -> str:
        return "json_mode"

    def accept(self, params: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
        """The settings this provider takes, and the names of those it does not."""
        out = {k: v for k, v in params.items() if k != "drop_params"}  # LiteLLM's own
        if "max_tokens" in out:
            out[self.preset.max_tokens_field] = out.pop("max_tokens")
        return out, []

    def check(self, request: ChatRequest) -> None:
        if self.preset.key_required and not self.connection.api_key:
            raise ProviderError(base.NOT_CONFIGURED, f"{self.label} has no API key: add one to the connection")
        if self.name == "openrouter" and request.require_free and not is_free_openrouter_model(request.model):
            raise ProviderError(base.NOT_CONFIGURED, f"{request.model} is not free and the free-only guard is on")

    def _headers(self) -> dict[str, str]:
        headers = {"Authorization": f"Bearer {self.connection.api_key}"} if self.connection.api_key else {}
        if self.name == "openrouter":
            headers["X-Title"] = self.settings.openrouter_app_name
            if self.settings.openrouter_site_url:
                headers["HTTP-Referer"] = self.settings.openrouter_site_url
        return headers

    def _client(self, timeout: float, service: str) -> Any:
        return _client(self.connection, self.user_id, self._headers(), timeout, service)

    def _extra(self, params: dict[str, Any]) -> dict[str, Any]:
        if self.name != "openrouter":
            return {}
        extra: dict[str, Any] = {"usage": {"include": True}}  # each answer then reports its cost
        if "max_tokens" not in params and self.settings.openrouter_max_tokens:
            extra["max_tokens"] = self.settings.openrouter_max_tokens
        return extra

    def chat(self, request: ChatRequest) -> ChatResponse:
        body = {"model": request.model, "messages": messages(request, json_instruction=True), **request.params,
                **self._extra(request.params)}
        metadata = {k: v for k, v in request.telemetry.items() if v is not None}
        started = time.monotonic()
        with self._client(request.timeout, "llm") as client:
            try:
                response = client.request("POST", "/chat/completions", json=body, extensions={
                    "operation": "chat_completion", "metadata": metadata})
            except RateLimitedCooldown:
                raise
            except httpx.HTTPError as exc:
                timed_out = isinstance(exc, httpx.TimeoutException)
                raise ProviderError(
                    base.TIMEOUT if timed_out else base.UNREACHABLE,
                    f"{self.label} {'did not answer in time' if timed_out else 'is unreachable'} "
                    f"({type(exc).__name__})", request_id=client.last_request_id) from exc
        row = response.extensions.get("jobhunt_request_id")
        if response.status_code >= 300:
            limit = rate_limits.classify(response.text, response.headers) if response.status_code == 429 else None
            error = _failure(self.label, request.model, response.status_code, _message(response), limit)
            error.request_id = row
            raise error
        try:
            answer = response.json()
        except ValueError as exc:
            raise ProviderError(base.FAILED, f"{self.label} returned a non-JSON answer", request_id=row,
                                http_status=response.status_code) from exc
        answer = answer if isinstance(answer, dict) else {}
        problem = answer.get("error")
        if problem and not answer.get("choices"):  # OpenRouter reports an upstream failure inside a 200
            code = as_int(problem.get("code")) if isinstance(problem, dict) else None
            error = _failure(self.label, request.model, code, _message(response),
                             rate_limits.classify(response.text, response.headers) if code == 429 else None)
            error.request_id = row
            raise error
        usage = answer.get("usage") if isinstance(answer.get("usage"), dict) else {}
        cost = usage.get("cost") if self.preset.reports_cost else None
        out = ChatResponse(
            model=as_text(answer.get("model")), service_tier=as_text(answer.get("service_tier")), request_id=row,
            usage=usage_of(usage, float(cost) if isinstance(cost, (int, float)) else None),
            latency_ms=int((time.monotonic() - started) * 1000))
        try:
            out.text = answer["choices"][0]["message"]["content"] or "{}"
        except (KeyError, IndexError, TypeError) as exc:
            out.problem = exc
        return out


class AnthropicConnection(AnthropicProvider):
    """The native adapter at a saved address. The SDK owns its transport, so the external-call row is opened here."""

    def __init__(self, connection: Connection, user_id: int | None):
        super().__init__(connection.api_key, connection.base_url.removesuffix("/v1"))
        self.connection, self.user_id = connection, user_id

    def accept(self, params: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
        kept = {k: v for k, v in params.items() if k in ("temperature", "max_tokens")}
        return kept, sorted(set(params) - set(kept) - {"drop_params"})

    def check(self, request: ChatRequest) -> None:
        if not self.api_key:
            raise ProviderError(base.NOT_CONFIGURED,
                                f"{self.connection.name} has no API key: add one to the connection")

    def chat(self, request: ChatRequest) -> ChatResponse:
        started = time.monotonic()
        with external_operation("ANTHROPIC", service="llm", operation="chat_completion", user_id=self.user_id,
                                metadata={k: v for k, v in request.telemetry.items() if v is not None}) as call:
            try:
                response = super().chat(request)
            except ProviderError as exc:
                call.http_status_code, exc.request_id = exc.http_status, call.request_id
                if exc.http_status == 401:
                    exc.kind = base.AUTH
                elif exc.http_status == 404:
                    exc.kind = base.MODEL_MISSING
                elif exc.http_status is None and type(exc.__cause__).__name__ == "APIConnectionError":
                    exc.kind = base.UNREACHABLE
                raise
        response.request_id = call.request_id
        response.latency_ms = int((time.monotonic() - started) * 1000)
        return response


def _client(connection: Connection, user_id: int | None, headers: dict[str, str], timeout: float,
            service: str) -> Any:
    extra = {"transport": _transport} if _transport is not None else {}
    return external_client(connection.preset.upper(), service=service, operation="request", user_id=user_id,
                           timeout=timeout, headers=headers, base_url=connection.base_url, **extra)


def connected(connection: Connection, user_id: int | None, settings: Any) -> ChatProvider:
    if connection.preset == "litellm":
        return LiteLLM(connection.base_url, connection.api_key, user_id)
    if connection.preset == "anthropic":
        return AnthropicConnection(connection, user_id)
    return OpenAICompatibleConnection(connection, user_id, settings)


def list_models(connection: Connection, user_id: int | None, settings: Any, timeout: float = 20) -> dict[str, Any]:
    """The provider's own model list, as it sent it ({"data": [...]}). Checks the key too. Makes no model call."""
    preset = CONNECTION_PRESETS[connection.preset]
    if preset.key_required and not connection.api_key:
        raise ProviderError(base.NOT_CONFIGURED, f"{connection.name} has no API key")
    headers, prefix = OpenAICompatibleConnection(connection, user_id, settings)._headers(), ""
    if connection.preset == "anthropic":
        headers = {"x-api-key": connection.api_key or "", "anthropic-version": ANTHROPIC_VERSION}
    if connection.preset in ("anthropic", "litellm") and not connection.base_url.endswith("/v1"):
        prefix = "/v1"
    with _client(connection, user_id, headers, timeout, "discovery") as client:
        try:
            for path in filter(None, (preset.key_check, f"{prefix}/models")):
                response = client.request("GET", path, extensions={"operation": "list_models"})
                if response.status_code >= 300:
                    raise _failure(connection.name, "(model list)", response.status_code, _message(response))
        except RateLimitedCooldown:
            raise
        except httpx.HTTPError as exc:
            raise ProviderError(base.UNREACHABLE, f"{connection.name} is unreachable ({type(exc).__name__})") from exc
    try:
        body = response.json()
    except ValueError as exc:
        raise ProviderError(base.FAILED, f"{connection.name} returned a model list that is not JSON") from exc
    if not isinstance(body, dict) or not isinstance(body.get("data"), list):
        raise ProviderError(base.FAILED, f"{connection.name} did not return a model list")
    return body
