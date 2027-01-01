"""The provider port (app.services.llm.providers): what OpenRouter is sent, and how its answers and failures are read."""
from __future__ import annotations

import ast
import json
from dataclasses import replace
from pathlib import Path

import httpx
import pytest

import app.main  # noqa: F401  migrates the test database, as every API test does
from app.services.external_api import RateLimitedCooldown
from app.services.llm import (
    LLMConfigError,
    LLMContextOverflowError,
    LLMError,
    LLMRateLimitError,
    LLMTimeoutError,
    providers,
)
from app.services.llm.errors import from_provider
from app.services.llm.providers import base
from app.services.llm.providers.base import ChatRequest, EmbedRequest, ProviderError
from app.services.llm.providers.mock import Mock
from app.services.llm.providers.openrouter import OpenRouter, use_transport
from app.settings import get_settings
from tests.openrouter_fake import API_KEY

REQUEST = ChatRequest(model="tier-1-fast", system="SYSTEM", user="USER", timeout=30)


def provider(key: str | None = API_KEY) -> OpenRouter:
    return OpenRouter(key, None, get_settings())


def answering(status: int, body: object, headers: dict[str, str] | None = None) -> None:
    """Every request gets this answer."""
    use_transport(httpx.MockTransport(lambda _request: httpx.Response(status, json=body, headers=headers)))


def failure(model: str = "tier-1-fast", key: str | None = API_KEY) -> ProviderError:
    with pytest.raises(ProviderError) as failed:
        provider(key).chat(replace(REQUEST, model=model))
    return failed.value


# ───────────── what is sent ─────────────

def test_one_model_is_asked_once_and_telemetry_is_never_sent(openrouter, monkeypatch):
    monkeypatch.setattr(get_settings(), "openrouter_max_tokens", None)
    provider().chat(replace(REQUEST, params={"temperature": 0.2, "reasoning_effort": "low"}, telemetry={"stage": "RANKER"}))
    (_method, path, body), = openrouter.calls
    assert path == "/chat/completions"
    assert body == {"model": "tier-1-fast", "temperature": 0.2, "reasoning": {"effort": "low"}, "usage": {"include": True},
                    "messages": [{"role": "system", "content": "SYSTEM" + base.JSON_INSTRUCTION},
                                 {"role": "user", "content": "USER"}]}


def test_the_servers_answer_limit_applies_only_without_one_of_its_own(openrouter, monkeypatch):
    monkeypatch.setattr(get_settings(), "openrouter_max_tokens", 4000)
    provider().chat(REQUEST)
    provider().chat(replace(REQUEST, params={"max_tokens": 200}))
    assert [b["max_tokens"] for b in openrouter.chat_bodies] == [4000, 200]


# ───────────── what comes back ─────────────

def test_an_answer_carries_its_facts(openrouter):
    openrouter.cost = 0.5
    answer = provider().chat(REQUEST)
    assert json.loads(answer.text)["ok"] is True and answer.model == "tier-1-fast" and answer.problem is None
    usage = answer.usage
    assert (usage.input_tokens, usage.output_tokens, usage.reasoning_tokens, usage.reported_cost) == (40, 12, 5, 0.5)
    assert answer.request_id and answer.generation_id.startswith("gen-")


def test_what_is_not_reported_stays_unknown(openrouter):
    answering(200, {"choices": [{"message": {"content": "{}"}}]})
    answer = provider().chat(REQUEST)
    assert (answer.model, answer.usage, answer.generation_id) == (None, None, None)
    openrouter.cost = None
    use_transport(httpx.MockTransport(openrouter))
    assert provider().chat(REQUEST).usage.reported_cost is None  # unknown, never zero


def test_an_answer_without_a_message_keeps_what_was_reported(openrouter):
    answering(200, {"choices": [], "data": None, "usage": {"prompt_tokens": 100, "completion_tokens": 0}})
    answer = provider().chat(REQUEST)
    assert answer.problem is not None and answer.usage.input_tokens == 100


# ───────────── failures ─────────────

def test_failures_have_a_kind(openrouter):
    assert failure(key="wrong-key").kind == base.AUTH
    assert failure("no-such-model").kind == base.MODEL_MISSING
    openrouter.unavailable = {"tier-1-fast"}
    assert failure().kind == base.FAILED
    openrouter.rate_limited = {"cloud-mini"}
    assert failure("cloud-mini").kind == base.RATE_LIMIT
    openrouter.down = True
    assert failure().kind == base.UNREACHABLE


