"""The provider port (app.services.llm.providers): every adapter answers and fails in the same terms.

Each provider is faked at its own edge (the SDK module, or LiteLLM's HTTP API), so the request it really receives and
its own answer shape are what is checked.
"""
from __future__ import annotations

import ast
import json
import sys
from dataclasses import replace
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

import app.main  # noqa: F401  migrates the test database, as every API test does
from app.services.external_api import RateLimitedCooldown
from app.services.llm import (
    LLMConfigError,
    LLMContextOverflowError,
    LLMError,
    LLMRateLimitError,
    LLMTimeoutError,
)
from app.services.llm import providers as registry
from app.services.llm.errors import from_provider
from app.services.llm.providers import base
from app.services.llm.providers.base import ChatRequest, EmbedRequest, ProviderError
from app.settings import get_settings
from tests.litellm_fake import (  # noqa: F401  (fixture)
    BASE,
    MASTER_KEY,
    embedding_deployment,
    litellm,
)

REQUEST = ChatRequest(model="some-model", system="SYSTEM", user="USER", timeout=30, retries=1)
SDK_PROVIDERS = ("openai", "openrouter", "anthropic", "gemini")


class Sdk:
    """The three SDKs, answering in their own shapes: 100 tokens in (20 of them cached), 10 out."""

    def __init__(self):
        self.client: dict = {}
        self.request: dict = {}
        self.error: Exception | None = None
        self.text: str | None = '{"ok": true}'
        self.reported = True  # False: an answer naming neither its model nor its usage

    def _call(self, request: dict, answer: SimpleNamespace) -> SimpleNamespace:
        self.request = request
        if self.error:
            raise self.error
        return answer

    def openai(self, **options):
        self.client = options
        choices = [] if self.text is None else [SimpleNamespace(message=SimpleNamespace(content=self.text))]
        facts = {"model": "answered", "usage": SimpleNamespace(
            prompt_tokens=100, completion_tokens=10, cost=0.5,
            prompt_tokens_details=SimpleNamespace(cached_tokens=20))} if self.reported else {}
        return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(
            create=lambda **kw: self._call(kw, SimpleNamespace(choices=choices, **facts)))))

    def anthropic(self, **options):
        self.client = options
        content = None if self.text is None else [SimpleNamespace(text=self.text)]
        facts = {"model": "answered", "usage": SimpleNamespace(
            input_tokens=80, cache_read_input_tokens=20, output_tokens=10)} if self.reported else {}
        return SimpleNamespace(messages=SimpleNamespace(
            create=lambda **kw: self._call(kw, SimpleNamespace(content=content, **facts))))

    def gemini(self, **options):
        self.client = options
        facts = {"model_version": "answered", "usage_metadata": SimpleNamespace(
            prompt_token_count=100, cached_content_token_count=20, candidates_token_count=10)} if self.reported else {}
        return SimpleNamespace(models=SimpleNamespace(
            generate_content=lambda **kw: self._call(kw, SimpleNamespace(text=self.text, **facts))))


@pytest.fixture
def sdk(monkeypatch):
    fake = Sdk()
    google = ModuleType("google")
    google.genai = SimpleNamespace(Client=fake.gemini)
    monkeypatch.setitem(sys.modules, "openai", SimpleNamespace(OpenAI=fake.openai))
    monkeypatch.setitem(sys.modules, "anthropic", SimpleNamespace(Anthropic=fake.anthropic))
    monkeypatch.setitem(sys.modules, "google", google)
    monkeypatch.setattr(get_settings(), "openrouter_fallback_models", "")
    return fake


def direct(name: str, key: str | None = "test-key"):
    return registry.direct(name, {name: key}, get_settings())


def gateway(key: str = MASTER_KEY):
    return registry.LiteLLM(BASE, key, None)


# ───────────── the same answer, whoever gives it ─────────────

@pytest.mark.parametrize("name", SDK_PROVIDERS)
def test_an_sdk_answer_is_read_the_same_way(sdk, name):
    adapter = direct(name)
    adapter.check(REQUEST)
    answer = adapter.chat(REQUEST)
    assert (json.loads(answer.text), answer.model, answer.problem) == ({"ok": True}, "answered", None)
    usage = answer.usage
    assert (usage.input_tokens, usage.output_tokens, usage.cache_read_tokens, usage.uncached_input_tokens) == (
        100, 10, 20, 80)
    assert usage.reported_cost == (0.5 if name == "openrouter" else None)  # only OpenRouter states its price


