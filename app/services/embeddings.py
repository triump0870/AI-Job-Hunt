"""Embeddings: the one way Job Hunt OS turns text into vectors.

    EmbeddingService.for_user(db, user_id)          which model, at which vector size, from the active AI configuration
        .embed_documents(texts)  /  .embed_query(text)
        → OpenRouter POST /embeddings (app.services.llm.providers.openrouter)
        → external_api_request_logs (provider OPENROUTER, service "embedding"): latency, status, the model that
          answered, the cost OpenRouter reported (NULL when it reported none), never the text or the vectors

`LLMClient.generate_prompt` is for generation and is never used for this. The model is configuration, not code: the
EMBEDDER worker (app.services.ai_workers) is assigned an EMBEDDING model of known vector size through the normal
draft → apply flow (app.services.ai_model_config validates both). Without one, retrieval runs on full-text search
alone. An index built through another provider by an older version is rebuilt, never queried.

Every vector is checked against the configured size before anyone can store it: a model answering with another size
raises DIMENSION_MISMATCH, so vectors that cannot be compared never meet.
"""
from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol

from sqlalchemy.orm import Session

from app.settings import get_settings

if TYPE_CHECKING:
    from app.services.llm.providers.base import EmbeddingProvider

WORKER = "EMBEDDER"
# Bump when the text an index embeds per source changes (app.services.rag_index.document_text): a new index version
# is then built beside the old one, never mixed with it.
RAG_DOC_FORMAT_VERSION = "v1"
MAX_INPUT_CHARS = 4000

NOT_CONFIGURED, UNSUPPORTED_PROVIDER, DIMENSION_MISMATCH = "NOT_CONFIGURED", "UNSUPPORTED_PROVIDER", "DIMENSION_MISMATCH"
RATE_LIMITED, UNAVAILABLE, AUTH, REJECTED = "RATE_LIMITED", "UNAVAILABLE", "AUTH", "REJECTED"


