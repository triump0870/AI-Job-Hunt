"""Provider-independent LLM layer: one call shape for the LiteLLM gateway, OpenRouter, OpenAI, Anthropic, Gemini
and the no-cost mock.

LiteLLM gateway mode (LLM_PROVIDER / Settings provider `litellm`) is the preferred mode: every request goes to the
LiteLLM proxy, and the worker's model and generation settings come from AI Orchestration → Models
(app.services.model_resolution) rather than from any name in code. In that mode nothing here calls Ollama, OpenAI,
Anthropic, OpenRouter or Gemini directly. The direct-provider modes remain for installs without a gateway.

    client.py     LLMClient: the worker's model, escalation, telemetry
    providers/    the only code that knows a provider's wire format: the port (base.py), one adapter per way of talking
                  to a provider, and what differs between OpenAI-compatible ones as data (presets.py)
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

Structured output, for every provider:

    model answer → JSON object → the prompt's output contract (unknown fields rejected) → the service's own validator
    → LLMResult.validated

A contract failure is retried once with a short schema correction appended to the same request (unless the gateway
already escalated it to a stronger model); a second failure reaches the caller. Missing fields are never inferred.
How the contract was enforced is recorded per request (`schema_enforcement`): native_schema (a JSON Schema the provider
enforces), json_mode (JSON only, the contract checked here), prompt_only, or none.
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
