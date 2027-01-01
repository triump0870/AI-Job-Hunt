"""Saved connections: which provider serves a catalog model, without anything above the model changing."""
import json
import sys
import uuid
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import select

from app.db import SessionLocal
from app.models import AIConfigAuditEntry, AIConnection, AIModel, ModelRouteState, ProviderCooldown
from app.services import failover, model_health, model_resolution
from app.services.ai_connections import ready_connections
from app.services.ai_workers import WORKERS
from app.services.llm import LLMConfigError, LLMError, LLMRateLimitError
from app.services.llm.providers import connections as served
from app.services.user_settings import ai_ready
from app.settings import get_settings
from tests.litellm_fake import BASE, MASTER_KEY, account, litellm  # noqa: F401  (fixtures)
from tests.test_litellm_gateway import logs, ranking_prompt, run

KEY = "sk-or-secret-key-1234"


class Provider:
    """OpenRouter, OpenAI or any compatible server, told apart by host."""

    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.status: dict[str, int] = {}  # host → what it answers instead
        self.headers: dict[str, str] = {}
        self.down: set[str] = set()
        self.body: dict | None = None

    @property
    def bodies(self):
        return [json.loads(r.content) for r in self.requests if r.url.path.endswith("/chat/completions")]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.host in self.down:
            raise httpx.ConnectError("refused")
        status = self.status.get(request.url.host)
        if status:
            return httpx.Response(status, json={"error": {"message": f"answered {status}"}}, headers=self.headers)
        if self.body is not None:
            return httpx.Response(200, json=self.body)
        if request.method == "GET":
            return httpx.Response(200, json={"data": [{"id": "b-model"}, {"id": "a-model"}]})
        model = json.loads(request.content)["model"]
        return httpx.Response(200, headers=self.headers, json={
            "model": model, "choices": [{"message": {"content": '{"ok": true, "confidence": 0.9}'}}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 10, "cost": 0.0025,
                      "prompt_tokens_details": {"cached_tokens": 20}}})


@pytest.fixture
def provider(monkeypatch):
    fake = Provider()
    served.use_transport(httpx.MockTransport(fake))
    for name, value in {"model_market_enabled": False, "openrouter_require_free": False, "llm_max_retries": 0}.items():
        monkeypatch.setattr(get_settings(), name, value)
    yield fake
    served.use_transport(None)


@pytest.fixture
def gateway(account):  # noqa: F811
    """Only the Ranker on: a setup is served from one place, and these tests move the Ranker's models."""
    account.call("POST", "/models/sync")
    for worker in WORKERS:
        if worker != "RANKER":
            account.worker(worker, enabled=False)
    account.apply()
    account.gateway(True)
    return account


def connect(account, preset="openrouter", **fields):  # noqa: F811
    return account.call("POST", "/connections", 201, json={"preset": preset, "api_key": KEY, **fields})


def serve(account, model, connection, upstream=None):  # noqa: F811
    return account.call("PUT", f"/models/{model}/connection", json={
        "revision": account.revision(), "connection_id": connection and connection["id"], "upstream_model": upstream})


# ───────────── the swap ─────────────

def test_moving_a_model_changes_only_who_answers(gateway, litellm, provider):  # noqa: F811
    gateway.worker("RANKER", fallback_model="tier-3-review", max_output_tokens=700)
    gateway.apply()
    run(gateway, ranking_prompt())
    before = model_resolution.get(gateway.user_id, "RANKER")

    connection = connect(gateway)
    serve(gateway, "tier-2-reasoning", connection, "vendor/reasoner")
    serve(gateway, "tier-3-review", connection, "vendor/reviewer")
    run(gateway, ranking_prompt())
    assert not provider.bodies, "a move is not live until it is applied"
    gateway.apply()
    asked = len(litellm.chat_bodies)
    result = run(gateway, ranking_prompt())
    after = model_resolution.get(gateway.user_id, "RANKER")
    assert (after.model, after.chain(), after.max_output_tokens) == (before.model, before.chain(), 700)
    assert len(litellm.chat_bodies) == asked and result.provider == "openrouter"
    request, body = provider.requests[-1], provider.bodies[-1]
    assert str(request.url) == "https://openrouter.ai/api/v1/chat/completions"
    assert request.headers["authorization"] == f"Bearer {KEY}"
    assert (body["model"], body["max_tokens"], body["usage"]) == ("vendor/reasoner", 700, {"include": True})
    assert not {"metadata", "drop_params", "num_retries", "timeout"} & set(body)  # LiteLLM's own, and our job ids
    first, _between, last = logs(gateway)
    assert (first.provider, first.connection_id, last.provider) == ("litellm", None, "openrouter")
    assert last.connection_id and last.requested_model == last.model_group == "tier-2-reasoning"
    assert last.model == "vendor/reasoner" and last.estimated_cost == Decimal("0.0025")
    assert (last.input_tokens, last.cache_read_tokens, last.cost_source) == (100, 20, "provider_reported")
    assert last.external_request_id


