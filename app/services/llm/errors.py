"""The typed failures workers act on (what each one means: app.services.llm)."""
from __future__ import annotations

from typing import Any

from app.services.external_api import RateLimitedCooldown
from app.services.llm.providers import base


class LLMError(RuntimeError):
    kind: str | None = None  # the provider's failure (providers.base), None when the provider was not the problem
    http_status: int | None = None


class LLMConfigError(LLMError):
    """The configured provider cannot be called as set up."""


class LLMTimeoutError(LLMError):
    pass


class LLMRateLimitError(LLMError):
    """A 429. `rate_limit` says what kind and, when the provider named it, when it clears (app.services.rate_limits)."""

    def __init__(self, *args: Any, rate_limit: Any = None, held_seconds: int | None = None):
        super().__init__(*args)
        if rate_limit is None and args:
            from app.services import rate_limits

            rate_limit = rate_limits.classify(str(args[0]))
        self.rate_limit = rate_limit
        # Set when token pacing held the request (app.services.token_pacing): nothing was sent, and the model's
        # token window resets in this many seconds. Queued workers wait for it without spending an attempt.
        self.held_seconds = held_seconds


class LLMContextOverflowError(LLMError):
    """The request is larger than the model's context window."""


class LLMResponseError(LLMError):
    """The provider answered, but the answer is not a usable JSON object."""
    reason = "INVALID_JSON"


class LLMSchemaError(LLMResponseError):
    """Valid JSON that does not match the worker's output contract. `reason` is WRONG_OUTPUT_SCHEMA, or
    POSSIBLE_CROSS_WORKER_OUTPUT when its fields belong to another worker (`looks_like` names which)."""

    def __init__(self, contract: str, reason: str, problems: list[str], looks_like: str | None = None):
        self.contract, self.reason, self.problems, self.looks_like = contract, reason, problems, looks_like
        detail = f" (looks like {looks_like} output)" if looks_like else ""
        super().__init__(f"{reason}: the answer does not match {contract}{detail}: " + "; ".join(problems))


# What a provider's failure means to a worker. Anything else is a plain LLMError.
BY_KIND: dict[str, type[LLMError]] = {
    base.NOT_CONFIGURED: LLMConfigError, base.AUTH: LLMConfigError, base.MODEL_MISSING: LLMConfigError,
    base.TIMEOUT: LLMTimeoutError, base.TOO_LARGE: LLMContextOverflowError,
}


def from_provider(error: base.ProviderError) -> LLMError:
    """An adapter's failure as the typed error workers already understand, with the same message."""
    failure = (LLMRateLimitError(str(error), rate_limit=error.rate_limit) if error.kind == base.RATE_LIMIT
               else BY_KIND.get(error.kind, LLMError)(str(error)))
    failure.kind, failure.http_status = error.kind, error.http_status
    return failure


def provider_error(provider: str, model: str, exc: Exception) -> LLMError:
    """An SDK or transport exception as a typed LLMError."""
    return from_provider(base.sdk_error(provider, model, exc))


def rate_limited(waiting: RateLimitedCooldown) -> LLMRateLimitError:
    return LLMRateLimitError(str(waiting), held_seconds=waiting.retry_after_seconds if waiting.paced else None)


def unavailable(exc: BaseException) -> bool:
    """The model never gave an answer (throttled, held, timed out, unreachable) — as opposed to giving a bad one or
    our own configuration being wrong."""
    if isinstance(exc, RateLimitedCooldown):
        return True
    return isinstance(exc, LLMError) and not isinstance(exc, (LLMResponseError, LLMConfigError,
                                                              LLMContextOverflowError))


# Failures another model may not share. Not among them: a refused key and an unreachable provider (every model behind
# it fails the same way), and an answer that arrived but was bad (that is quality escalation's).
MODEL_FAILURES = (base.RATE_LIMIT, base.TIMEOUT, base.TOO_LARGE, base.MODEL_MISSING, base.FAILED)


def try_a_backup(exc: BaseException) -> bool:
    """Whether the worker's next model should be asked: this one was not sent the request, or did not answer it."""
    return isinstance(exc, RateLimitedCooldown) or getattr(exc, "kind", None) in MODEL_FAILURES


def provider_down(exc: BaseException) -> bool:
    """Whether nothing behind the same connection can answer. A model on another connection still may."""
    return getattr(exc, "kind", None) in (base.UNREACHABLE, base.AUTH, base.NOT_CONFIGURED)


def try_again(exc: BaseException) -> bool:
    """Whether the same model may answer a moment later. A 429 never does: the model rests instead."""
    kind, status = getattr(exc, "kind", None), getattr(exc, "http_status", None)
    return kind in (base.TIMEOUT, base.UNREACHABLE) or (kind == base.FAILED and (status is None or status >= 500))


def standing_failure(failures: list[Exception]) -> Exception:
    """What a request whose every model failed reports: the first failure that waiting can cure, so the task is
    retried, else the first one."""
    return next((exc for exc in failures if unavailable(exc)), failures[0])


def error_type(exc: BaseException, *, validation: bool = False) -> str:
    """The Monitoring tab's failure category for an exception raised while generating."""
    if validation or (isinstance(exc, LLMSchemaError) and exc.reason != "INVALID_JSON"):
        return "SCHEMA_VALIDATION"
    return ("CONFIGURATION" if isinstance(exc, LLMConfigError) else "TIMEOUT" if isinstance(exc, (LLMTimeoutError, TimeoutError))
            else "RATE_LIMIT" if isinstance(exc, (LLMRateLimitError, RateLimitedCooldown))
            else "CONTEXT_OVERFLOW" if isinstance(exc, LLMContextOverflowError)
            else "INVALID_JSON" if isinstance(exc, LLMResponseError)
            else "PROVIDER_ERROR" if isinstance(exc, LLMError) else "OTHER")
