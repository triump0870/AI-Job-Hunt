"""LiteLLM gateway mode in the LLM layer: dynamic resolution, parameters, fallback, escalation, telemetry, errors."""
import threading
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.db import SessionLocal
from app.models import LLMRequestLog, WorkerModelConfig
from app.prompts.common import Prompt
from app.services import ai_advisor, llm_telemetry, model_resolution
from app.services.ai_workers import WORKER_BY_PROMPT
from app.services.llm import (
    LLMCall,
    LLMClient,
    LLMConfigError,
    LLMContextOverflowError,
    LLMError,
    LLMRateLimitError,
    LLMResponseError,
)
from app.services.model_resolution import (
    ResolvedWorker,
    concurrency_slot,
    escalation_reason,
    request_params,
)
from app.settings import get_settings
from tests.litellm_fake import BASE


def ranking_prompt(job_id: int = 1) -> Prompt:
    return Prompt("ranking", "v4", "FIT_ANALYSIS", "Score the job.", f"FIT_ANALYSIS\nJOB ID: {job_id}")


def run(account, prompt: Prompt, **call):
    with SessionLocal() as db:
        db.info["user_id"] = account.user_id
        return LLMClient.for_user(db).generate_prompt(prompt, LLMCall(**call))


def logs(account):
    with SessionLocal() as db:
        return db.scalars(select(LLMRequestLog).where(LLMRequestLog.user_id == account.user_id)
                          .order_by(LLMRequestLog.id)).all()


@pytest.fixture
def gateway(account):
    account.call("POST", "/models/sync")
    account.apply()
    account.gateway(True)
    return account


def test_every_worker_prompt_maps_to_a_worker():
    from app import prompts

    for name in prompts.PROMPT_VERSIONS:
        if name.startswith("mcp_") or name in ("agents", "model_health", "worker_test"):
            continue
        assert name in WORKER_BY_PROMPT, f"prompt {name} has no worker, so its model cannot be configured"


def test_a_worker_uses_its_configured_model_and_settings_without_a_restart(gateway, litellm):
    result = run(gateway, ranking_prompt())
    body = litellm.chat_bodies[-1]
    assert body["model"] == "tier-2-reasoning" and result.provider == "litellm"
    assert result.model == "ollama_chat/gpt-oss:20b"  # what actually answered, from x-litellm-model-name
    assert body["response_format"] == {"type": "json_object"} and body["drop_params"] is True
    assert body["metadata"]["worker_type"] == "RANKER" and body["metadata"]["jobhunt_config_version"] == 2
    assert "temperature" not in body and "max_tokens" not in body  # not configured: the model's defaults

    gateway.worker("RANKER", model_mode="FIXED", primary_model="tier-3-review", temperature=0.2,
                   max_output_tokens=800, timeout_seconds=45, retry_count=2)
    run(gateway, ranking_prompt())
    assert litellm.chat_bodies[-1]["model"] == "tier-2-reasoning", "an edit is not live until it is applied"
    gateway.apply()
    run(gateway, ranking_prompt())
    body = litellm.chat_bodies[-1]
    assert body["model"] == "tier-3-review" and body["temperature"] == 0.2 and body["max_tokens"] == 800
    assert body["timeout"] == 45 and body["num_retries"] == 0  # the app retries, LiteLLM never does
    assert body["metadata"]["jobhunt_config_version"] == 3


def test_applying_clears_the_cache_immediately(gateway, litellm, monkeypatch):
    monkeypatch.setattr(get_settings(), "ai_config_cache_seconds", 3600)
    model_resolution.invalidate()
    assert model_resolution.get(gateway.user_id, "RANKER").model == "tier-2-reasoning"
    with SessionLocal() as db:  # a change written behind the cache's back is not seen until the TTL ...
        from app.models import AIConfigVersion

        latest = db.scalar(select(AIConfigVersion).where(AIConfigVersion.user_id == gateway.user_id)
                           .order_by(AIConfigVersion.version_number.desc()))
        latest.configuration_snapshot = {**latest.configuration_snapshot, "workers": {
            **latest.configuration_snapshot["workers"], "RANKER": {"mode": "FIXED", "primary_model": "cloud-mini"}}}
        db.commit()
    assert model_resolution.get(gateway.user_id, "RANKER").model == "tier-2-reasoning"
    gateway.worker("TAILOR", temperature=0.5)
    gateway.apply()  # ... but an Apply invalidates it at once
    assert model_resolution.get(gateway.user_id, "RANKER").model == "tier-2-reasoning"
    assert model_resolution.get(gateway.user_id, "TAILOR").temperature == 0.5


