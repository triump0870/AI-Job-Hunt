"""The LLM layer: every AI request goes to OpenRouter with the account's own key, or to the no-cost mock.

The worker's model, backups and generation settings come from AI Orchestration → Models & routing
(app.services.model_resolution), never from a name in code.

    client.py     LLMClient: the worker's model, its backups, escalation, telemetry
    providers/    the port (base.py), OpenRouter's wire format (openrouter.py) and the mock (mock.py)
    output.py     model text → JSON object → output contract
    errors.py     the typed failures below

Every request goes through `LLMClient._generate`, which records telemetry (app.services.llm_telemetry): tokens,
context size, latency, estimated cost, errors and structured-output validity. Services never add monitoring code;
they may pass an `LLMCall` saying which job or application the request is for, the attempt number, and a validator.

Failures are typed so workers can decide what to do without reading error text:

* LLMConfigError: missing key, unsupported provider, or a paid model while OPENROUTER_REQUIRE_FREE is on.
  Raised before any network call; retrying cannot help until the settings change.
* LLMTimeoutError / LLMRateLimitError: the provider was slow or throttled; worth retrying later.
* LLMContextOverflowError: the prompt does not fit the model's context window.
* LLMResponseError: the model answered, but not with a JSON object.
* LLMSchemaError: the model answered with JSON that does not match the worker's output contract (app.prompts.contracts),
  including JSON in another worker's shape (POSSIBLE_CROSS_WORKER_OUTPUT).
* LLMError: any other provider failure (outage, 5xx, connection error).

Structured output:

    model answer → JSON object → the prompt's output contract (unknown fields rejected) → the service's own validator
    → LLMResult.validated

A contract failure is retried once with a short schema correction appended to the same request (unless it was
already escalated to a stronger model); a second failure reaches the caller. Missing fields are never inferred.
How the contract was enforced is recorded per request (`schema_enforcement`): json_mode
(JSON only, the contract checked here), prompt_only, or none.
"""
from __future__ import annotations

from app.services.llm.client import LLMClient, LLMResult
from app.services.llm.errors import (
    LLMConfigError,
    LLMContextOverflowError,
    LLMError,
    LLMRateLimitError,
    LLMResponseError,
    LLMSchemaError,
    LLMTimeoutError,
    error_type,
)
from app.services.llm_telemetry import LLMCall

__all__ = ["LLMCall", "LLMClient", "LLMConfigError", "LLMContextOverflowError", "LLMError", "LLMRateLimitError",
           "LLMResponseError", "LLMResult", "LLMSchemaError", "LLMTimeoutError", "error_type"]
