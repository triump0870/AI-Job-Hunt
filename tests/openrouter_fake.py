"""An in-process OpenRouter for tests, served through httpx.MockTransport behind the app's instrumented client.

It answers the routes Job Hunt OS uses, with the shapes OpenRouter documents: /chat/completions (usage and cost in the
body, errors as {"error": {"code", "message", "metadata"}}) and /embeddings. Anything else is a 404."""
from __future__ import annotations

import json
import uuid
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from app.settings import get_settings

API_KEY = "sk-or-test-key-123456"
FAST, REASONING, REVIEW, CLOUD = "tier-1-fast", "tier-2-reasoning", "tier-3-review", "cloud-mini"
# The tier each worker of a configured account is put on; the rest are on PRIMARY_REASONING.
TIER_OF = {"JD_RECOVERY": "FAST", "DOMAIN_CLASSIFIER": "FAST", "INBOX_CLASSIFIER": "FAST", "FOLLOWUP": "FAST",
           "REVIEWER": "DEEP_REVIEW", "AI_OPTIMIZATION": "DEEP_REVIEW"}
# What each chat model in a test account's catalog is known to do.
CATALOG: dict[str, dict[str, Any]] = {
    FAST: {"context_window": 8192, "supports_structured_output": True, "supports_reasoning": False},
    REASONING: {"context_window": 24576, "supports_structured_output": True, "supports_reasoning": True},
    REVIEW: {"context_window": 24576, "supports_structured_output": True, "supports_reasoning": False},
    CLOUD: {"context_window": 128000, "supports_structured_output": True},
}


def groq_raw(tokens_remaining: int, *, tokens_limit: int = 8000, tokens_reset: str = "7.66s",
             requests_remaining: int = 999, retry_after: str | None = None) -> dict[str, str]:
    """Rate-limit headers as an upstream provider words them: requests per day, tokens per minute."""
    raw = {"x-ratelimit-limit-requests": "1000", "x-ratelimit-remaining-requests": str(requests_remaining),
           "x-ratelimit-reset-requests": "2m59.56s", "x-ratelimit-limit-tokens": str(tokens_limit),
           "x-ratelimit-remaining-tokens": str(tokens_remaining), "x-ratelimit-reset-tokens": tokens_reset}
    return {**raw, **({"retry-after": retry_after} if retry_after else {})}


class FakeOpenRouter:
    def __init__(self):
        self.models: set[str] = set(CATALOG)
        self.embedders: dict[str, int] = {}  # model → the size of its vectors
        self.down = False
        self.unavailable: set[str] = set()  # models that fail (503)
        self.rate_limited: set[str] = set()
        self.rate_limit_messages: dict[str, str] = {}  # model → the 429's text (default: a plain one)
        self.provider_headers: dict[str, list[dict[str, str]]] = {}  # model → headers, one set per answer
        self.too_large: set[str] = set()  # models whose provider refuses any request over its per-minute limit
        self.answers: dict[str, list[Any]] = {}  # model → queued answers (dict → JSON content, str → raw content)
        self.calls: list[tuple[str, str, Any]] = []
        self.chat_bodies: list[dict[str, Any]] = []
        self.embed_bodies: list[dict[str, Any]] = []
        self.cost: float | None = 0.0
        self.embed_cost: float | None = 0.00002
        self.embed_size_override: int | None = None  # answer with vectors of this size (a misconfigured model)

    def answer(self, model: str, *values: Any) -> None:
        self.answers.setdefault(model, []).extend(values)

    def _json(self, status: int, body: Any, headers: dict[str, str] | None = None) -> httpx.Response:
        return httpx.Response(status, content=json.dumps(body).encode(), headers={
            "content-type": "application/json", **(headers or {})})

    def _error(self, status: int, message: str, *, raw: str | None = None,
               headers: dict[str, str] | None = None) -> httpx.Response:
        detail: dict[str, Any] = {"code": status, "message": message}
        if raw:
            detail["metadata"] = {"raw": raw, "provider_name": "Groq"}
        return self._json(status, {"error": detail}, headers)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        path = request.url.path.removeprefix("/api/v1")
        self.calls.append((request.method, path, body))
        if self.down:
            raise httpx.ConnectError("connection refused", request=request)
        if request.headers.get("authorization") != f"Bearer {API_KEY}":
            return self._error(401, "No auth credentials found")
        if request.method == "POST" and path == "/chat/completions":
            return self._chat(body)
        if request.method == "POST" and path == "/embeddings":
            return self._embed(body)
        return self._error(404, f"{request.method} {path} not found")

    def _embed(self, body: dict[str, Any]) -> httpx.Response:
        from app.services.llm.providers.mock import hashed_vector

        self.embed_bodies.append(body)
        name = body["model"]
        if name in self.rate_limited:
            return self._error(429, "Rate limit reached")
        if name not in self.embedders:
            return self._error(400, f"{name} is not a valid model ID")
        size = self.embed_size_override or self.embedders[name]
        inputs = body["input"] if isinstance(body["input"], list) else [body["input"]]
        usage = {"prompt_tokens": 7 * len(inputs), "total_tokens": 7 * len(inputs)}
        if self.embed_cost is not None:
            usage["cost"] = self.embed_cost
        return self._json(200, {"object": "list", "model": name, "usage": usage,
                                "data": [{"object": "embedding", "index": i, "embedding": hashed_vector(t, size)}
                                         for i, t in enumerate(inputs)]})

    def _chat(self, body: dict[str, Any]) -> httpx.Response:
        self.chat_bodies.append(body)
        model = body["model"]
        queued_headers = self.provider_headers.get(model) or []
        headers = queued_headers.pop(0) if queued_headers else None
        if model in self.too_large:
            return self._error(429, "Provider returned error", headers=headers, raw=(
                f"Request too large for model `{model}` in organization `org_x` service tier `on_demand` on tokens "
                "per minute (TPM): Limit 8000, Requested 9500, please reduce your message size and try again."))
        if model in self.rate_limited:
            return self._error(429, self.rate_limit_messages.get(model, "Rate limit reached"), headers=headers)
        if model in self.unavailable:
            return self._error(503, f"{model} is unavailable")
        if model not in self.models:
            return self._error(400, f"{model} is not a valid model ID")
        queued = self.answers.get(model) or []
        value = queued.pop(0) if queued else {"ok": True, "confidence": 0.9}
        usage = {"prompt_tokens": 40, "completion_tokens": 12, "total_tokens": 52,
                 "completion_tokens_details": {"reasoning_tokens": 5}}
        if self.cost is not None:
            usage["cost"] = self.cost
        return self._json(200, {"id": f"gen-{uuid.uuid4().hex}", "model": model, "object": "chat.completion",
                                "choices": [{"index": 0, "finish_reason": "stop", "message": {
                                    "role": "assistant",
                                    "content": value if isinstance(value, str) else json.dumps(value)}}],
                                "service_tier": "default", "usage": usage}, headers)