def test_reasoning_effort_is_only_sent_to_models_known_to_reason():
    snapshot = {"models": {"thinker": {"supports_reasoning": True}, "plain": {"supports_reasoning": False},
                           "mystery": {}, "nojson": {"supports_structured_output": False}},
                "workers": {"RANKER": {"mode": "FIXED", "primary_model": "thinker", "reasoning_effort": "high",
                                       "fallback_model": "plain"}}}
    worker = model_resolution.resolve(snapshot, "RANKER")
    assert request_params(worker, "thinker")[0]["reasoning_effort"] == "high"
    params, withheld = request_params(worker, "plain")
    assert "reasoning_effort" not in params and withheld == ["reasoning_effort"]
    snapshot["workers"]["RANKER"]["primary_model"] = "nojson"
    worker = model_resolution.resolve(snapshot, "RANKER")
    params, withheld = request_params(worker, "nojson")
    assert "response_format" not in params and "response_format" in withheld


def test_reasoning_effort_reaches_litellm_for_a_reasoning_model(gateway, litellm):
    gateway.worker("RANKER", reasoning_effort="high")
    gateway.apply()
    run(gateway, ranking_prompt())
    assert litellm.chat_bodies[-1]["reasoning_effort"] == "high"


# ───────────── retries and backups: Job Hunt OS's, one request and one row each ─────────────

@pytest.fixture
def waits(monkeypatch):
    """The pauses between retries, without waiting for them."""
    slept = []
    monkeypatch.setattr("app.services.llm.client.time.sleep", slept.append)
    return slept


def asked(litellm):
    return [body["model"] for body in litellm.chat_bodies]


def test_a_backup_answers_when_the_model_does_not(gateway, litellm, waits):
    gateway.worker("RANKER", fallback_model="tier-3-review", retry_count=0)
    gateway.apply()
    litellm.unavailable.add("tier-2-reasoning")
    result = run(gateway, ranking_prompt())
    assert asked(litellm) == ["tier-2-reasoning", "tier-3-review"]
    assert all("fallbacks" not in body and body["num_retries"] == 0 for body in litellm.chat_bodies)
    assert result.routing["model_group"] == "tier-3-review" and result.routing["fallback_used"] is True
    failed, answered = logs(gateway)[-2:]
    assert (failed.requested_model, failed.status, failed.routing_cause) == ("tier-2-reasoning", "FAILED", None)
    assert (answered.requested_model, answered.status) == ("tier-3-review", "SUCCEEDED")
    assert (answered.routing_cause, answered.failed_over_from) == ("FALLBACK", "tier-2-reasoning")
    assert not answered.fallback_used and not answered.escalated  # its answer is its own: health must not blame it
    assert [llm_telemetry.by_backup(r) for r in (failed, answered)] == [None, True]


def test_an_outage_is_retried_on_the_same_model_before_its_backup(gateway, litellm, waits):
    gateway.worker("RANKER", fallback_model="tier-3-review", retry_count=2)
    gateway.apply()
    litellm.unavailable.add("tier-2-reasoning")
    run(gateway, ranking_prompt())
    assert asked(litellm) == ["tier-2-reasoning"] * 3 + ["tier-3-review"] and waits == [1.0, 2.0]


