"""EmbeddingService: configured (never hard-coded), asked of OpenRouter over the instrumented client, size-checked, and
recorded with the cost OpenRouter reported (NULL when it reported none) and never the text."""
from __future__ import annotations

import json

import pytest
from sqlalchemy import select

from app.db import SessionLocal
from app.models import ExternalAPIRequestLog
from app.services import model_resolution
from app.services.embeddings import EmbeddingError, EmbeddingService, EmbeddingUnavailable
from app.settings import get_settings
from tests.conftest import make_user

SECRET_TEXT = "Reduced incidents by 45% at Acme — confidential phrasing 7f3a"


def service(user_id: int) -> EmbeddingService:
    with SessionLocal() as db:
        db.info["user_id"] = user_id
        return EmbeddingService.for_user(db, user_id)


def embedder(acct, openrouter, name, size=16):
    """An embedding model in the catalog; `size` is what the catalog knows, and OpenRouter's vectors have 8 without it."""
    openrouter.embedders[name] = size or 8
    acct.add_model(name, model_type="EMBEDDING", embedding_dimensions=size)


def configure(acct, openrouter, name="embed-small", size=16, *, apply=True):
    embedder(acct, openrouter, name, size)
    acct.worker("EMBEDDER", model_mode="FIXED", primary_model=name, enabled=True)
    if apply:
        acct.apply()
    model_resolution.invalidate()


def rows(user_id: int) -> list[ExternalAPIRequestLog]:
    with SessionLocal() as db:
        return list(db.scalars(select(ExternalAPIRequestLog).where(ExternalAPIRequestLog.user_id == user_id,
                                                                   ExternalAPIRequestLog.service == "embedding")))


def test_mock_provider_embeds_locally_with_the_configured_test_size():
    user_id = make_user(SessionLocal)
    svc = service(user_id)
    assert (svc.identity.provider, svc.identity.dimensions) == ("mock", get_settings().rag_mock_dimensions)
    vectors = svc.embed_documents(["Kafka pipelines", "Go services"]).vectors
    assert len(vectors) == 2 and all(len(v) == svc.identity.dimensions for v in vectors)
    assert svc.embed_query("Kafka pipelines") == vectors[0]


def test_the_embedder_is_seeded_off_and_never_borrows_a_chat_tier(account):
    worker = next(w for w in account.get("")["workers"] if w["worker_type"] == "EMBEDDER")
    assert worker["capability"] == "EMBEDDING" and worker["config"]["enabled"] is False
    assert worker["resolved"]["model"] is None
    model_resolution.invalidate()
    with pytest.raises(EmbeddingUnavailable) as caught:
        service(account.user_id)
    assert caught.value.code == "NOT_CONFIGURED"
    assert account.call("POST", "/preview")["can_apply"] is True  # an unconfigured embedder blocks nothing


def test_validation_keeps_embedding_and_chat_models_apart(account, openrouter):
    configure(account, openrouter, apply=False)
    account.worker("RANKER", model_mode="FIXED", primary_model="embed-small")
    errors = account.call("POST", "/preview")["validation"]["errors"]
    assert any(e["path"].startswith("workers.RANKER") and "embedding model" in e["message"] for e in errors)
    account.worker("RANKER", model_mode="TIER", tier_name="PRIMARY_REASONING")
    account.worker("EMBEDDER", model_mode="FIXED", primary_model="tier-1-fast", enabled=True)
    errors = account.call("POST", "/preview")["validation"]["errors"]
    assert any(e["path"] == "workers.EMBEDDER.primary_model" and "not an embedding model" in e["message"]
               for e in errors)


def test_no_chat_failover_slot_may_hold_an_embedding_model(account, openrouter):
    embedder(account, openrouter, "embed-other")
    configure(account, openrouter, apply=False)
    # A chat primary with an embedding model as its fallback or a secondary: failover would send it a chat request.
    account.worker("RANKER", model_mode="FIXED", primary_model="tier-1-fast", fallback_model="embed-small",
                   secondary_models=["embed-other"])
    errors = account.call("POST", "/preview")["validation"]["errors"]
    paths = {e["path"] for e in errors if "embedding model" in e["message"]}
    assert {"workers.RANKER.fallback_model", "workers.RANKER.secondary_models.0"} <= paths
    account.worker("RANKER", fallback_model=None, secondary_models=[])
    account.call("PUT", "/models/tier-1-fast", json={"revision": account.revision(), "fallback_models": ["embed-small"]})
    errors = account.call("POST", "/preview")["validation"]["errors"]
    assert any(e["path"] == "models.tier-1-fast.fallback_models.0" and "embedding model" in e["message"]
               for e in errors)


def test_an_embedding_model_of_unknown_size_cannot_be_applied_until_a_test_measures_it(account, openrouter):
    configure(account, openrouter, name="embed-nosize", size=None, apply=False)
    errors = account.call("POST", "/preview")["validation"]["errors"]
    assert any("vector size" in e["message"] for e in errors)
    tested = account.call("POST", "/models/embed-nosize/test")
    assert tested["success"] and tested["embedding_dimensions"] == 8  # the fake's default size
    assert account.call("POST", "/preview")["can_apply"] is True