class EmbeddingError(RuntimeError):
    """No vectors: `code` says why (one of the constants above). The message never holds the input text."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class EmbeddingUnavailable(EmbeddingError):
    """Embeddings cannot be made for this account at all (nothing configured, unsupported provider)."""


@dataclass(frozen=True)
class EmbeddingModel:
    provider: str
    model: str
    underlying_model: str | None
    dimensions: int
    doc_format_version: str = RAG_DOC_FORMAT_VERSION

    @property
    def identity_hash(self) -> str:
        """Two indexes may share vectors only when this is equal (same model, size and document format)."""
        raw = "|".join([self.provider, self.model, self.underlying_model or "", str(self.dimensions),
                        self.doc_format_version])
        return hashlib.sha256(raw.encode()).hexdigest()


@dataclass
class Embeddings:
    vectors: list[list[float]]
    model: str  # the configured model name
    answered_model: str | None  # what the provider says answered, when it says
    dimensions: int
    input_tokens: int | None = None
    latency_ms: int | None = None
    request_id: str | None = None
    meta: dict[str, Any] = field(default_factory=dict)


class Backend(Protocol):
    def embed(self, model: EmbeddingModel, texts: list[str], operation: str) -> Embeddings: ...


# ───────────── the provider behind it ─────────────

class ProviderBackend:
    """An adapter (app.services.llm.providers) as this service uses it: its failures become this module's codes.

    The LLM layer is imported where it is used: app.models loads this module while that layer is still loading."""

    def __init__(self, provider: EmbeddingProvider, require_free: bool = False):
        self.provider, self.require_free = provider, require_free

    def embed(self, model: EmbeddingModel, texts: list[str], operation: str) -> Embeddings:
        from app.services.external_api import RateLimitedCooldown
        from app.services.llm.providers import base

        try:
            answer = self.provider.embed(base.EmbedRequest(
                model=model.model, texts=texts, dimensions=model.dimensions, operation=operation,
                timeout=int(get_settings().rag_embed_timeout_seconds or 60), telemetry={"worker_type": WORKER},
                require_free=self.require_free))
        except RateLimitedCooldown as exc:
            raise EmbeddingError(RATE_LIMITED, f"{model.model} is cooling down after a rate limit") from exc
        except base.ProviderError as exc:
            if exc.kind == base.NOT_CONFIGURED:
                raise EmbeddingUnavailable(NOT_CONFIGURED, str(exc)) from exc
            if exc.kind == base.AUTH:
                raise EmbeddingError(AUTH, "OpenRouter refused the API key") from exc
            if exc.kind == base.MODEL_MISSING:
                raise EmbeddingUnavailable(NOT_CONFIGURED, f"OpenRouter does not serve {model.model}") from exc
            if exc.kind == base.RATE_LIMIT:
                raise EmbeddingError(RATE_LIMITED, "OpenRouter rate limited the embedding request") from exc
            if exc.http_status is not None and exc.http_status < 500:
                raise EmbeddingError(REJECTED, f"OpenRouter rejected the embedding request ({exc.http_status})") from exc
            raise EmbeddingError(UNAVAILABLE, str(exc)) from exc
        return Embeddings(vectors=answer.vectors, model=model.model, answered_model=answer.model,
                          dimensions=model.dimensions, input_tokens=answer.input_tokens,
                          latency_ms=answer.latency_ms, request_id=answer.request_id)


# ───────────── the service ─────────────

class EmbeddingService:
    def __init__(self, model: EmbeddingModel, backend: Backend, user_id: int | None = None):
        self.model, self.backend, self.user_id = model, backend, user_id

    @property
    def identity(self) -> EmbeddingModel:
        return self.model

    @classmethod
    def for_user(cls, db: Session, user_id: int) -> EmbeddingService:
        """The account's configured embedding model, or EmbeddingUnavailable saying why there is none."""
        if cls._config(db, user_id)["llm_provider"] == "mock":
            size = int(get_settings().rag_mock_dimensions or 64)
            return cls(EmbeddingModel("mock", "mock-embedding", None, size), cls._mock(), user_id)
        from app.services import model_resolution

        _version, snapshot = model_resolution.active_snapshot(user_id)
        model, _configured, note = model_resolution.resolve_model(snapshot, WORKER)
        if model is None:
            raise EmbeddingUnavailable(NOT_CONFIGURED, f"No embedding model is assigned to the Embedder ({note})")
        entry = (snapshot.get("models") or {}).get(model) or {}
        if entry.get("model_type") != "EMBEDDING":
            raise EmbeddingUnavailable(NOT_CONFIGURED, f"{model} is not configured as an embedding model")
        size = entry.get("embedding_dimensions")
        if not isinstance(size, int) or size <= 0:
            raise EmbeddingUnavailable(NOT_CONFIGURED, f"The vector size of {model} is unknown")
        return cls(EmbeddingModel("openrouter", model, None, size), cls._openrouter(db, user_id), user_id)

    @staticmethod
    def _config(db: Session, user_id: int) -> dict[str, Any]:
        from app.services.ai_config import resolve as resolve_ai_config
        from app.services.user_settings import ai_overrides

        return resolve_ai_config(get_settings(), ai_overrides(db, user_id))

    @staticmethod
    def _mock() -> ProviderBackend:
        from app.services.llm.providers.mock import Mock

        return ProviderBackend(Mock())

    @classmethod
    def _openrouter(cls, db: Session, user_id: int) -> ProviderBackend:
        from app.services.llm.providers.openrouter import MISSING_KEY, OpenRouter
        from app.services.user_settings import user_keys

        key = user_keys(db, user_id).get("openrouter")
        if not key:
            raise EmbeddingUnavailable(NOT_CONFIGURED, MISSING_KEY)
        return ProviderBackend(OpenRouter(key, user_id, get_settings()), cls._config(db, user_id)["require_free"])

    @classmethod
    def for_version(cls, db: Session, user_id: int, version: Any) -> EmbeddingService:
        """A service that embeds queries with the model an existing index version was built with — the only vectors
        that may be compared with it — whatever the configuration says now (a new model may be backfilling)."""
        model = EmbeddingModel(version.provider, version.model, version.underlying_model, version.dimensions,
                               version.doc_format_version)
        if version.provider == "mock":
            return cls(model, cls._mock(), user_id)
        if version.provider != "openrouter":
            raise EmbeddingUnavailable(UNSUPPORTED_PROVIDER, f"This index was built through {version.provider}, which "
                                                             "is no longer supported; it is rebuilt with the Embedder")
        return cls(model, cls._openrouter(db, user_id), user_id)

    def _embed(self, texts: list[str], operation: str) -> Embeddings:
        if not texts:
            return Embeddings([], self.model.model, None, self.model.dimensions)
        clean = [(t or " ")[:MAX_INPUT_CHARS] for t in texts]
        result = self.backend.embed(self.model, clean, operation)
        if len(result.vectors) != len(clean):
            raise EmbeddingError(UNAVAILABLE, f"{len(result.vectors)} vectors for {len(clean)} inputs")
        for vector in result.vectors:
            if len(vector) != self.model.dimensions:
                raise EmbeddingError(DIMENSION_MISMATCH, f"{self.model.model} returned a {len(vector)}-dimension "
                                                         f"vector; the configuration says {self.model.dimensions}")
            if not all(math.isfinite(x) for x in vector):
                raise EmbeddingError(REJECTED, f"{self.model.model} returned a vector with non-finite values")
        return result

    def embed_documents(self, texts: list[str]) -> Embeddings:
        return self._embed(texts, "embed_documents")

    def embed_query(self, text: str) -> list[float]:
        return self._embed([text], "embed_query").vectors[0]


def status(db: Session, user_id: int) -> dict[str, Any]:
    """Whether embeddings are available for the account, and the model (metadata only)."""
    try:
        service = EmbeddingService.for_user(db, user_id)
    except EmbeddingError as exc:
        return {"available": False, "code": exc.code, "reason": str(exc)}
    model = service.identity
    return {"available": True, "provider": model.provider, "model": model.model,
            "underlying_model": model.underlying_model, "dimensions": model.dimensions,
            "doc_format_version": model.doc_format_version}