# ───────────── fixtures (tests/conftest.py imports them) ─────────────

@pytest.fixture
def openrouter(monkeypatch):
    from app.services import model_resolution
    from app.services.llm.providers import openrouter as provider

    fake = FakeOpenRouter()
    provider.use_transport(httpx.MockTransport(fake))
    settings = get_settings()
    for name, value in {"openrouter_base_url": "https://openrouter.test/api/v1", "openrouter_require_free": False,
                        "openrouter_fallback_models": "", "openrouter_model": "default/model:free",
                        "ai_config_cache_seconds": 30, **{f"openrouter_model_{s}": None for s in (
                            "rank", "tailor", "review", "followup")}}.items():
        monkeypatch.setattr(settings, name, value)
    model_resolution.invalidate()
    yield fake
    provider.use_transport(None)
    model_resolution.invalidate()


class Account:
    """A freshly signed-up account with its OpenRouter key saved, driving the real API."""

    def __init__(self, client: Any, user_id: int, email: str):
        self.client, self.user_id, self.email = client, user_id, email

    def get(self, path: str, **kw: Any) -> Any:
        response = self.client.get(f"/api/settings/ai{path}", **kw)
        assert response.status_code == 200, response.text
        return response.json()

    def call(self, method: str, path: str, expect: int = 200, **kw: Any) -> Any:
        response = self.client.request(method, f"/api/settings/ai{path}", **kw)
        assert response.status_code == expect, response.text
        return response.json()

    def revision(self) -> int:
        return self.get("")["draft_revision"]

    def worker(self, worker_type: str, **changes: Any) -> Any:
        return self.call("PUT", f"/workers/{worker_type}", json={"revision": self.revision(), **changes})

    def apply(self, expect: int = 200) -> Any:
        preview = self.call("POST", "/preview")
        return self.call("POST", "/apply", expect=expect,
                         json={"revision": preview["draft_revision"], "base_version": preview["base_version"]})

    def provider(self, name: str) -> Any:
        response = self.client.patch("/api/settings", json={"llm_provider": name})
        assert response.status_code == 200, response.text
        return response.json()

    def add_model(self, name: str, **facts: Any) -> None:
        """A model in the catalog, as choosing it from OpenRouter's list would leave it."""
        add_model(self.user_id, name, **facts)


def add_model(user_id: int, name: str, **facts: Any) -> None:
    from app.db import SessionLocal
    from app.models import AIModel

    with SessionLocal() as db:
        db.add(AIModel(user_id=user_id, model_name=name, display_name=name, source="OPENROUTER",
                       **{"model_type": "CUSTOM", **facts}))
        db.commit()


@pytest.fixture
def account(anonymous, openrouter):
    """Its catalog holds CATALOG, its tiers name those models, and every chat worker starts on its default tier: a draft
    over the empty version 1, until a test applies it."""
    from fastapi.testclient import TestClient

    from app.db import SessionLocal
    from app.main import app
    from app.models import ModelTier, WorkerModelConfig
    from app.services import ai_model_config
    from app.services.ai_workers import DEFAULT_TIERS, WORKERS

    client = TestClient(app)
    email = f"ai-{uuid.uuid4().hex}@example.com"
    result = client.post("/api/auth/signup", json={"email": email, "password": "a password for tests",
                                                   "confirm_password": "a password for tests"})
    assert result.status_code == 201, result.text
    acct = Account(client, result.json()["user"]["id"], email)
    with SessionLocal() as db:
        ai_model_config.ensure_seeded(db, acct.user_id)
    for name, facts in CATALOG.items():
        acct.add_model(name, **facts)
    with SessionLocal() as db:
        for (name, _text), model in zip(DEFAULT_TIERS, (FAST, REASONING, REVIEW), strict=True):
            db.scalar(select(ModelTier).where(ModelTier.user_id == acct.user_id, ModelTier.name == name)).model_name = model
        for row in db.scalars(select(WorkerModelConfig).where(WorkerModelConfig.user_id == acct.user_id)):
            if not WORKERS[row.worker_type].optional:
                row.model_mode, row.tier_name = "TIER", TIER_OF.get(row.worker_type, "PRIMARY_REASONING")
        db.commit()
    assert client.put("/api/settings/keys", json={"openrouter": API_KEY}).status_code == 200
    acct.provider("openrouter")
    return acct
