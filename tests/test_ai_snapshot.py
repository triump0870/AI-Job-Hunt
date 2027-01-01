"""Snapshots written before schema 2 (with the LiteLLM auto router and managed deployments), read and migrated."""
import copy

import pytest

from app.db import SessionLocal
from app.models import AIConfigVersion
from app.services import ai_model_config as config
from app.services import ai_snapshot, model_resolution
from app.services.model_resolution import resolve_model


def worker(**fields):
    return {"mode": "TIER", "primary_model": None, "tier": "FAST", "fallback_model": None, "secondary_models": [],
            "escalation": None, "enabled": True, **fields}


def old(workers, *, on=True, fast="fast", **routing):
    """A schema 1 snapshot with the app's own auto router and a router somebody built in LiteLLM."""
    return {"schema": 1,
            "models": {"fast": {"enabled": True, "model_type": "CUSTOM", "fallback_models": ["auto", "mid"],
                                "managed": True, "deployment_params": {"model": "ollama_chat/x"}},
                       "mid": {"enabled": True, "model_type": "CUSTOM", "fallback_models": []},
                       "big": {"enabled": True, "model_type": "CUSTOM", "fallback_models": []},
                       "off": {"enabled": False, "model_type": "CUSTOM", "fallback_models": []},
                       "Mine": {"enabled": True, "model_type": "AUTO_ROUTER", "fallback_models": []}},
            "tiers": {"FAST": {"model": fast, "enabled": True}, "PRIMARY_REASONING": {"model": "mid", "enabled": True},
                      "AUTO": {"model": "auto" if on else None, "enabled": True}},
            "routing": {"auto_router_enabled": on, "auto_router_model_name": "auto", "classifier": "HEURISTIC",
                        "tier_models": {"MEDIUM": "mid"}, "default_model": None, "send_metadata": False, **routing},
            "workers": workers}


def model_of(snapshot, name="W"):
    return resolve_model(ai_snapshot.upgrade(snapshot), name)[0]


@pytest.mark.parametrize(("snapshot", "expected"), [
    (old({"W": worker(mode="AUTO_ROUTER")}), "fast"),  # its own tier, as configured
    (old({"W": worker(mode="AUTO_ROUTER")}, fast=None), "mid"),  # an empty tier: the router's MEDIUM model
    (old({"W": worker(mode="AUTO_ROUTER")}, fast=None, default_model="big"), "big"),  # its default comes first
    (old({"W": worker(mode="AUTO_ROUTER")}, fast=None, default_model="off"), "mid"),  # a disabled one is no stand-in
    (old({"W": worker(mode="AUTO_ROUTER")}, fast=None, tier_models={}), None),  # nothing configured: nothing guessed
    (old({"W": worker(mode="AUTO_ROUTER")}, on=False, fast=None), None),  # the router was off: never used, no stand-in
    (old({"W": worker(tier="AUTO")}), "mid"),  # a tier that named the router
    (old({"W": worker(mode="FIXED", primary_model="auto")}), "mid"),
    (old({"W": worker(mode="FIXED", primary_model="Mine")}), "Mine"),  # somebody's own router: just a model
    (old({"W": worker(mode="FIXED", primary_model="big")}), "big"),
])
def test_a_worker_leaves_the_auto_router_for_a_model_it_was_configured_with(snapshot, expected):
    assert model_of(snapshot) == expected


def test_the_upgrade_drops_the_router_everywhere_and_keeps_the_rest():
    before = old({"W": worker(mode="AUTO_ROUTER", fallback_model="fast", secondary_models=["auto", "big"],
                              escalation={"model": "auto", "conditions": ["SCHEMA_INVALID"]})})
    untouched = copy.deepcopy(before)
    after = ai_snapshot.upgrade(before)
    assert before == untouched  # versions are immutable
    w = after["workers"]["W"]
    assert (w["fallback_model"], w["secondary_models"]) == ("big", [])  # "fast" is its own model now, "auto" is gone
    assert w["escalation"] == {"model": "mid", "conditions": ["SCHEMA_INVALID"]}
    assert after["models"]["fast"] == {"enabled": True, "model_type": "CUSTOM", "fallback_models": ["mid"]}
    assert after["models"]["Mine"]["model_type"] == "CUSTOM"
    assert after["routing"] == {"send_metadata": False}  # a choice about what is sent is kept
    assert after["schema"] == 2 and ai_snapshot.upgrade(after) is after and ai_snapshot.upgrade(None) == {}