def test_rolling_back_gives_the_model_back_to_litellm(gateway, litellm, provider):  # noqa: F811
    known = gateway_model(gateway, "tier-2-reasoning")
    serve(gateway, "tier-2-reasoning", connect(gateway), "vendor/reasoner")
    assert gateway_model(gateway, "tier-2-reasoning")["context_window"] is None  # another model: nothing is assumed
    gateway.apply()
    old = next(v for v in gateway.get("/versions")["versions"] if v["version"] == 2)
    gateway.call("POST", f"/versions/{old['id']}/restore")
    run(gateway, ranking_prompt())
    assert litellm.chat_bodies[-1]["model"] == "tier-2-reasoning" and not provider.bodies
    now = gateway_model(gateway, "tier-2-reasoning")
    assert {k: now[k] for k in ("connection_id", "provider", "underlying_model", "context_window")} == {
        k: known[k] for k in ("connection_id", "provider", "underlying_model", "context_window")}


def gateway_model(account, name):  # noqa: F811
    return next(m for m in account.get("")["models"] if m["name"] == name)


def test_a_litellm_sync_leaves_a_moved_model_alone(gateway, provider):
    connection = connect(gateway)
    serve(gateway, "tier-2-reasoning", connection, "vendor/reasoner")
    gateway.call("POST", "/models/sync")
    model = gateway_model(gateway, "tier-2-reasoning")
    assert (model["connection_id"], model["underlying_model"]) == (connection["id"], "vendor/reasoner")


# ───────────── backups across providers ─────────────

def test_a_setup_never_mixes_litellm_and_a_connection(gateway, litellm, provider):  # noqa: F811
    """Not as a backup, not as an escalation, and not one worker here and another there."""
    serve(gateway, "tier-2-reasoning", connect(gateway), "vendor/reasoner")
    for changes in ({"fallback_model": "tier-3-review"}, {"fallback_model": None, "secondary_models": ["tier-3-review"]},
                    {"secondary_models": None, "escalation": {"model": "tier-3-review",
                                                              "conditions": ["SCHEMA_FAILURE"]}}):
        gateway.worker("RANKER", **changes)
        refused = gateway.apply(422)["detail"]["validation"]["errors"]
        assert any("Serve every model from one place" in e["message"] for e in refused), changes
    gateway.worker("RANKER", escalation=None)
    gateway.worker("REVIEWER", enabled=True)
    assert any("Serve every model from one place" in e["message"]
               for e in gateway.apply(422)["detail"]["validation"]["errors"])


def test_a_mixed_setup_that_got_through_sends_nothing(gateway, litellm, provider):  # noqa: F811
    from app.models import AIConfigVersion

    connection = connect(gateway)
    serve(gateway, "tier-2-reasoning", connection, "vendor/reasoner")
    serve(gateway, "tier-3-review", connection, "vendor/reviewer")
    gateway.worker("RANKER", fallback_model="tier-3-review")
    gateway.apply()
    with SessionLocal() as db:
        row = db.scalar(select(AIConfigVersion).where(AIConfigVersion.user_id == gateway.user_id)
                        .order_by(AIConfigVersion.version_number.desc()).limit(1))
        stored = json.loads(json.dumps(row.configuration_snapshot))
        stored["models"]["tier-3-review"].update(connection_id=None, upstream_model=None)
        row.configuration_snapshot = stored
        db.commit()
    model_resolution.invalidate()
    with pytest.raises(LLMConfigError, match="mixes models"):
        run(gateway, ranking_prompt())
    assert not provider.bodies and not litellm.chat_bodies


def test_every_model_behind_a_refused_key_is_skipped(gateway, provider):
    connection = connect(gateway)
    serve(gateway, "tier-2-reasoning", connection, "one")
    serve(gateway, "tier-3-review", connection, "two")
    gateway.worker("RANKER", fallback_model="tier-3-review")
    gateway.apply()
    provider.status["openrouter.ai"] = 401
    with pytest.raises(LLMConfigError, match="refused the API key"):
        run(gateway, ranking_prompt())
    assert [b["model"] for b in provider.bodies] == ["one"]