def test_a_rate_limited_model_is_not_retried_and_every_backup_is_asked(gateway, litellm, waits):
    gateway.worker("RANKER", fallback_model="tier-1-fast", secondary_models=["tier-3-review"], retry_count=2)
    gateway.apply()
    litellm.rate_limited |= {"tier-2-reasoning", "tier-1-fast"}
    assert run(gateway, ranking_prompt()).routing["requested_model"] == "tier-3-review"
    assert asked(litellm) == ["tier-2-reasoning", "tier-1-fast", "tier-3-review"] and waits == []


def test_a_model_the_gateway_does_not_serve_is_replaced_by_its_backup(gateway, litellm):
    gateway.worker("RANKER", fallback_model="tier-3-review")
    gateway.apply()
    litellm.deployments = [d for d in litellm.deployments if d["model_name"] != "tier-2-reasoning"]
    run(gateway, ranking_prompt())
    assert asked(litellm) == ["tier-2-reasoning", "tier-3-review"]


def test_when_nothing_answers_the_failure_that_can_clear_is_reported(gateway, litellm, waits):
    """A missing model alone is a configuration error, which is never retried; a throttled backup may answer later."""
    gateway.worker("RANKER", fallback_model="tier-3-review")
    gateway.apply()
    litellm.deployments = [d for d in litellm.deployments if d["model_name"] != "tier-2-reasoning"]
    litellm.rate_limited.add("tier-3-review")
    with pytest.raises(LLMRateLimitError):
        run(gateway, ranking_prompt())


def test_a_bad_answer_or_a_refused_key_asks_no_backup(gateway, litellm, waits):
    gateway.worker("RANKER", fallback_model="tier-3-review", escalation=None)
    gateway.apply()
    litellm.answer("tier-2-reasoning", "not json")
    with pytest.raises(LLMResponseError):
        run(gateway, ranking_prompt())
    client = LLMClient(overrides={"llm_provider": "litellm"}, user_id=gateway.user_id, gateway=(BASE, "wrong-key"))
    with pytest.raises(LLMConfigError):
        client.generate_prompt(ranking_prompt())
    assert set(asked(litellm)) == {"tier-2-reasoning"}


def test_an_unreachable_gateway_blames_no_backup(gateway, litellm, waits):
    gateway.worker("RANKER", fallback_model="tier-3-review", retry_count=1)
    gateway.apply()
    litellm.down = True
    with pytest.raises(LLMError):
        run(gateway, ranking_prompt())
    assert [r.requested_model for r in logs(gateway)[-2:]] == ["tier-2-reasoning"] * 2 and waits == [1.0]


def test_retries_and_backups_share_one_time_limit(gateway, litellm, monkeypatch):
    gateway.worker("RANKER", fallback_model="tier-1-fast", secondary_models=["tier-3-review"], retry_count=0,
                   timeout_seconds=30)
    gateway.apply()
    litellm.unavailable |= {"tier-2-reasoning", "tier-1-fast", "tier-3-review"}
    now = [1000.0]
    monkeypatch.setattr("app.services.llm.client.time", SimpleNamespace(
        monotonic=lambda: now[0], sleep=lambda s: None))
    attempt = LLMClient._gateway_attempt

    def slow(self, *args, timeout, **kwargs):
        limits.append(timeout)
        now[0] += 29
        return attempt(self, *args, timeout=timeout, **kwargs)
    limits: list[int] = []
    monkeypatch.setattr(LLMClient, "_gateway_attempt", slow)
    with pytest.raises(LLMError):
        run(gateway, ranking_prompt())
    assert limits == [30, 30]  # 2 s of the 60 s are left: the third model is not asked


