"""Choosing models from OpenRouter: the top ones by a ranking and must-haves, only the chosen ones added to the catalog,
and workers, tests and the free-only guard using them by their OpenRouter id."""
import httpx
import pytest
from sqlalchemy import select

from app.db import SessionLocal
from app.models import AIModel
from app.services import model_market as mm
from app.services import model_resolution
from app.services.llm import LLMConfigError
from app.settings import get_settings
from tests.test_llm_pipeline import ranking_prompt, run

MILLION = 1_000_000


def _model(model_id, *, prompt=None, completion=None, context=None, created=None, params=()):
    item = {"id": model_id, "name": model_id.split("/")[-1].title(), "created": created, "context_length": context,
            "supported_parameters": list(params)}
    if prompt is not None:
        item["pricing"] = {"prompt": str(prompt / MILLION), "completion": str(completion / MILLION)}
    return item


LISTED = [
    _model("vendor/cheap:free", prompt=0, completion=0, context=32000, created=100, params=("response_format", "tools")),
    _model("vendor/mid", prompt=1, completion=2, context=128000, created=300, params=("structured_outputs", "reasoning")),
    _model("vendor/big", prompt=5, completion=15, context=1_000_000, created=200),
    _model("vendor/noprice", context=8000, created=400, params=("tools",)),
]


class OpenRouterList:
    def __init__(self):
        self.models = [dict(m) for m in LISTED]
        self.calls = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.url.host == "openrouter.ai"
        self.calls += 1
        return httpx.Response(200, json={"data": self.models})


@pytest.fixture
def web(monkeypatch):
    mm.reset_cache()
    settings = get_settings()
    monkeypatch.setattr(settings, "model_market_enabled", True)
    monkeypatch.setattr(settings, "artificial_analysis_api_key", None)
    fake = OpenRouterList()
    monkeypatch.setattr(mm, "_transport", httpx.MockTransport(fake))
    yield fake
    mm.reset_cache()


def ids(result):
    return [m["id"] for m in result["models"]]


# ───────────── choosing the top models ─────────────

def test_each_ranking_orders_best_first_and_unknown_figures_last(account, web):
    assert ids(account.get("/openrouter/models?rank=cheapest")) == [
        "vendor/cheap:free", "vendor/mid", "vendor/big", "vendor/noprice"]
    assert ids(account.get("/openrouter/models?rank=context")) == [
        "vendor/big", "vendor/mid", "vendor/cheap:free", "vendor/noprice"]
    assert ids(account.get("/openrouter/models?rank=newest")) == [
        "vendor/noprice", "vendor/mid", "vendor/big", "vendor/cheap:free"]
    top = account.get("/openrouter/models?rank=cheapest")
    assert top["matching"] == 4 and top["listed"] == 4
    mid = top["models"][1]
    assert (mid["input_per_million"], mid["output_per_million"], mid["average_per_million"]) == (1.0, 2.0, 1.5)


def test_must_haves_count_only_what_openrouter_states(account, web):
    def pick(query):
        return ids(account.get(f"/openrouter/models?rank=cheapest&{query}"))

    assert pick("free=true") == ["vendor/cheap:free"]
    assert pick("structured=true") == ["vendor/cheap:free", "vendor/mid"]
    assert pick("free=true&structured=true") == ["vendor/cheap:free"]


def test_quality_ranking_needs_benchmarks_and_is_never_guessed(account, web):
    assert "quality" not in account.get("/openrouter/models")["ranks"]
    refused = account.call("GET", "/openrouter/models?rank=quality", expect=422)
    assert "ARTIFICIAL_ANALYSIS_API_KEY" in refused["detail"]["message"]
    account.call("GET", "/openrouter/models?rank=popular", expect=422)


def test_the_list_is_cached_and_switched_off_says_so(account, web, monkeypatch):
    account.get("/openrouter/models")
    account.get("/openrouter/models?rank=context")
    assert web.calls == 1
    monkeypatch.setattr(get_settings(), "model_market_enabled", False)
    refused = account.call("GET", "/openrouter/models", expect=422)
    assert "MODEL_MARKET_ENABLED" in refused["detail"]["message"]


# ───────────── adding the chosen ones ─────────────

def catalog(user_id):
    with SessionLocal() as db:
        return {m.model_name: m for m in db.scalars(select(AIModel).where(
            AIModel.user_id == user_id)).all() if "/" in m.model_name}


def drop_seeded(user_id):
    """Forget the models the account fixture starts with, which OpenRouter's list does not name."""
    with SessionLocal() as db:
        for m in db.scalars(select(AIModel).where(AIModel.user_id == user_id)):
            db.delete(m)
        db.commit()


def test_only_the_chosen_models_are_added_with_what_openrouter_states(account, web):
    before = account.revision()
    out = account.call("POST", "/models/sync-openrouter", json={"ids": ["vendor/mid", "vendor/cheap:free"]})
    assert sorted(out["added"]) == ["vendor/cheap:free", "vendor/mid"]
    assert out["draft_revision"] == before + 1
    rows = catalog(account.user_id)
    assert set(rows) == {"vendor/mid", "vendor/cheap:free"}
    mid = rows["vendor/mid"]
    assert (mid.source, mid.context_window) == ("OPENROUTER", 128000)
    assert (mid.supports_structured_output, mid.supports_reasoning, mid.supports_tools) == (True, True, False)
    assert mid.supports_vision is None
    assert ids(account.get("/openrouter/models")) == ["vendor/big", "vendor/noprice"]  # only ones not added yet
    refused = account.call("POST", "/models/sync-openrouter", expect=422, json={"ids": ["vendor/made-up"]})
    assert "does not list vendor/made-up" in refused["detail"]["message"]