def test_a_gateway_answer_carries_its_facts(litellm):  # noqa: F811
    answer = gateway().chat(replace(REQUEST, model="tier-1-fast"))
    assert json.loads(answer.text)["ok"] is True
    assert (answer.model, answer.model_group, answer.fallback_used) == ("ollama_chat/llama3.2:3b", "tier-1-fast", False)
    assert (answer.usage.input_tokens, answer.usage.output_tokens, answer.usage.reasoning_tokens) == (40, 12, 5)
    assert (answer.overhead_ms, answer.generation_ms) == (40, 860)
    assert answer.request_id and answer.call_id


@pytest.mark.parametrize("name", SDK_PROVIDERS)
def test_what_a_provider_does_not_report_stays_unknown(sdk, name):
    sdk.reported = False
    answer = direct(name).chat(REQUEST)
    assert answer.model is None and answer.usage is None


@pytest.mark.parametrize("name", ["openai", "openrouter", "anthropic"])
def test_an_answer_without_a_message_keeps_what_was_reported(sdk, name):
    sdk.text = None
    answer = direct(name).chat(REQUEST)
    assert answer.problem is not None and answer.usage.input_tokens == 100


# ───────────── what each provider is sent ─────────────

def test_each_provider_gets_its_own_request(sdk):
    asked, both = "SYSTEM" + base.JSON_INSTRUCTION, [{"role": "user", "content": "USER"}]
    direct("openai").chat(REQUEST)
    assert sdk.client == {"api_key": "test-key", "timeout": 30, "max_retries": 1}
    assert sdk.request == {"model": "some-model", "response_format": {"type": "json_object"},
                           "messages": [{"role": "system", "content": "SYSTEM"}, *both]}
    direct("openrouter").chat(replace(REQUEST, fallbacks=("backup", "some-model")))
    assert sdk.client["base_url"] == get_settings().openrouter_base_url
    assert sdk.request["messages"][0]["content"] == asked
    assert sdk.request["extra_body"] == {"usage": {"include": True}, "models": ["backup"]}
    direct("anthropic").chat(REQUEST)
    assert sdk.request == {"model": "some-model", "max_tokens": 5000, "system": asked, "messages": both}
    direct("gemini").chat(REQUEST)
    assert sdk.client == {"api_key": "test-key", "http_options": {"timeout": 30_000}}
    assert sdk.request == {"model": "some-model", "contents": "USER", "config": {
        "system_instruction": "SYSTEM", "response_mime_type": "application/json"}}


def test_the_gateway_is_asked_for_one_model_once_and_sent_metadata_only_when_given(litellm):  # noqa: F811
    request = replace(REQUEST, model="tier-1-fast", params={"temperature": 0.2}, telemetry={"stage": "RANKER"})
    gateway().chat(request)
    gateway().chat(replace(request, fallbacks=("cloud-mini",), retries=3, metadata={"worker": "RANKER"}))
    plain, full = litellm.chat_bodies
    assert set(plain) == {"model", "messages", "temperature", "timeout", "num_retries"}  # telemetry is never sent
    assert "fallbacks" not in full and full["num_retries"] == 0 and full["metadata"] == {"worker": "RANKER"}


# ───────────── the same failures ─────────────

@pytest.mark.parametrize("name", SDK_PROVIDERS)
def test_a_missing_key_is_refused_before_anything_is_sent(sdk, name):
    with pytest.raises(ProviderError) as refused:
        direct(name, key=None).check(REQUEST)
    assert refused.value.kind == base.NOT_CONFIGURED and f"{name.upper()}_API_KEY is missing" in str(refused.value)


@pytest.mark.parametrize("name", SDK_PROVIDERS)
@pytest.mark.parametrize("error,kind", [
    (type("APITimeoutError", (Exception,), {})("slow"), base.TIMEOUT),
    (type("RateLimitError", (Exception,), {})("busy"), base.RATE_LIMIT),
    (type("APIError", (Exception,), {"status_code": 429})("busy"), base.RATE_LIMIT),
    (Exception("maximum context length is 8192"), base.TOO_LARGE),
    (ConnectionError("down"), base.FAILED)])