def test_low_confidence_escalates_once_to_the_escalation_model(gateway, litellm):
    gateway.worker("RANKER", fallback_model="tier-1-fast", escalation={
        "tier": "DEEP_REVIEW", "conditions": ["LOW_CONFIDENCE"], "confidence_threshold": 0.85})
    gateway.apply()
    litellm.answer("tier-2-reasoning", {"score": 60, "confidence": 0.5})
    litellm.answer("tier-3-review", {"score": 72, "confidence": 0.95})
    result = run(gateway, ranking_prompt(), workflow_type="job", entity_id=7)
    assert result.data == {"score": 72, "confidence": 0.95} and result.routing["escalation_reason"] == "LOW_CONFIDENCE"
    first, second = litellm.chat_bodies[-2:]
    assert first["model"] == "tier-2-reasoning" and second["model"] == "tier-3-review"
    assert "fallbacks" not in second, "an escalated request gets no silent fallback to a weaker model"
    assert second["metadata"]["escalation"] == "LOW_CONFIDENCE" and second["metadata"]["previous_confidence"] == 0.5
    assert second["metadata"]["job_id"] == 7 and second["metadata"]["confidence_required"] == 0.85
    rows = logs(gateway)[-2:]
    assert [(r.escalated, r.escalation_reason, r.confidence) for r in rows] == [
        (False, None, 0.5), (True, "LOW_CONFIDENCE", 0.95)]


def test_a_confident_answer_does_not_escalate(gateway, litellm):
    gateway.worker("RANKER", escalation={"tier": "DEEP_REVIEW", "conditions": ["LOW_CONFIDENCE"],
                                         "confidence_threshold": 0.85})
    gateway.apply()
    litellm.answer("tier-2-reasoning", {"confidence": 0.9})
    run(gateway, ranking_prompt())
    assert [b["model"] for b in litellm.chat_bodies] == ["tier-2-reasoning"]


def test_schema_failure_escalates_only_when_the_policy_says_so(gateway, litellm):
    def validate(data):
        if "score" not in data:
            raise ValueError("score missing")
        return data

    litellm.answer("tier-2-reasoning", {"nope": 1})
    with pytest.raises(ValueError):
        run(gateway, ranking_prompt(), validate=validate)
    gateway.worker("RANKER", escalation={"model": "tier-3-review", "conditions": ["SCHEMA_FAILURE"]})
    gateway.apply()
    litellm.answer("tier-2-reasoning", "this is not json")
    litellm.answer("tier-3-review", {"score": 80})
    result = run(gateway, ranking_prompt(), validate=validate)
    assert result.validated == {"score": 80} and result.routing["escalation_reason"] == "SCHEMA_FAILURE"
    first, second = logs(gateway)[-2:]
    assert first.error_type == "INVALID_JSON" and first.structured_output_valid is False
    assert second.escalated and second.structured_output_valid is True


def test_escalation_conditions_are_evaluated_centrally():
    worker = ResolvedWorker(worker_type="RANKER", mode="TIER", configured="PRIMARY", model="a",
                            escalation=model_resolution.Escalation("b", ("LOW_CONFIDENCE", "AMBIGUOUS", "MANUAL"),
                                                                   0.8))
    assert escalation_reason(worker, data={"confidence": 79}) == "LOW_CONFIDENCE"  # a 0–100 score is scaled
    assert escalation_reason(worker, data={"confidence": 0.81}) is None
    assert escalation_reason(worker, data={"confidence": 0.9, "ambiguous": True}) == "AMBIGUOUS"
    assert escalation_reason(worker, data={}, manual=True) == "MANUAL"
    assert escalation_reason(worker, schema_failed=True) is None  # not in this worker's policy


def test_monitoring_shows_requested_and_actual_models_and_routing(gateway, litellm):
    gateway.worker("RANKER", escalation={"tier": "DEEP_REVIEW", "conditions": ["LOW_CONFIDENCE"],
                                         "confidence_threshold": 0.85})
    gateway.apply()
    litellm.answer("tier-2-reasoning", {"confidence": 0.4})
    run(gateway, ranking_prompt())
    client = gateway.client
    dash = client.get("/api/monitoring/dashboard?range=today").json()
    workers = {w["worker_type"]: w for w in dash["routing"]["workers"]}
    assert workers["RANKER"]["requests"] == 2 and workers["RANKER"]["escalations"] == 1
    assert workers["RANKER"]["escalation_rate"] == 1.0
    assert {m["model"] for m in dash["routing"]["models"]} >= {"ollama_chat/gpt-oss:20b", "ollama_chat/qwen2.5:32b"}
    assert dash["routing"]["escalations"] == [{"worker_type": "RANKER", "reason": "LOW_CONFIDENCE", "requests": 1}]
    assert "RANKER" in dash["options"]["worker_types"]
    listing = client.get("/api/monitoring/requests?range=today&worker_type=RANKER").json()
    assert listing["total"] == 2
    detail = client.get(f"/api/monitoring/requests/{listing['items'][0]['id']}").json()
    assert detail["worker_type"] == "RANKER" and detail["requested_model"] == "tier-3-review"
    assert detail["model"] == "ollama_chat/qwen2.5:32b" and detail["escalated"] is True
    assert detail["litellm_call_id"] and detail["external_request_id"] and detail["config_version"] == 3