@pytest.mark.parametrize("status,message,kind", [
    (400, "This endpoint's maximum context length is 8192 tokens", base.TOO_LARGE), (413, "too big", base.TOO_LARGE),
    (408, "slow", base.TIMEOUT), (404, "No endpoints found for v/m", base.MODEL_MISSING), (500, "oops", base.FAILED)])
def test_a_refusal_is_read_from_its_status_and_words(openrouter, status, message, kind):
    answering(status, {"error": {"code": status, "message": message}})
    assert failure().kind == kind


def test_an_upstream_failure_inside_a_200_is_a_failure_and_says_who_said_what(openrouter):
    answering(200, {"error": {"code": 502, "message": "Provider returned error", "metadata": {"raw": "GPU fell over"}}})
    failed = failure()
    assert failed.kind == base.FAILED and "GPU fell over" in str(failed) and failed.request_id


def test_a_timeout_is_a_timeout(openrouter):
    def slow(request):
        raise httpx.ReadTimeout("slow", request=request)
    use_transport(httpx.MockTransport(slow))
    assert failure().kind == base.TIMEOUT


@pytest.mark.parametrize("call", ["check", "embed"])
def test_a_missing_key_is_refused_before_anything_is_sent(openrouter, call):
    request = REQUEST if call == "check" else EmbedRequest(model="e", texts=["x"], dimensions=8, timeout=5)
    with pytest.raises(ProviderError, match="OPENROUTER_API_KEY is missing") as refused:
        getattr(provider(None), call)(request)
    assert refused.value.kind == base.NOT_CONFIGURED and openrouter.calls == []


def test_the_free_only_guard_refuses_a_paid_model(openrouter):
    provider().check(replace(REQUEST, model="openrouter/free", require_free=True))
    with pytest.raises(ProviderError, match="vendor/paid is not free"):
        provider().check(replace(REQUEST, model="vendor/paid", require_free=True))
    with pytest.raises(ProviderError, match="vendor/paid is not free"):
        provider().embed(EmbedRequest(model="vendor/paid", texts=["x"], dimensions=8, timeout=5, require_free=True))


def test_a_running_cooldown_passes_through_because_nothing_was_sent(openrouter, monkeypatch):
    class Held:
        last_request_id = None

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def request(self, *_args, **_kwargs):
            raise RateLimitedCooldown("MODEL:some-model", 30)
    monkeypatch.setattr(OpenRouter, "_client", lambda *_args: Held())
    with pytest.raises(RateLimitedCooldown):
        provider().chat(REQUEST)


@pytest.mark.parametrize("kind,error", [
    (base.NOT_CONFIGURED, LLMConfigError), (base.AUTH, LLMConfigError), (base.MODEL_MISSING, LLMConfigError),
    (base.TIMEOUT, LLMTimeoutError), (base.RATE_LIMIT, LLMRateLimitError), (base.TOO_LARGE, LLMContextOverflowError),
    (base.REJECTED, LLMError), (base.UNREACHABLE, LLMError), (base.FAILED, LLMError)])
def test_each_kind_is_the_error_workers_know(kind, error):
    typed = from_provider(ProviderError(kind, "why"))
    assert type(typed) is error and str(typed) == "why"


# ───────────── embeddings ─────────────

def test_embeddings_come_back_in_order(openrouter):
    openrouter.embedders["embedder"] = 16
    request = EmbedRequest(model="embedder", texts=["python backend", "gardening"], dimensions=16, timeout=5)
    ours, theirs = Mock().embed(request), provider().embed(request)
    assert theirs.vectors == ours.vectors and len(ours.vectors) == 2  # the fake hashes words the same way
    assert (theirs.model, theirs.input_tokens) == ("embedder", 14)


# ───────────── the boundary ─────────────

def test_no_provider_sdk_is_imported_anywhere():
    """OpenRouter is reached over the instrumented HTTP client: no SDK can send a request monitoring does not see."""
    root, sdks = Path(providers.__file__).resolve().parents[3], {"openai", "anthropic", "litellm", "ollama", "groq"}
    offenders = []
    for path in root.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            names = ([a.name for a in node.names] if isinstance(node, ast.Import)
                     else [f"{node.module}.{a.name}" for a in node.names]
                     if isinstance(node, ast.ImportFrom) and node.module and not node.level else [])
            offenders += [f"{path.name}: {n}" for n in names if n.split(".")[0] in sdks or n.startswith("google.genai")]
    assert offenders == []
