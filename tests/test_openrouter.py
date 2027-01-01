"""The account's AI settings over the server's: which models an unassigned worker asks, and the free-only guard."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.services.ai_config import default_chain, is_free_model
from app.services.ai_config import resolve as resolve_ai_config
from app.services.llm import LLMClient, LLMConfigError
from app.services.llm.client import _task_from_prompt
from tests.openrouter_fake import API_KEY


def env(**overrides):
    return SimpleNamespace(**{
        "llm_provider": "openrouter", "openrouter_model": "openrouter/free", "openrouter_model_rank": None,
        "openrouter_model_tailor": None, "openrouter_model_review": None, "openrouter_model_followup": None,
        "openrouter_fallback_models": "", "openrouter_require_free": True, **overrides})


def test_task_detection_and_free_model_detection():
    assert _task_from_prompt("FIT_ANALYSIS\n...") == "rank"
    assert _task_from_prompt("TAILOR_RESUME\n...") == "tailor"
    assert _task_from_prompt("REVIEW_RESUME\n...") == "review"
    assert _task_from_prompt("FOLLOW_UP\n...") == "followup"
    assert is_free_model("openrouter/free")
    assert is_free_model("vendor/model:free")
    assert is_free_model("vendor/model:free:online")
    assert not is_free_model("vendor/paid-model")


def test_saved_settings_win_and_blank_values_fall_back_to_the_servers():
    server = env(openrouter_model_rank="env/rank:free", openrouter_fallback_models="a/one:free, b/two:free")
    plain = resolve_ai_config(server, {})
    assert (plain["llm_provider"], plain["model"], plain["require_free"]) == ("openrouter", "openrouter/free", True)
    assert plain["sources"] == {"llm_provider": "env", "model": "env", "require_free": "env"}
    saved = resolve_ai_config(server, {"llm_provider": " ", "model": "vendor/own:free", "require_free": False})
    assert (saved["llm_provider"], saved["model"], saved["require_free"]) == ("openrouter", "vendor/own:free", False)
    assert saved["sources"] == {"llm_provider": "env", "model": "settings", "require_free": "settings"}
    # The server's model for a stage is that worker's default; every other worker gets the default model.
    assert default_chain(saved, "rank") == ("env/rank:free", "a/one:free", "b/two:free")
    assert default_chain(saved, "tailor") == default_chain(saved) == ("vendor/own:free", "a/one:free", "b/two:free")


@pytest.mark.parametrize("name", ["litellm", "ollama", "openai", "anthropic", "gemini", ""])
def test_a_removed_provider_left_in_env_means_openrouter(name):
    assert resolve_ai_config(env(llm_provider=name), {"llm_provider": name})["llm_provider"] == "openrouter"


def test_the_mock_asks_only_itself():
    config = resolve_ai_config(env(openrouter_model_rank="env/rank:free", openrouter_fallback_models="a/one:free"),
                               {"llm_provider": "mock"})
    assert default_chain(config, "rank") == ("mock",)


def test_a_missing_key_and_a_paid_model_are_refused_before_anything_is_sent(openrouter):
    with pytest.raises(LLMConfigError, match="OpenRouter API key"):
        LLMClient(overrides={"llm_provider": "openrouter"}).generate_json("system", "FIT_ANALYSIS\njob")
    paid = LLMClient(overrides={"llm_provider": "openrouter", "model": "vendor/paid", "require_free": True},
                     keys={"openrouter": API_KEY})
    with pytest.raises(LLMConfigError, match="free-only guard"):
        paid.generate_json("system", "REVIEW_RESUME\nresume")
    assert openrouter.calls == []