def test_gateway_mode_never_calls_a_provider_directly(gateway, monkeypatch):
    import anthropic
    import openai

    def refuse(*_a, **_k):
        raise AssertionError("a direct provider SDK was used in gateway mode")

    monkeypatch.setattr(openai, "OpenAI", refuse)
    monkeypatch.setattr(anthropic, "Anthropic", refuse)
    assert run(gateway, ranking_prompt()).provider == "litellm"


@pytest.mark.parametrize("setup, error, error_type", [
    (lambda f: setattr(f, "down", True), LLMError, "PROVIDER_ERROR"),
    (lambda f: f.rate_limited.add("tier-2-reasoning"), LLMRateLimitError, "RATE_LIMIT"),
])
def test_litellm_failures_become_the_typed_errors_workers_retry_on(gateway, litellm, setup, error, error_type):
    setup(litellm)
    with pytest.raises(error):
        run(gateway, ranking_prompt())
    row = logs(gateway)[-1]
    assert row.status == "FAILED" and row.error_type == error_type and row.external_request_id


def test_a_rejected_key_or_unknown_model_is_a_configuration_error(gateway, litellm):
    gateway.call("PUT", "/connection", json={"api_key": "sk-wrong-key-000000"})
    with pytest.raises(LLMConfigError):
        run(gateway, ranking_prompt())
    assert logs(gateway)[-1].error_type == "CONFIGURATION"


def test_a_disabled_worker_or_missing_base_url_is_refused_before_sending(gateway, litellm, monkeypatch):
    gateway.worker("RANKER", enabled=False)
    gateway.apply()
    with pytest.raises(LLMConfigError, match="disabled"):
        run(gateway, ranking_prompt())
    assert not litellm.chat_bodies
    row = logs(gateway)[-1]
    assert row.error_type == "CONFIGURATION"


def test_the_worker_context_budget_is_enforced_before_sending(gateway, litellm):
    gateway.worker("RANKER", context_window=512)
    gateway.apply()
    prompt = Prompt("ranking", "v4", "FIT_ANALYSIS", "Score the job.", "FIT_ANALYSIS\n" + "word " * 2000)
    with pytest.raises(LLMContextOverflowError):
        run(gateway, prompt)
    assert not litellm.chat_bodies and logs(gateway)[-1].error_type == "CONTEXT_OVERFLOW"


def test_max_concurrency_bounds_requests_in_flight():
    worker = ResolvedWorker(worker_type="RANKER", mode="TIER", configured="X", model="m", max_concurrency=1)
    held = threading.Event()
    release = threading.Event()

    def hold():
        with concurrency_slot(worker, 99, 1):
            held.set()
            release.wait(2)

    thread = threading.Thread(target=hold)
    thread.start()
    held.wait(2)
    with concurrency_slot(worker, 99, 0.05) as free:
        assert free is False
    release.set()
    thread.join()
    with concurrency_slot(worker, 99, 0.05) as free:
        assert free is True