def test_a_resync_refreshes_facts_keeps_removals_and_never_deletes_a_delisted_model(account, web):
    drop_seeded(account.user_id)
    account.call("POST", "/models/sync-openrouter", json={"ids": ["vendor/mid", "vendor/big"]})
    web.models = [m for m in web.models if m["id"] != "vendor/big"]
    web.models[1]["context_length"] = 200000  # vendor/mid grew
    account.call("POST", "/models/vendor/mid/remove", json={"revision": account.revision()})
    out = account.call("POST", "/models/sync-openrouter", json={"ids": []})
    assert out["missing"] == ["vendor/big"] and out["added"] == []
    rows = catalog(account.user_id)
    assert rows["vendor/big"].removed_at is None, "a delisted model may be in use: it stays"
    assert rows["vendor/mid"].removed_at is not None, "a person's removal survives a refresh"
    assert rows["vendor/mid"].context_window == 128000
    account.call("POST", "/models/sync-openrouter", json={"ids": ["vendor/mid"]})
    mid = catalog(account.user_id)["vendor/mid"]
    assert mid.removed_at is None and mid.context_window == 200000, "choosing it again brings it back, refreshed"
    assert mid.enabled is True, "and usable: removing it had disabled it"


def test_an_accounts_openrouter_models_are_its_own(account, web):
    account.call("POST", "/models/sync-openrouter", json={"ids": ["vendor/mid"]})
    with SessionLocal() as db:
        others = db.scalars(select(AIModel.user_id).where(
            AIModel.model_name == "vendor/mid", AIModel.user_id != account.user_id)).all()
    assert account.user_id not in others
    assert catalog(account.user_id)["vendor/mid"].user_id == account.user_id


# ───────────── using the chosen ones ─────────────

@pytest.fixture
def chosen(account, web, openrouter):
    """An account with two more models in its catalog."""
    openrouter.models |= {"vendor/cheap:free", "vendor/mid", "default/model:free"}
    account.add_model("openrouter/free")
    account.call("POST", "/models/sync-openrouter", json={"ids": ["vendor/cheap:free", "vendor/mid"]})
    return account


def asked(openrouter):
    return [body["model"] for body in openrouter.chat_bodies]


def test_a_worker_asks_its_chosen_model_then_its_backup(chosen, openrouter):
    chosen.worker("RANKER", model_mode="FIXED", primary_model="vendor/mid", fallback_model="vendor/cheap:free",
                  retry_count=0)
    chosen.apply()
    openrouter.unavailable.add("vendor/mid")
    assert run(chosen, ranking_prompt()).model == "vendor/cheap:free"
    assert asked(openrouter) == ["vendor/mid", "vendor/cheap:free"]


def test_a_worker_with_no_model_follows_the_default_model_and_its_backups(chosen, openrouter, monkeypatch):
    chosen.worker("RANKER", model_mode="FIXED", primary_model=None, tier_name=None)
    chosen.apply()
    worker = model_resolution.get(chosen.user_id, "RANKER", ("default/model:free",))
    assert worker.model == "default/model:free"
    run(chosen, ranking_prompt())
    monkeypatch.setattr(get_settings(), "openrouter_model_rank", "vendor/mid")
    monkeypatch.setattr(get_settings(), "openrouter_fallback_models", "vendor/cheap:free")
    openrouter.rate_limited.add("vendor/mid")
    run(chosen, ranking_prompt())
    assert asked(openrouter) == ["default/model:free", "vendor/mid", "vendor/cheap:free"]


@pytest.mark.parametrize("changes", [
    {"fallback_model": "vendor/mid"}, {"fallback_model": "openrouter/free", "secondary_models": ["vendor/mid"]},
    {"escalation": {"model": "vendor/mid", "conditions": ["SCHEMA_FAILURE"]}}])
def test_the_free_only_guard_covers_every_model_a_request_could_reach(chosen, openrouter, monkeypatch, changes):
    chosen.worker("RANKER", model_mode="FIXED", primary_model="vendor/cheap:free", **changes)
    chosen.apply()
    monkeypatch.setattr(get_settings(), "openrouter_require_free", True)
    with pytest.raises(LLMConfigError, match="vendor/mid"):
        run(chosen, ranking_prompt())
    assert openrouter.calls == []
    warnings = chosen.call("POST", "/preview")["validation"]["warnings"]
    assert any("vendor/mid" in w["message"] and "free" in w["message"] for w in warnings)


def test_a_chosen_model_is_tested_by_its_id(chosen, openrouter):
    out = chosen.call("POST", "/models/vendor/mid/test")
    assert out["success"] is True and out["error"] is None and asked(openrouter) == ["vendor/mid"]
    assert catalog(chosen.user_id)["vendor/mid"].health_status == "HEALTHY"


def test_a_configuration_problem_does_not_make_a_model_unhealthy(chosen, openrouter, monkeypatch):
    monkeypatch.setattr(get_settings(), "openrouter_require_free", True)
    out = chosen.call("POST", "/models/vendor/mid/test")
    assert out["success"] is False and "free" in out["error"] and openrouter.calls == []
    assert catalog(chosen.user_id)["vendor/mid"].health_status != "UNHEALTHY"


def test_a_worker_is_tested_on_its_draft_model(chosen, openrouter):
    chosen.worker("RANKER", model_mode="FIXED", primary_model="vendor/mid")
    chosen.call("POST", "/workers/RANKER/test", json={})
    assert asked(openrouter) == ["vendor/mid"]