# ───────────── health follows the model, and starts again when it moves ─────────────

def test_a_429_rests_the_model_and_moving_it_clears_the_rest(gateway, litellm, provider):  # noqa: F811
    serve(gateway, "tier-2-reasoning", connect(gateway), "vendor/reasoner")
    gateway.worker("RANKER", fallback_model=None, secondary_models=None)
    gateway.apply()
    provider.status["openrouter.ai"], provider.headers = 429, {"retry-after": "600"}
    with pytest.raises(LLMRateLimitError):
        run(gateway, ranking_prompt())
    assert model_health.limited_until(gateway.user_id, "tier-2-reasoning", "RANKER")
    with SessionLocal() as db:
        assert db.scalar(select(ProviderCooldown.provider).where(ProviderCooldown.user_id == gateway.user_id)) == \
            "MODEL:TIER-2-REASONING"
    serve(gateway, "tier-2-reasoning", None)
    assert model_health.limited_until(gateway.user_id, "tier-2-reasoning", "RANKER"), "not until it is applied"
    gateway.apply()
    assert not model_health.limited_until(gateway.user_id, "tier-2-reasoning", "RANKER")
    with SessionLocal() as db:
        for table in (ProviderCooldown, ModelRouteState):
            assert db.scalars(select(table).where(table.user_id == gateway.user_id)).all() == []
        since = model_health.utcnow().replace(year=2000)
        assert model_health.window_stats(db, gateway.user_id, "tier-2-reasoning", since=since).samples == 0
    assert run(gateway, ranking_prompt()).provider == "litellm"


def test_health_and_suggestions_see_requests_through_a_connection(gateway, provider):
    from app.services import model_market

    serve(gateway, "tier-2-reasoning", connect(gateway), "vendor/reasoner")
    gateway.apply()
    run(gateway, ranking_prompt())
    since = model_health.utcnow().replace(year=2000)
    with SessionLocal() as db:
        assert model_health.window_stats(db, gateway.user_id, "tier-2-reasoning", since=since).samples == 1
        assert ("RANKER", "tier-2-reasoning") in model_health.candidate_routes(db, gateway.user_id, since)
        assert "tier-2-reasoning" in str(model_market.telemetry(db, gateway.user_id))


# ───────────── money ─────────────

@pytest.mark.parametrize("paid", ["model", "backup", "escalation"])
def test_the_free_only_guard_covers_the_whole_chain(gateway, provider, monkeypatch, paid):
    monkeypatch.setattr(get_settings(), "openrouter_require_free", True)
    connection = connect(gateway)
    for name, role in (("tier-2-reasoning", "model"), ("tier-3-review", "backup"), ("cloud-mini", "escalation")):
        serve(gateway, name, connection, f"vendor/{role}" + ("" if role == paid else ":free"))
    gateway.worker("RANKER", fallback_model="tier-3-review",
                   escalation={"model": "cloud-mini", "conditions": ["SCHEMA_FAILURE"]})
    gateway.apply()
    with pytest.raises(LLMConfigError, match="free-only guard"):
        run(gateway, ranking_prompt())
    assert not provider.requests, "nothing may be sent before the whole chain is known to be free"


# ───────────── without LiteLLM ─────────────

def test_an_account_can_run_without_litellm(account, provider, monkeypatch):  # noqa: F811
    monkeypatch.setattr(get_settings(), "litellm_base_url", None)
    account.call("PUT", "/gateway", 422, json={"enabled": True})
    connection = connect(account, "custom", name="My Ollama", base_url="http://localhost:11434/v1/", api_key="")
    serve(account, "local", connection, "llama3.2:3b")
    refused = account.apply(422)["detail"]["validation"]["errors"] if account.gateway(True) else []
    assert any("goes to LiteLLM, which has no base URL" in e["message"] for e in refused)
    for tier in ("FAST", "PRIMARY_REASONING", "DEEP_REASONING"):
        account.call("PUT", f"/tiers/{tier}", json={"revision": account.revision(), "litellm_model_name": "local"})
    draft = account.get("")["draft"]
    for name, tier in draft["tiers"].items():
        if tier["model"] and tier["model"] != "local":
            account.call("PUT", f"/tiers/{name}", json={"revision": account.revision(), "litellm_model_name": "local"})
    account.apply()
    with SessionLocal() as db:
        assert ai_ready(db, account.user_id) == (True, "")
    assert run(account, ranking_prompt()).provider == "custom"
    request = provider.requests[-1]
    assert str(request.url) == "http://localhost:11434/v1/chat/completions" and "authorization" not in request.headers
    row = logs(account)[-1]
    assert (row.cost_source, row.estimated_cost) == ("unknown", None)  # nobody said what it cost