LOW = {"model": None, "tier": "AUTO", "conditions": ["SCHEMA_INVALID"]}


@pytest.mark.parametrize(("config", "routing", "expected"), [
    ({"mode": "FIXED", "primary_model": "mid"}, {}, None),  # AUTO is now its own model: no second opinion there
    ({"tier": "PRIMARY_REASONING"}, {}, None),  # the same through a tier
    ({"mode": "FIXED", "primary_model": "big"}, {}, LOW),  # AUTO names another model: still worth asking
    ({"mode": "FIXED", "primary_model": "big"}, {"tier_models": {}}, None),  # AUTO names nothing: nowhere to go
])
def test_an_escalation_through_a_tier_that_named_the_router(config, routing, expected):
    after = ai_snapshot.upgrade(old({"W": worker(**config, escalation=LOW)}, **routing))
    assert after["workers"]["W"]["escalation"] == expected


def test_a_worker_the_router_never_touched_is_left_exactly_as_it_was():
    # Its tier happens to name the router's stand-in, but not because of the router.
    config = worker(tier="PRIMARY_REASONING", fallback_model="big", escalation={"model": "big", "tier": None})
    assert ai_snapshot.upgrade(old({"W": config}))["workers"]["W"] == config


def test_an_empty_auto_tier_goes_and_one_in_use_stays():
    assert "AUTO" not in ai_snapshot.upgrade(old({"W": worker()}, on=False))["tiers"]
    assert "AUTO" in ai_snapshot.upgrade(old({"W": worker(tier="AUTO")}, on=False))["tiers"]


def test_rolling_back_to_a_version_that_used_the_auto_router(account):
    account.call("POST", "/models/sync")
    account.apply()
    with SessionLocal() as db:
        active = config.active_version(db, account.user_id)
        snapshot = copy.deepcopy(active.configuration_snapshot)
        snapshot["schema"] = 1
        snapshot["workers"]["INBOX_CLASSIFIER"]["mode"] = "AUTO_ROUTER"
        snapshot["routing"] = {"auto_router_enabled": True, "auto_router_model_name": "jobhunt-auto",
                               "classifier": "HEURISTIC", "tier_models": {"MEDIUM": "tier-2-reasoning"}}
        row = AIConfigVersion(user_id=account.user_id, version_number=active.version_number + 1, source="USER",
                              configuration_snapshot=snapshot, changed_by="me", change_summary="old", changes=[],
                              created_at=config.utcnow())
        db.add(row)
        db.commit()
        version_id, number = row.id, row.version_number
    model_resolution.invalidate()
    assert model_resolution.get(account.user_id, "INBOX_CLASSIFIER").model == "tier-1-fast"  # read in today's shape
    account.worker("RANKER", temperature=0.2)
    account.apply()
    out = account.call("POST", f"/versions/{version_id}/restore", json={"base_version": number + 1})
    assert out["status"] == "APPLIED" and out["version"] == number + 2
    assert account.get("")["draft"]["workers"]["INBOX_CLASSIFIER"]["mode"] == "TIER"
    assert account.get(f"/versions/{version_id}")["snapshot"]["workers"]["INBOX_CLASSIFIER"]["mode"] == "AUTO_ROUTER"


def test_retired_workers_and_conditions_are_dropped_from_any_snapshot():
    """Two workers never sent a request and three conditions never fired. Old versions still name them: reading one
    leaves them out, so a diff shows no change and a rollback cannot bring them back."""
    def policy(*conditions):
        return {"model": "big", "tier": None, "conditions": list(conditions), "confidence_threshold": 0.8}

    before = {"schema": 2, "models": {}, "tiers": {}, "routing": {}, "workers": {
        "RESUME_MATCHER": worker(), "JOB_NORMALIZATION": worker(), "PLAIN": worker(),
        "MIXED": worker(escalation=policy("LOW_CONFIDENCE", "AMBIGUOUS", "MANUAL")),
        "DEAD": worker(escalation=policy("FATAL_REQUIREMENT_UNCERTAIN"))}}
    saved = copy.deepcopy(before)
    after = ai_snapshot.upgrade(before)
    assert set(after["workers"]) == {"PLAIN", "MIXED", "DEAD"} and before == saved
    assert after["workers"]["MIXED"]["escalation"] == policy("LOW_CONFIDENCE")
    assert after["workers"]["DEAD"]["escalation"] is None and after["workers"]["PLAIN"] == worker()
    assert ai_snapshot.upgrade(after) is after
