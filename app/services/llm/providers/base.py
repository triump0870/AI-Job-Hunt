"""The provider port: what the LLM layer asks of any provider, and how a provider answers or fails.

An adapter turns a ChatRequest into one provider's wire format and its answer into a ChatResponse. It decides nothing:
which model, which backups, whether to escalate and what to record belong to app.services.llm.client. Unknown facts
stay None; an adapter never guesses them.

    check(request)  refuses a request that must not be sent (missing key, a paid model under the free-only guard)
    chat(request)   sends it once
    embed(request)  vectors, in the order of the texts

Every failure is a ProviderError with a kind. RateLimitedCooldown passes through: nothing was sent.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Protocol

from app.services.llm_telemetry import Usage

NOT_CONFIGURED = "NOT_CONFIGURED"  # refused here, before anything was sent
AUTH = "AUTH"
RATE_LIMIT = "RATE_LIMIT"
TIMEOUT = "TIMEOUT"
TOO_LARGE = "TOO_LARGE"  # larger than the model's context window
MODEL_MISSING = "MODEL_MISSING"  # the provider does not serve this model, or not on this route
REJECTED = "REJECTED"
UNREACHABLE = "UNREACHABLE"  # no connection to it at all: no other model answers either
FAILED = "FAILED"  # an outage, or anything the provider did not explain

CONTEXT_OVERFLOW = re.compile(r"context[_ ]length|context window|maximum context|prompt is too long|too many tokens", re.IGNORECASE)
JSON_INSTRUCTION = "\nReturn only valid JSON. No markdown fences."


class ProviderError(RuntimeError):
    def __init__(self, kind: str, message: str, *, http_status: int | None = None, rate_limit: Any = None,
                 request_id: str | None = None):
        super().__init__(message)
        self.kind, self.http_status, self.request_id = kind, http_status, request_id
        self.rate_limit = rate_limit  # a 429's reading (app.services.rate_limits), when the adapter made one


@dataclass(frozen=True)
class ChatRequest:
    model: str
    system: str
    user: str
    timeout: int
    task: str = "default"  # the prompt's stage; the mock answers by it
    params: dict[str, Any] = field(default_factory=dict)  # generation settings, already checked against the model
    telemetry: dict[str, Any] = field(default_factory=dict)  # for the external-call row; never sent
    require_free: bool = False


@dataclass
class ChatResponse:
    text: str = ""
    model: str | None = None  # what the provider says answered; None when it does not say
    usage: Usage | None = None
    service_tier: str | None = None
    request_id: str | None = None  # the external_api_request_logs row, when the adapter's client wrote it
    latency_ms: int | None = None
    generation_id: str | None = None  # OpenRouter's own id for the request
    # The answer had no readable message. Kept, not raised, so what the provider did report is still recorded.
    problem: Exception | None = None


@dataclass(frozen=True)
class EmbedRequest:
    model: str
    texts: list[str]
    dimensions: int
    timeout: int
    operation: str = "embed_documents"
    telemetry: dict[str, Any] = field(default_factory=dict)
    require_free: bool = False


@dataclass
class EmbedResponse:
    vectors: list[list[float]]
    model: str | None = None
    input_tokens: int | None = None
    latency_ms: int | None = None
    request_id: str | None = None


class ChatProvider(Protocol):
    name: str

    def enforcement(self, params: dict[str, Any], has_contract: bool) -> str:
        """How this request's answer is held to JSON (LLMRequestLog.schema_enforcement)."""

    def check(self, request: ChatRequest) -> None: ...

    def chat(self, request: ChatRequest) -> ChatResponse: ...


class EmbeddingProvider(Protocol):
    def embed(self, request: EmbedRequest) -> EmbedResponse: ...


def as_int(value: Any) -> int | None:
    return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def as_text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None