# ───────────── what each provider is sent ─────────────

def test_openai_gets_its_own_name_for_the_answer_limit(gateway, provider):
    serve(gateway, "tier-2-reasoning", connect(gateway, "openai"), "gpt-x")
    gateway.worker("RANKER", max_output_tokens=900)
    gateway.apply()
    run(gateway, ranking_prompt())
    body = provider.bodies[-1]
    assert body["max_completion_tokens"] == 900 and "max_tokens" not in body and "usage" not in body
    assert logs(gateway)[-1].cost_source != "provider_reported"


def test_anthropic_is_called_natively(gateway, monkeypatch, provider):
    seen: dict = {}

    def client(**options):
        seen.update(options)

        def create(**request):
            seen["request"] = request
            return SimpleNamespace(content=[SimpleNamespace(text='{"ok": true}')], model="claude-x", usage=SimpleNamespace(
                input_tokens=80, cache_read_input_tokens=20, cache_creation_input_tokens=0, output_tokens=10))
        return SimpleNamespace(messages=SimpleNamespace(create=create))

    monkeypatch.setitem(sys.modules, "anthropic", SimpleNamespace(Anthropic=client))
    serve(gateway, "tier-2-reasoning", connect(gateway, "anthropic"), "claude-x")
    gateway.worker("RANKER", max_output_tokens=900, temperature=0.1)
    gateway.apply()
    result = run(gateway, ranking_prompt())
    assert (seen["api_key"], seen["base_url"], seen["max_retries"]) == (KEY, "https://api.anthropic.com", 0)
    assert (seen["request"]["max_tokens"], seen["request"]["temperature"]) == (900, 0.1)
    assert not {"response_format", "drop_params"} & set(seen["request"])
    assert "response_format" in result.routing["params_withheld"]
    row = logs(gateway)[-1]
    assert (row.provider, row.schema_enforcement, row.input_tokens) == ("anthropic", "prompt_only", 100)
    assert row.external_request_id


def test_a_second_litellm_can_serve_a_model(gateway, litellm, provider):  # noqa: F811
    serve(gateway, "tier-2-reasoning", connect(gateway, "litellm", base_url=BASE, api_key=MASTER_KEY), "tier-1-fast")
    gateway.apply()
    run(gateway, ranking_prompt())
    assert litellm.chat_bodies[-1]["model"] == "tier-1-fast"
    row = logs(gateway)[-1]
    assert (row.requested_model, row.model_group) == ("tier-2-reasoning", "tier-2-reasoning")


def test_an_upstream_failure_inside_a_200_is_a_failure(gateway, provider):
    connection = connect(gateway)
    serve(gateway, "tier-2-reasoning", connection, "vendor/reasoner")
    serve(gateway, "tier-3-review", connection, "vendor/reviewer")
    gateway.worker("RANKER", fallback_model="tier-3-review")
    gateway.apply()
    provider.body = {"error": {"code": 502, "message": "upstream is down"}}
    with pytest.raises(LLMError, match="upstream is down"):
        run(gateway, ranking_prompt())
    assert [b["model"] for b in provider.bodies] == ["vendor/reasoner", "vendor/reviewer"]


# ───────────── keys ─────────────

def test_a_key_is_stored_encrypted_and_never_returned(gateway, provider):
    connection = connect(gateway)
    assert KEY not in json.dumps([connection, gateway.get("/connections"), gateway.get("")])
    with SessionLocal() as db:
        audit = db.scalars(select(AIConfigAuditEntry).where(AIConfigAuditEntry.user_id == gateway.user_id)).all()
        assert audit and KEY not in json.dumps([[row.changes, row.sync_result, row.error] for row in audit])
    assert connection["api_key_hint"] == "…1234"
    with SessionLocal() as db:
        assert KEY not in db.get(AIConnection, connection["id"]).api_key_enc
        ready = ready_connections(db, gateway.user_id)[connection["id"]]
        assert ready.api_key == KEY and KEY not in repr(ready)


def test_a_settings_key_only_ever_goes_to_its_own_provider(gateway, provider):
    gateway.client.put("/api/settings/keys", json={"openrouter": "sk-or-from-settings"}).raise_for_status()
    own = connect(gateway, api_key="")
    elsewhere = connect(gateway, name="Proxy", base_url="https://proxy.example.com/v1", api_key="")
    assert (own["api_key_source"], elsewhere["api_key_source"]) == ("settings", None)
    assert gateway.call("POST", f"/connections/{elsewhere['id']}/test")["success"] is False
    assert not provider.requests