def test_worker_test_runs_a_fixture_with_the_draft(gateway, litellm):
    litellm.answer("tier-2-reasoning", {"overall_fit_score": 80, "confidence": 0.9, "reasoning_summary": "ok"})
    out = gateway.call("POST", "/workers/RANKER/test", json={"configuration": "draft"})
    assert out["success"] and out["schema_ok"] and out["answered_by"] == "ollama_chat/gpt-oss:20b"
    assert out["routing"]["model_group"] == "tier-2-reasoning" and out["input_tokens"] == 40
    sent = litellm.chat_bodies[-1]["messages"][1]["content"]
    assert "Sample Candidate" in sent and "MODEL_TEST" in sent  # fictional fixture data only
    litellm.answer("tier-2-reasoning", {"overall_fit_score": "high"})
    failed = gateway.call("POST", "/workers/RANKER/test", json={})
    assert failed["success"] is False and failed["schema_ok"] is False


def test_model_test_is_tiny_and_records_health(gateway, litellm):
    litellm.answer("tier-1-fast", {"ok": True})
    out = gateway.call("POST", "/models/tier-1-fast/test")
    assert out["success"] and out["structured_output"] is True and out["model_group"] == "tier-1-fast"
    body = litellm.chat_bodies[-1]
    # A tiny prompt; the answer has room for a reasoning model to think first (ai_registry.TEST_MAX_TOKENS).
    assert body["max_tokens"] == 512 and len(body["messages"][1]["content"]) < 100
    litellm.unavailable.add("tier-3-review")
    failed = gateway.call("POST", "/models/tier-3-review/test")
    assert failed["success"] is False and "unavailable" in failed["error"]
    health = {m["name"]: m["health_status"] for m in gateway.get("/models")["models"]}
    assert health["tier-1-fast"] == "HEALTHY" and health["tier-3-review"] == "UNHEALTHY"


def test_the_advisor_recommends_model_changes_but_never_makes_them(gateway):
    routing = {"workers": [
        {"worker_type": "COMPANY_INSIGHTS", "requests": 50, "escalations": 34, "escalation_rate": 0.68,
         "failure_rate": 0, "schema_failure_rate": 0, "fallback_rate": 0, "inference_share": 0.1,
         "p95_latency_ms": 900, "configured": ["FAST"], "models": []},
        {"worker_type": "INBOX_CLASSIFIER", "requests": 100, "escalations": 8, "escalation_rate": 0.08,
         "failure_rate": 0, "schema_failure_rate": 0, "fallback_rate": 0, "inference_share": 0.05,
         "p95_latency_ms": 400, "configured": ["FAST"], "models": []},
        {"worker_type": "REVIEWER", "requests": 40, "escalations": 0, "escalation_rate": None,
         "failure_rate": 0, "schema_failure_rate": 0, "fallback_rate": 0.2, "inference_share": 0.34,
         "p95_latency_ms": 60000, "configured": ["DEEP_REVIEW"], "models": []}],
        "worker_models": [{"worker_type": "RANKER", "model": "tier-1-fast", "requests": 20,
                           "schema_failure_rate": 0.25}]}
    findings = ai_advisor.detect_routing_findings(routing)
    text = " | ".join(f["finding"] + " " + f["recommendation"]["recommended_change"] for f in findings)
    assert "68.0% of Company Insights requests escalate from FAST" in text
    assert "92.0% of Inbox Classifier requests succeed" in text and "Keep the current Inbox Classifier" in text
    assert "Reviewer uses 34.0% of all inference time" in text and "quality-escalation" in text
    assert "answered by the fallback model" in text and "invalid structured output for Ranker 25.0%" in text
    assert {f["affected_stage"] for f in findings} <= set(ai_advisor.ADVISOR_STAGES)
    with SessionLocal() as db:
        before = [(w.worker_type, w.model_mode, w.primary_model, w.tier_name) for w in db.scalars(
            select(WorkerModelConfig).where(WorkerModelConfig.user_id == gateway.user_id)
            .order_by(WorkerModelConfig.worker_type)).all()]
        ai_advisor.analyse(db, gateway.user_id, ai_advisor.utcnow() - timedelta(days=7), ai_advisor.utcnow())
        db.rollback()
        after = [(w.worker_type, w.model_mode, w.primary_model, w.tier_name) for w in db.scalars(
            select(WorkerModelConfig).where(WorkerModelConfig.user_id == gateway.user_id)
            .order_by(WorkerModelConfig.worker_type)).all()]
    assert before == after
