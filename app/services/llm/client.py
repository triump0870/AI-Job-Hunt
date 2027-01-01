"""LLMClient: which model answers, what happens when it does not, and what is recorded (see the package docstring)."""
from __future__ import annotations

import contextlib
import logging
import math
import time
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from app.services import (
    failover,
    llm_telemetry,
    model_resolution,
    token_pacing,
    tracing,
)
from app.services.ai_config import resolve as resolve_ai_config
from app.services.ai_workers import label as worker_label
from app.services.ai_workers import worker_for_prompt
from app.services.external_api import RateLimitedCooldown, external_operation
from app.services.llm import providers
from app.services.llm.errors import (
    LLMConfigError,
    LLMContextOverflowError,
    LLMError,
    LLMRateLimitError,
    LLMResponseError,
    LLMSchemaError,
    error_type,
    from_provider,
    rate_limited,
    standing_failure,
    try_a_backup,
    try_again,
    unavailable,
)
from app.services.llm.output import (
    MAX_SCHEMA_CORRECTIONS,
    check_contract,
    correction_note,
    extract_json,
    unwrap,
)
from app.services.llm.providers.base import (
    NOT_CONFIGURED,
    ChatProvider,
    ChatRequest,
    ChatResponse,
    ProviderError,
)
from app.services.llm.providers.connections import Connection
from app.services.llm.providers.presets import is_free_openrouter_model
from app.services.llm_telemetry import Attempt, LLMCall, Usage
from app.settings import get_settings

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from app.prompts.common import Prompt

log = logging.getLogger("jobhunt.llm")

MAX_REQUEST_SECONDS = 3600  # one logical request, every retry and backup included
MIN_ATTEMPT_SECONDS = 5  # with less than this left, another attempt could not finish


@dataclass(frozen=True)
class LLMResult:
    data: dict[str, Any]
    provider: str
    model: str  # the model that answered when the provider reports it, otherwise the one requested
    usage: Usage | None = None
    validated: Any = None  # what LLMCall.validate returned, when a validator was given
    # Gateway mode: what was asked for and what answered (worker, model group, tier, fallback, escalation).
    routing: dict[str, Any] | None = None


# Stage (from a prompt marker) → the worker whose configuration a prompt without a known name runs under.
STAGE_WORKERS = {"rank": "RANKER", "tailor": "TAILOR", "review": "REVIEWER", "followup": "FOLLOWUP",
                 "advisor": "AI_OPTIMIZATION"}
# Prompt markers (app.prompts) → the stage whose model runs them.
MARKER_TASKS = {"FIT_ANALYSIS": "rank", "TAILOR_RESUME": "tailor", "COVER_LETTER": "tailor", "REVIEW_RESUME": "review", "FOLLOW_UP": "followup",
                "EXTRACT_EVIDENCE": "tailor", "AI_OPTIMIZATION": "advisor"}


def _task_from_prompt(user: str) -> str:
    """The stage of a prompt, read from its first line only, so text inside the data can never reroute it."""
    first_line = (user or "").lstrip().split("\n", 1)[0].strip()
    return MARKER_TASKS.get(first_line, "default")


def _workflow_trace(call: LLMCall) -> Any:
    """The current trace narrowed to the call's job or application. Telemetry only: never changes the call."""
    entity = call.entity_id
    if call.workflow_type == "job" and entity is not None:
        return tracing.trace(job_id=entity)
    if call.workflow_type == "application" and entity is not None:
        return tracing.trace(application_id=entity)
    return contextlib.nullcontext()