@pytest.mark.parametrize("url", ["ftp://x.example.com", "https://user:pass@x.example.com", "https://x.example.com/?k=1",
                                 "x.example.com", "https://"])
def test_an_address_must_be_a_plain_web_address(gateway, url):
    gateway.call("POST", "/connections", 422, json={"preset": "custom", "base_url": url})


# ───────────── tests, changes, removal ─────────────

def test_testing_a_connection_checks_the_key_and_lists_models(gateway, provider):
    connection = connect(gateway)
    report = gateway.call("POST", f"/connections/{connection['id']}/test")
    assert report["success"] and report["models"] == ["a-model", "b-model"]
    assert [r.url.path for r in provider.requests] == ["/api/v1/key", "/api/v1/models"]  # OpenRouter's list is public
    provider.status["openrouter.ai"] = 401
    assert gateway.call("POST", f"/connections/{connection['id']}/test")["status"] == "AUTH_FAILED"


def test_a_model_and_a_worker_can_be_tested_before_applying(gateway, provider):
    serve(gateway, "tier-2-reasoning", connect(gateway), "vendor/reasoner")
    assert gateway.call("POST", "/models/tier-2-reasoning/test")["success"] is True
    gateway.call("POST", "/workers/RANKER/test")
    assert [b["model"] for b in provider.bodies] == ["vendor/reasoner"] * 2
    provider.status["openrouter.ai"] = 404
    assert gateway.call("POST", "/models/tier-2-reasoning/test")["success"] is False
    assert gateway_model(gateway, "tier-2-reasoning")["health_status"] == "UNHEALTHY"


def test_a_connection_in_use_cannot_be_removed(gateway, provider):
    connection = connect(gateway)
    serve(gateway, "tier-2-reasoning", connection, "vendor/reasoner")
    gateway.apply()
    serve(gateway, "tier-2-reasoning", None)  # still what runs, until the draft is applied
    gateway.call("DELETE", f"/connections/{connection['id']}", 409)
    used = gateway.get("/versions")["versions"][0]
    gateway.apply()
    gateway.call("DELETE", f"/connections/{connection['id']}")
    with SessionLocal() as db:
        assert db.get(AIConnection, connection["id"]).api_key_enc is None
    refused = gateway.call("POST", f"/versions/{used['id']}/restore", 422)["detail"]["validation"]["errors"]
    assert any("was removed" in e["message"] for e in refused)
    connect(gateway)  # its name is free again


def test_another_account_cannot_use_or_see_a_connection(gateway, provider):
    from fastapi.testclient import TestClient

    from app.main import app
    from tests.litellm_fake import Account

    connection = connect(gateway)
    client, email = TestClient(app), f"other-{uuid.uuid4().hex}@example.com"
    created = client.post("/api/auth/signup", json={"email": email, "password": "a password for tests",
                                                    "confirm_password": "a password for tests"})
    other = Account(client, created.json()["user"]["id"], email)
    assert other.get("/connections")["connections"] == []
    for method, path in (("PUT", ""), ("DELETE", ""), ("POST", "/test")):
        other.call(method, f"/connections/{connection['id']}{path}", 404, **({"json": {}} if method == "PUT" else {}))
    other.call("PUT", "/models/mine/connection", 404, json={"connection_id": connection["id"]})


def test_embeddings_stay_on_litellm(gateway, provider):
    connection = connect(gateway)
    with SessionLocal() as db:
        db.add(AIModel(user_id=gateway.user_id, litellm_model_name="vectors", display_name="vectors",
                       model_type="EMBEDDING", embedding_dimensions=8))
        db.commit()
    gateway.call("PUT", "/models/vectors/connection", 422, json={"connection_id": connection["id"]})


def test_nothing_changes_for_an_account_without_connections(gateway, litellm, provider):  # noqa: F811
    run(gateway, ranking_prompt())
    assert not provider.requests and litellm.chat_bodies[-1]["drop_params"] is True
    row = logs(gateway)[-1]
    assert (row.provider, row.connection_id) == ("litellm", None)
    assert failover.enabled(gateway.user_id)


def test_only_the_llm_layer_reads_connection_keys():
    from pathlib import Path

    users = {str(p) for p in Path("app").rglob("*.py") if "ready_connections" in p.read_text()}
    assert users == {"app/services/ai_connections.py", "app/services/llm/client.py"}