def test_an_embedder_has_no_fallbacks(account, openrouter):
    embedder(account, openrouter, "embed-other")
    configure(account, openrouter, apply=False)
    account.worker("EMBEDDER", fallback_model="embed-other")
    errors = account.call("POST", "/preview")["validation"]["errors"]
    assert any(e["path"] == "workers.EMBEDDER.fallback_model" for e in errors)


def test_embeddings_go_through_openrouter_with_reported_cost_and_no_text_in_telemetry(account, openrouter):
    configure(account, openrouter)
    svc = service(account.user_id)
    assert (svc.identity.provider, svc.identity.model, svc.identity.dimensions) == ("openrouter", "embed-small", 16)
    result = svc.embed_documents([SECRET_TEXT, "Go services"])
    assert len(result.vectors) == 2 and all(len(v) == 16 for v in result.vectors)
    assert result.answered_model == "embed-small" and result.input_tokens == 14
    assert openrouter.embed_bodies[-1]["model"] == "embed-small"
    [row] = rows(account.user_id)
    assert (row.provider, row.operation, row.status) == ("OPENROUTER", "embed_documents", "SUCCEEDED")
    assert float(row.estimated_cost) == pytest.approx(0.00002) and row.cost_source == "provider_reported"
    meta = row.request_metadata or {}
    assert meta["model"] == "embed-small" and meta["answered_model"] == "embed-small"
    stored = json.dumps({"meta": row.request_metadata, "payload": row.payload, "error": row.error_message})
    assert "confidential phrasing" not in stored


@pytest.mark.parametrize("switch", ["account", "server"])
def test_payload_capture_never_keeps_embedding_text_or_vectors(account, openrouter, monkeypatch, switch):
    from app.services import llm_telemetry

    if switch == "account":  # the account's own capture switch (Monitoring → Logs)
        monkeypatch.setattr(llm_telemetry, "account_captures", lambda user_id: True)
    else:  # EXTERNAL_API_DEBUG_PAYLOADS, for every account
        monkeypatch.setattr(get_settings(), "external_api_debug_payloads", True)
    configure(account, openrouter)
    service(account.user_id).embed_documents([SECRET_TEXT])
    [row] = rows(account.user_id)
    assert row.status == "SUCCEEDED" and row.payload is None and (row.request_size_bytes or 0) > 0
    meta = row.request_metadata or {}
    assert "request_payload" not in meta and "response_payload" not in meta
    assert "confidential phrasing" not in json.dumps({"meta": meta, "payload": row.payload}, default=str)


def test_unreported_cost_stays_unknown(account, openrouter):
    configure(account, openrouter)
    openrouter.embed_cost = None
    service(account.user_id).embed_query("Kafka")
    [row] = rows(account.user_id)
    assert row.estimated_cost is None and row.cost_source == "unknown"


def test_a_vector_of_the_wrong_size_is_refused(account, openrouter):
    configure(account, openrouter)
    openrouter.embed_size_override = 8
    with pytest.raises(EmbeddingError) as caught:
        service(account.user_id).embed_documents(["Kafka"])
    assert caught.value.code == "DIMENSION_MISMATCH"


def test_a_rate_limit_rests_only_the_embedding_model(account, openrouter):
    configure(account, openrouter)
    openrouter.rate_limited.add("embed-small")
    svc = service(account.user_id)
    with pytest.raises(EmbeddingError) as caught:
        svc.embed_documents(["Kafka"])
    assert caught.value.code == "RATE_LIMITED"
    with pytest.raises(EmbeddingError) as again:  # cooling down: not even sent
        svc.embed_documents(["Kafka"])
    assert again.value.code == "RATE_LIMITED"
    assert len(openrouter.embed_bodies) == 1
    assert account.call("POST", "/models/tier-1-fast/test")["success"]  # a chat model is not blocked


def test_an_index_built_through_another_provider_is_rebuilt_never_queried(account, openrouter):
    from types import SimpleNamespace

    configure(account, openrouter)
    old = SimpleNamespace(provider="litellm", model="embed-small", underlying_model=None, dimensions=16,
                          doc_format_version=1)
    with SessionLocal() as db, pytest.raises(EmbeddingUnavailable) as caught:
        EmbeddingService.for_version(db, account.user_id, old)
    assert caught.value.code == "UNSUPPORTED_PROVIDER" and openrouter.embed_bodies == []


def test_the_embedder_worker_test_checks_the_size_against_the_configuration(account, openrouter):
    configure(account, openrouter)
    out = account.call("POST", "/workers/EMBEDDER/test", json={"configuration": "draft"})
    assert out["success"] and out["embedding_dimensions"] == 16
    openrouter.embed_size_override = 8
    out = account.call("POST", "/workers/EMBEDDER/test", json={"configuration": "draft"})
    assert not out["success"] and "8-dimension" in out["error"]