class LLMClient:
    """Calls the AI provider chosen in a user's settings, with that user's own API key."""

    def __init__(self, overrides: dict[str, Any] | None = None, keys: dict[str, str | None] | None = None,
                 user_id: int | None = None, gateway: tuple[str | None, str | None] | None = None,
                 connections: dict[int, Connection] | None = None):
        self.settings = get_settings()
        self.overrides = overrides or {}
        self.keys = keys or {}
        self.user_id = user_id
        # (LiteLLM base URL, API key) for gateway mode; None outside it.
        self.gateway = gateway
        # The account's saved connections by id, for models a connection serves (gateway mode).
        self.connections = connections or {}

    @classmethod
    def for_user(cls, db: Session, user_id: int | None = None) -> LLMClient:
        """A client for the user the session belongs to (or an explicit user)."""
        from app.services.user_settings import ai_overrides, user_keys

        owner = user_id if user_id is not None else db.info.get("user_id")
        overrides = ai_overrides(db, user_id)
        if resolve_ai_config(get_settings(), overrides)["llm_provider"] == "litellm" and owner is not None:
            return cls.for_catalog(db, owner)
        return cls(overrides=overrides, keys=user_keys(db, user_id), user_id=owner)

    @classmethod
    def for_catalog(cls, db: Session, user_id: int) -> LLMClient:
        """A client that asks the account's catalog models, whichever route its workers are on: model and worker tests
        use it before the account switches."""
        from app.services.ai_connections import ready_connections
        from app.services.ai_model_config import gateway_settings
        from app.services.user_settings import ai_overrides, user_keys

        return cls(overrides={**ai_overrides(db, user_id), "llm_provider": "litellm"}, keys=user_keys(db, user_id),
                   user_id=user_id, gateway=gateway_settings(db, user_id), connections=ready_connections(db, user_id))

    def _config(self) -> dict[str, Any]:
        return resolve_ai_config(self.settings, self.overrides)

    @property
    def default_model(self) -> str:
        """The model a worker nobody assigned one follows on a direct route."""
        return self._config()["model"]

    def _timeout(self) -> int:
        return int(getattr(self.settings, "llm_request_timeout_seconds", 120) or 120)

    def _retries(self) -> int:
        return int(getattr(self.settings, "llm_max_retries", 1) or 0)

    def generate_prompt_json(self, prompt: Prompt, call: LLMCall | None = None) -> dict[str, Any]:
        """Run a prompt built in app.prompts and return its JSON result."""
        return self.generate_prompt(prompt, call).data

    def generate_prompt(self, prompt: Prompt, call: LLMCall | None = None) -> LLMResult:
        """Run a prompt built in app.prompts. The stage comes from the prompt's marker, never from its data.

        The answer is checked against the prompt's output contract before the call's own validator sees it. A
        contract failure gets one retry with a schema correction; the retry is never escalated a second time.

        The call runs under the trace already open, narrowed to the job or application it is for (same trace id), so
        the gateway's external-call row carries that job too.
        """
        call = call or LLMCall()
        with _workflow_trace(call):
            return self._generate_prompt(prompt, call)

    def _generate_prompt(self, prompt: Prompt, call: LLMCall) -> LLMResult:
        task = MARKER_TASKS.get(prompt.marker, "default")
        call.contract = prompt.output_schema
        try:
            return self._generate(prompt.system, prompt.user, task, prompt_name=prompt.name,
                                  prompt_version=prompt.version, call=call)
        except LLMResponseError as exc:
            if (prompt.output_schema is None or getattr(exc, "_jobhunt_escalated", False)
                    or call.schema_corrections >= MAX_SCHEMA_CORRECTIONS):
                raise
            retry = replace(call, schema_corrections=call.schema_corrections + 1, no_escalation=True,
                            structured_output_retry_count=call.structured_output_retry_count + 1)
            return self._generate(prompt.system, prompt.user + correction_note(prompt.output_schema, exc), task,
                                  prompt_name=prompt.name, prompt_version=prompt.version, call=retry)

    def generate_json(self, system: str, user: str) -> dict[str, Any]:
        return self._generate(system, user, _task_from_prompt(user)).data

    def model_for(self, task: str) -> tuple[str, str]:
        """The provider and model a stage would use."""
        config = self._config()
        if config["llm_provider"] == "litellm":
            return "litellm", model_resolution.get(self.user_id, STAGE_WORKERS.get(task),
                                                   model_resolution.LITELLM).model or ""
        route = self._direct_route(config, STAGE_WORKERS.get(task))
        return config["llm_provider"], route.model if route else config["stage_models"].get(task) or config["model"]

    def _direct_route(self, config: dict[str, Any], worker_type: str | None) -> model_resolution.DirectRoute | None:
        """On the direct OpenRouter route, what the worker's OpenRouter setup says it asks; None on another provider or
        for work with no worker. A setup that names something OpenRouter cannot serve is refused, never replaced."""
        if config["llm_provider"] != "openrouter" or self.user_id is None or not worker_type:
            return None
        try:
            route = model_resolution.openrouter_route(self.user_id, worker_type, config["model"])
        except model_resolution.WrongRoute as exc:
            raise LLMConfigError(f"{worker_label(worker_type)}: {exc}. Choose another model in AI Orchestration → "
                                 "Models & routing.") from exc
        except Exception:  # an unreadable configuration follows the default model, which is on the same route
            log.warning("could not read the model assignment for %s; using the default model", worker_type,
                        exc_info=True)
            return None
        if not route.worker.enabled:
            raise LLMConfigError(f"{worker_label(worker_type)} is switched off in AI Orchestration → Models & routing")
        return route

    def route_for(self, worker_type: str) -> dict[str, Any]:
        """Where this worker's next request goes, without calling anything: the route (LITELLM or a direct provider),
        the model, the configured assignment and, through LiteLLM, the model failover has moved it from (if any)."""
        config = self._config()
        if config["llm_provider"] == "litellm":
            primary = model_resolution.get(self.user_id, worker_type, model_resolution.LITELLM)
            resolved = failover.apply(primary, self.user_id)
            connection = self.connections.get(resolved.connection_of(resolved.model))
            return {"route": connection.preset.upper() if connection else "LITELLM", "model": resolved.model, "primary": primary.model, "mode": resolved.mode,
                    "configured": resolved.configured, "failed_over_from": resolved.failed_over_from,
                    "backups": resolved.chain()}
        try:
            route = self._direct_route(config, worker_type)
        except LLMConfigError:  # nothing will be sent: show what is assigned, as it is
            wrong = model_resolution.get(self.user_id, worker_type, model_resolution.OPENROUTER)
            return {"route": "OPENROUTER", "model": wrong.model, "primary": wrong.model, "mode": wrong.mode,
                    "configured": wrong.configured, "failed_over_from": None, "backups": []}
        if route is not None:
            return {"route": "OPENROUTER", "model": route.model, "primary": route.model, "mode": route.worker.mode,
                    "configured": route.worker.configured, "failed_over_from": None, "backups": list(route.backups)}
        stage = next((name for name, worker in STAGE_WORKERS.items() if worker == worker_type), None)
        model = config["stage_models"].get(stage) or config["model"]
        return {"route": str(config["llm_provider"]).upper(), "model": model, "primary": model, "mode": None,
                "configured": None, "failed_over_from": None, "backups": []}

    def _generate(self, system: str, user: str, task: str, *, prompt_name: str | None = None,
                  prompt_version: str | None = None, call: LLMCall | None = None) -> LLMResult:
        config = self._config()
        provider = config["llm_provider"]
        if provider == "litellm":
            try:
                return self._gateway(system, user, task, prompt_name, prompt_version, call or LLMCall())
            except RateLimitedCooldown as waiting:
                raise rate_limited(waiting) from waiting
        call = call or LLMCall()
        route = (call.direct if call.direct is not None and provider == "openrouter"
                 else self._direct_route(config, call.worker_type or worker_for_prompt(prompt_name)
                                         or STAGE_WORKERS.get(task)))
        model = route.model if route else config["stage_models"].get(task) or config["model"]
        attempt = Attempt(provider=provider, requested_model=model, user_id=self.user_id, call=call,
                          prompt_name=prompt_name, prompt_version=prompt_version, system=system, user=user)
        if route is not None:  # the worker's assignment from Models & routing, recorded like a gateway request's
            attempt.worker_type, attempt.model_mode = route.worker.worker_type, route.worker.mode
            attempt.configured_model, attempt.config_version = route.worker.configured, route.worker.config_version
            attempt.backup_models = route.backups
        started = time.monotonic()
        # A provider that just rate limited this account is left alone (app.services.backoff). The wait is
        # reported as a rate limit, so the ranker and the workers retry it later exactly as they already do.
        try:
            return self._instrumented(system, user, task, model, config, attempt, prompt_name, prompt_version, started)
        except RateLimitedCooldown as waiting:
            raise rate_limited(waiting) from waiting

    def _instrumented(self, system: str, user: str, task: str, model: str, config: dict[str, Any], attempt: Attempt,
                      prompt_name: str | None, prompt_version: str | None, started: float) -> LLMResult:
        """The provider SDKs own their transport, so the generic external-call row is recorded here, at the one
        boundary every provider passes through. LLMRequestLog then points at it (external_request_id), giving
        the External APIs tab and the LLM tab two views of the same request instead of two records of it."""
        provider = attempt.provider
        with external_operation(provider.upper(), service="llm", operation="chat_completion",
                                user_id=self.user_id, attempt=attempt.call.attempt,
                                workflow_type=attempt.call.workflow_type,
                                workflow_entity_id=attempt.call.entity_id,
                                metadata={"model": model, "stage": llm_telemetry.STAGE_BY_PROMPT.get(prompt_name or "", "OTHER"),
                                          "prompt_name": prompt_name, "prompt_version": prompt_version}) as external:
            attempt.external_request_id = external.request_id
            return self._run(system, user, task, model, config, attempt, external, started)

    @staticmethod
    def _validated(result: LLMResult, attempt: Attempt) -> LLMResult:
        """Contract first, then the service's validator. Records the outcome on the attempt; raises on failure."""
        call = attempt.call
        if call.contract is None and call.validate is None:
            return result
        validated: Any = None
        unwrapped = unwrap(call.contract, result.data)
        if unwrapped is not result.data:
            result = replace(result, data=unwrapped)  # the service and the stored result see the same answer
        try:
            if call.contract is not None:
                validated = check_contract(call.contract, result.data)
            if call.validate is not None:
                validated = call.validate(result.data)
        except LLMSchemaError as exc:
            attempt.structured_output_valid, attempt.validation_failure_reason = False, exc.reason
            raise
        except Exception as exc:
            attempt.structured_output_valid, attempt.validation_failure_reason = False, "SEMANTIC_VALIDATION"
            try:
                exc._jobhunt_validation = True  # lets _gateway tell a schema failure from other errors
            except AttributeError:
                pass
            raise
        attempt.structured_output_valid = True
        return replace(result, validated=validated)

    def _run(self, system: str, user: str, task: str, model: str, config: dict[str, Any], attempt: Attempt,
             external: Any, started: float) -> LLMResult:
        provider = attempt.provider
        failure: BaseException | None = None
        failure_type: str | None = None
        try:
            result = self._dispatch(provider, system, user, task, model, config, attempt)
            return self._validated(result, attempt)
        except Exception as exc:
            failure = exc
            failure_type = error_type(exc, validation=attempt.validation_failure_reason == "SEMANTIC_VALIDATION")
            if isinstance(exc, LLMResponseError):
                attempt.structured_output_valid = False
                attempt.validation_failure_reason = attempt.validation_failure_reason or exc.reason
            raise
        finally:
            # Tokens travel to the generic row too; cost does not. An LLM call's cost lives only on its
            # llm_request_logs row, so a total that adds external rows skips those an LLM row points at
            # (external_request_id) and nothing is counted twice. `not_sent` requests (missing key, refused before
            # the network) are marked as configuration failures rather than counted as provider calls.
            external.note(answered_model=attempt.model, sent=attempt.sent,
                          input_tokens=attempt.usage.input_tokens if attempt.usage else None,
                          output_tokens=attempt.usage.output_tokens if attempt.usage else None)
            if not attempt.sent and failure is not None:
                external.http_status_code = None
                external.metadata["not_sent"] = True
            llm_telemetry.record(attempt, latency_ms=int((time.monotonic() - started) * 1000), error=failure,
                                 error_type=failure_type)

    def _dispatch(self, provider: str, system: str, user: str, task: str, model: str, config: dict[str, Any],
                  attempt: Attempt) -> LLMResult:
        try:
            adapter = providers.direct(provider, self.keys, self.settings)
        except ProviderError as exc:
            raise from_provider(exc) from None
        attempt.schema_enforcement = adapter.enforcement(attempt.call.contract is not None)
        response = self._send(adapter, ChatRequest(
            model=model, system=system, user=user, timeout=self._timeout(), retries=self._retries(), task=task,
            fallbacks=attempt.backup_models, require_free=provider == "openrouter" and config["require_free"]), attempt)
        return LLMResult(extract_json(response.text), provider, attempt.model, attempt.usage)

    @staticmethod
    def _send(adapter: ChatProvider, request: ChatRequest, attempt: Attempt) -> ChatResponse:
        """One request through an adapter: what it reported goes on the attempt, its failure becomes a typed one."""
        try:
            adapter.check(request)
            attempt.sent = True
            response = adapter.chat(request)
        except RateLimitedCooldown:
            attempt.sent = False
            raise
        except ProviderError as exc:
            attempt.external_request_id = exc.request_id or attempt.external_request_id
            raise from_provider(exc) from exc.__cause__
        attempt.external_request_id = response.request_id or attempt.external_request_id
        attempt.model, attempt.usage = response.model or request.model, response.usage
        attempt.service_tier, attempt.response_text = response.service_tier, response.text
        attempt.litellm_call_id, attempt.model_group = response.call_id, response.model_group
        attempt.fallback_used = response.fallback_used
        attempt.gateway_overhead_ms, attempt.generation_ms = response.overhead_ms, response.generation_ms
        if response.problem is not None:
            attempt.response_text = None
            raise response.problem
        return response

    # ───────────── gateway mode: catalog models, through LiteLLM or saved connections ─────────────

    def _gateway(self, system: str, user: str, task: str, prompt_name: str | None, prompt_version: str | None,
                 call: LLMCall) -> LLMResult:
        """One logical request: the worker's model, its backups while a model does not answer, then — only when its
        escalation policy says so — one escalated request to a stronger model. Each is its own telemetry row."""
        worker_type = call.worker_type or worker_for_prompt(prompt_name) or STAGE_WORKERS.get(task)
        resolved = call.resolved or model_resolution.get(self.user_id, worker_type, model_resolution.LITELLM)
        self._refuse_mixed(resolved)
        self._refuse_paid(resolved)
        # What the request will take off a per-minute token window (app.services.token_pacing): a model whose window
        # cannot take it this minute moves behind its backups, like a resting one.
        need = (llm_telemetry.estimate_tokens(system) + llm_telemetry.estimate_tokens(user)
                + (resolved.max_output_tokens or 0))
        resolved = failover.apply(resolved, self.user_id, tokens_needed=need)
        # Every model the worker could use is rate limited (its own 429 or its provider's): send nothing, and hold the
        # task until the first one clears. Paced, so the caller gives the attempt back (ranker._paced).
        held = failover.held_seconds(resolved, self.user_id)
        if held:
            raise RateLimitedCooldown(token_pacing.model_key(resolved.model), held,
                                      f"every model {worker_label(resolved.worker_type)} can use is rate limited; "
                                      f"nothing was sent, trying again in {held}s", paced=True)
        try:
            first = self._ask([resolved.model, *resolved.chain()], system, user, resolved, call, prompt_name,
                              prompt_version)
        except Exception as exc:
            schema_failed = isinstance(exc, LLMResponseError) or getattr(exc, "_jobhunt_validation", False)
            reason = (model_resolution.escalation_reason(resolved, schema_failed=schema_failed)
                      if schema_failed and not call.no_escalation else None)
            if reason is None:
                raise
            target = failover.escalation_target(resolved, self.user_id, tokens_needed=need)
            if target is None:  # nowhere to escalate to: the schema failure goes to its correction retry
                self._escalation_skipped(resolved, call, reason, "RATE_LIMITED")
                raise
            try:
                return self._ask([target], system, user, resolved, call, prompt_name, prompt_version,
                                 escalation=reason)
            except Exception as escalated:
                if unavailable(escalated):  # the stronger model never answered: the original failure stands
                    self._escalation_skipped(resolved, call, reason, error_type(escalated), target)
                    raise exc from None
                try:
                    escalated._jobhunt_escalated = True  # a stronger model already had its try: no correction retry
                except AttributeError:
                    pass
                raise
        reason = (None if call.no_escalation
                  else model_resolution.escalation_reason(resolved, data=first.data))
        if reason is None:
            return first
        target = failover.escalation_target(resolved, self.user_id, tokens_needed=need)
        if target is None:
            return self._keep_first(first, resolved, call, reason, "RATE_LIMITED")
        try:
            return self._ask([target], system, user, resolved, call, prompt_name,
                             prompt_version, escalation=reason,
                             previous_confidence=model_resolution.confidence_of(first.data))
        except Exception as escalated:
            # A valid first answer is kept when the second opinion could not be had (invariant 9: preserve good
            # results). Our own configuration error is reported instead.
            if isinstance(escalated, LLMConfigError):
                raise
            return self._keep_first(first, resolved, call, reason, error_type(escalated), target)

    @staticmethod
    def _refuse_mixed(resolved: Any) -> None:
        """One request stays in one place: LiteLLM, or one saved connection. Validation refuses a mixed setup; one that
        got here anyway (an old version, say) sends nothing."""
        if len(set(resolved.places().values())) > 1:
            raise LLMConfigError(f"{worker_label(resolved.worker_type)} mixes models served by LiteLLM and by saved "
                                 "connections. Choose models served from one place in AI Orchestration → Models & "
                                 "routing.")

    def _refuse_paid(self, resolved: Any) -> None:
        """The free-only guard, over every model this request could reach on an OpenRouter connection, backups and
        escalation included, before anything is sent."""
        if not self.connections or not self._config()["require_free"]:
            return
        policy = resolved.escalation
        names = [resolved.model, *resolved.chain(), *((policy.model, *policy.fallbacks) if policy else ())]
        paid = []
        for name in dict.fromkeys(n for n in names if n):
            connection = self.connections.get(resolved.connection_of(name))
            if connection is not None and connection.preset == "openrouter" and not is_free_openrouter_model(
                    resolved.caps(name).get("upstream_model") or name):
                paid.append(name)
        if paid:
            raise LLMConfigError(f"The free-only guard is on but {worker_label(resolved.worker_type)} could use paid "
                                 f"OpenRouter model(s): {', '.join(paid)}. Choose free models, or turn the guard off "
                                 "in Settings.")

    def _keep_first(self, first: LLMResult, resolved: Any, call: LLMCall, reason: str, cause: str,
                    model: str | None = None) -> LLMResult:
        self._escalation_skipped(resolved, call, reason, cause, model)
        routing = {**(first.routing or {}), "escalation_skipped": {
            "reason": reason, "cause": cause, "model": model or resolved.escalation.model}}
        return replace(first, routing=routing)

    def _escalation_skipped(self, resolved: Any, call: LLMCall, reason: str, cause: str,
                            model: str | None = None) -> None:
        """Monitoring → Logs: the answer stands without the second opinion its policy asked for, and why."""
        from app.services import system_log

        target = model or (resolved.escalation.model if resolved.escalation else None)
        system_log.log_event(
            message=(f"{worker_label(resolved.worker_type)}: escalation ({reason}) to {target} skipped — "
                     + ("it and its fallbacks are rate limited" if cause == "RATE_LIMITED" else f"it failed ({cause})")
                     + "; the first answer stands"),
            category="LLM", level="INFO", user_id=self.user_id, operation="escalation_skipped", status=cause,
            workflow=call.workflow_type, entity_type=call.workflow_type, entity_id=call.entity_id,
            details={"worker_type": resolved.worker_type, "escalation_reason": reason, "model": target,
                     "fallbacks": list(resolved.escalation.fallbacks) if resolved.escalation else []})

    def _ask(self, models: Sequence[str | None], system: str, user: str, resolved: Any, call: LLMCall,
             prompt_name: str | None, prompt_version: str | None, *, escalation: str | None = None,
             previous_confidence: float | None = None) -> LLMResult:
        """Ask the models in order until one answers. The same model is asked again (the worker's retries) only after a
        timeout or an outage. An answer that arrived but is bad ends it: a backup is no second opinion.

        Everything shares one time limit, so a worker's lease covers it: each model's timeout and retries, doubled when
        there are backups. One place serves them all, so when it cannot be reached or refuses its key, no backup is
        asked. An escalated request comes with one model: it has already been judged, so it gets no silent fallback to a
        weaker one."""
        timeout = resolved.timeout_seconds or self._timeout()
        retries = resolved.retry_count if resolved.retry_count is not None else self._retries()
        deadline = time.monotonic() + min(MAX_REQUEST_SECONDS,
                                          timeout * (retries + 1) * (2 if len(models) > 1 else 1))
        failures: list[Exception] = []
        for position, model in enumerate(models):
            for attempt in range(retries + 1):
                left = deadline - time.monotonic()
                if failures and left < MIN_ATTEMPT_SECONDS:
                    raise standing_failure(failures)
                try:
                    return self._gateway_attempt(system, user, model, resolved, call, prompt_name, prompt_version,
                                                 timeout=min(timeout, math.ceil(left)), escalation=escalation,
                                                 previous_confidence=previous_confidence,
                                                 instead_of=models[0] if position else None)
                except (LLMError, RateLimitedCooldown) as exc:
                    failures.append(exc)
                    again = attempt < retries and try_again(exc)
                    if not again and not try_a_backup(exc):
                        raise
                    if not position and isinstance(exc, RateLimitedCooldown) and not failover.enabled(self.user_id):
                        raise  # with failover off a resting model is waited for, never replaced
                    if not again:
                        break
                time.sleep(max(0.0, min(2.0 ** attempt, 8.0, deadline - time.monotonic())))
        raise standing_failure(failures)

    def _gateway_attempt(self, system: str, user: str, model: str | None, resolved: Any, call: LLMCall,
                         prompt_name: str | None, prompt_version: str | None, *, timeout: int,
                         escalation: str | None = None, previous_confidence: float | None = None,
                         instead_of: str | None = None) -> LLMResult:
        """One request to one model. `instead_of`: the model that did not answer, when this one is its backup."""
        moved_from = instead_of or (resolved.failed_over_from if escalation is None else None)
        connection_id = resolved.connection_of(model)
        connection = self.connections.get(connection_id)
        attempt = Attempt(provider=connection.preset if connection else "litellm", connection_id=connection_id,
                          requested_model=model, user_id=self.user_id, call=call,
                          prompt_name=prompt_name, prompt_version=prompt_version, system=system, user=user,
                          worker_type=resolved.worker_type, model_mode=resolved.mode,
                          configured_model=resolved.configured, config_version=resolved.config_version,
                          escalated=escalation is not None, escalation_reason=escalation,
                          routing_cause="FALLBACK" if instead_of else "FAILOVER" if moved_from else None,
                          failed_over_from=moved_from,
                          context_window=resolved.context_limit(model))
        started = time.monotonic()
        failure: BaseException | None = None
        failure_type: str | None = None
        try:
            result = self._catalog_request(system, user, model, resolved, attempt, call, escalation,
                                           previous_confidence, timeout)
            if call.contract is None and call.validate is None:
                if attempt.structured_output_valid is None and resolved.structured_output_required:
                    attempt.structured_output_valid = True  # parsed as a JSON object; no finer schema was given
                return result
            return self._validated(result, attempt)
        except Exception as exc:
            failure = exc
            failure_type = error_type(exc, validation=attempt.validation_failure_reason == "SEMANTIC_VALIDATION")
            if isinstance(exc, LLMResponseError):
                attempt.structured_output_valid = False
                attempt.validation_failure_reason = attempt.validation_failure_reason or exc.reason
            raise
        finally:
            llm_telemetry.record(attempt, latency_ms=int((time.monotonic() - started) * 1000), error=failure,
                                 error_type=failure_type)

    def _adapter(self, connection_id: int | None) -> Any:
        """Who serves a catalog model: its saved connection, else the account's LiteLLM."""
        if connection_id is not None:
            connection = self.connections.get(connection_id)
            if connection is None:
                raise from_provider(ProviderError(NOT_CONFIGURED, "The connection that served this model was removed: "
                                                  "choose another one in AI Orchestration → Models"))
            return providers.connected(connection, self.user_id, self.settings)
        base, key = self.gateway or (None, None)
        if not base:
            raise from_provider(ProviderError(NOT_CONFIGURED, "LiteLLM gateway mode is on but no LiteLLM base URL is "
                                              "configured: add it in AI Orchestration → Models & routing → Settings"))
        return providers.LiteLLM(base, key, self.user_id)

    def _catalog_request(self, system: str, user: str, model: str | None, resolved: Any, attempt: Attempt,
                         call: LLMCall, escalation: str | None, previous_confidence: float | None,
                         timeout: int) -> LLMResult:
        adapter = self._adapter(attempt.connection_id)
        if not resolved.enabled:
            raise LLMConfigError(f"{worker_label(resolved.worker_type)} is disabled in AI Orchestration → Models")
        if not model:
            raise LLMConfigError(f"{worker_label(resolved.worker_type)} has no model: "
                                 f"{resolved.note or 'nothing is assigned'} (AI Orchestration → Models)")
        budget = resolved.context_window
        estimated = llm_telemetry.estimate_tokens(system) + llm_telemetry.estimate_tokens(user)
        if budget and estimated > budget:
            raise LLMContextOverflowError(f"The {worker_label(resolved.worker_type)} request needs about {estimated} "
                                          f"tokens but its context window is set to {budget}")
        params, withheld = model_resolution.request_params(resolved, model, call.contract)
        answer_tokens = int(params.get("max_tokens") or 0)
        params, untaken = adapter.accept(params)
        withheld = [*withheld, *(name for name in untaken if name not in withheld)]
        attempt.schema_enforcement = model_resolution.schema_enforcement(params)
        upstream = resolved.caps(model).get("upstream_model") or model
        metadata = model_resolution.request_metadata(
            resolved, workflow_type=call.workflow_type, entity_id=call.entity_id, attempt=call.attempt,
            trace_id=tracing.current_trace_id(), previous_confidence=previous_confidence,
            escalation=escalation) if resolved.send_metadata else None
        request = ChatRequest(
            model=upstream, system=system, user=user, timeout=timeout, retries=0, params=params, metadata=metadata,
            require_free=self._config()["require_free"], telemetry={
                "connection_id": attempt.connection_id,
                "model": model, "stage": llm_telemetry.STAGE_BY_PROMPT.get(attempt.prompt_name or "", "OTHER"),
                "worker_type": resolved.worker_type, "prompt_name": attempt.prompt_name,
                "prompt_version": attempt.prompt_version, "params_withheld": withheld or None,
                "escalation": escalation, "tokens_needed": estimated + answer_tokens})
        waiting = time.monotonic()
        with model_resolution.concurrency_slot(resolved, self.user_id, timeout) as free:
            if resolved.max_concurrency:  # without a limit there is no queue to measure
                attempt.queue_wait_ms = int((time.monotonic() - waiting) * 1000)
            if not free:
                raise LLMRateLimitError(f"{worker_label(resolved.worker_type)} already has {resolved.max_concurrency} "
                                        "requests in flight (max concurrency)")
            response = self._send(adapter, request, attempt)
        if attempt.connection_id is not None and attempt.model_group in (None, upstream):
            attempt.model_group = model  # under the name this account knows it by, like a gateway's own alias
        data = extract_json(response.text)
        attempt.confidence = model_resolution.confidence_of(data)
        routing = {"worker_type": resolved.worker_type, "mode": resolved.mode, "configured": resolved.configured,
                   "requested_model": model, "model_group": attempt.model_group, "underlying_model": attempt.model,
                   "fallback_used": attempt.routing_cause == "FALLBACK" or attempt.fallback_used,
                   "escalated": escalation is not None, "escalation_reason": escalation,
                   "litellm_call_id": attempt.litellm_call_id, "latency_ms": response.latency_ms,
                   "config_version": resolved.config_version, "params_withheld": withheld}
        return LLMResult(data, attempt.provider, attempt.model, attempt.usage, routing=routing)