def test_sdk_failures_have_a_kind(sdk, name, error, kind):
    sdk.error = error
    with pytest.raises(ProviderError) as failed:
        direct(name).chat(REQUEST)
    assert failed.value.kind == kind and failed.value.__cause__ is error


def test_gateway_failures_have_a_kind(litellm):  # noqa: F811
    def kind(adapter, model="tier-1-fast"):
        with pytest.raises(ProviderError) as failed:
            adapter.chat(replace(REQUEST, model=model))
        return failed.value.kind
    assert kind(gateway("wrong-key")) == base.AUTH
    assert kind(gateway(), "no-such-model") == base.MODEL_MISSING
    litellm.unavailable = {"tier-1-fast"}
    assert kind(gateway()) == base.FAILED
    litellm.rate_limited = {"cloud-mini"}
    assert kind(gateway(), "cloud-mini") == base.RATE_LIMIT


def test_a_running_cooldown_passes_through_because_nothing_was_sent(litellm, monkeypatch):  # noqa: F811
    from app.services.litellm_client import LiteLLMAPI

    def held(*_args, **_kwargs):
        raise RateLimitedCooldown("LITELLM:some-model", 30)
    monkeypatch.setattr(LiteLLMAPI, "chat", held)
    with pytest.raises(RateLimitedCooldown):
        gateway().chat(REQUEST)


@pytest.mark.parametrize("kind,error", [
    (base.NOT_CONFIGURED, LLMConfigError), (base.AUTH, LLMConfigError), (base.MODEL_MISSING, LLMConfigError),
    (base.TIMEOUT, LLMTimeoutError), (base.RATE_LIMIT, LLMRateLimitError), (base.TOO_LARGE, LLMContextOverflowError),
    (base.REJECTED, LLMError), (base.FAILED, LLMError)])
def test_each_kind_is_the_error_workers_know(kind, error):
    typed = from_provider(ProviderError(kind, "why"))
    assert type(typed) is error and str(typed) == "why"


def test_the_free_only_guard_covers_every_model_that_could_answer(sdk, monkeypatch):
    request = replace(REQUEST, model="openrouter/free", require_free=True)
    direct("openrouter").check(request)
    with pytest.raises(ProviderError, match="vendor/paid"):
        direct("openrouter").check(replace(request, fallbacks=("vendor/paid",)))
    monkeypatch.setattr(get_settings(), "openrouter_fallback_models", "vendor/a:free, vendor/server-paid")
    with pytest.raises(ProviderError, match="vendor/server-paid"):
        direct("openrouter").check(request)


def test_an_unknown_provider_is_a_configuration_error():
    with pytest.raises(ProviderError, match="Unsupported LLM_PROVIDER=nobody"):
        direct("nobody")


# ───────────── embeddings ─────────────

def test_embeddings_come_back_in_order_from_every_provider_that_makes_them(litellm):  # noqa: F811
    litellm.deployments.append(embedding_deployment("embedder", "ollama/nomic", size=16))
    request = EmbedRequest(model="embedder", texts=["python backend", "gardening"], dimensions=16, timeout=5)
    ours, theirs = registry.Mock().embed(request), gateway().embed(request)
    assert theirs.vectors == ours.vectors and len(ours.vectors) == 2  # the fake proxy hashes words the same way
    assert (theirs.model, theirs.input_tokens) == ("ollama/nomic", 14)


def test_an_existing_index_keeps_its_identity():
    """Changing this hash makes every account build its search index again."""
    from app.services.embeddings import EmbeddingModel

    assert EmbeddingModel("litellm", "embedder", "ollama/nomic", 768).identity_hash == "683619f2928a6ebd26ec13d115338d23449c662c92aaefd30fd16c7f722d5f29"


# ───────────── the boundary ─────────────

def test_only_the_adapters_import_a_provider_sdk():
    app, sdks = Path(registry.__file__).resolve().parents[3], {"openai", "anthropic", "google"}
    offenders = []
    for path in app.rglob("*.py"):
        if Path(registry.__file__).parent in path.parents:
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            names = ([a.name for a in node.names] if isinstance(node, ast.Import)
                     else [f"{node.module}.{a.name}" for a in node.names]
                     if isinstance(node, ast.ImportFrom) and node.module and not node.level else [])
            offenders += [f"{path.name}: {n}" for n in names if n.split(".")[0] in sdks
                          and (not n.startswith("google") or n.startswith("google.genai"))]
    assert offenders == []
