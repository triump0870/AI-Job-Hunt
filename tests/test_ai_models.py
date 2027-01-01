"""AI Orchestration → Models & routing: seeding, draft edits, validation, preview/apply, versions, rollback."""
import json
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.db import SessionLocal
from app.main import app
from app.models import (
    AIConfigAuditEntry,
    AIConfigVersion,
    WorkerModelConfig,
)
from app.services import ai_model_config as config
from app.services import model_resolution
from app.services.ai_workers import WORKERS
from app.services.model_resolution import resolve, resolve_model
from app.settings import get_settings
from tests.openrouter_fake import API_KEY, Account


def audit_entries(account):
    with SessionLocal() as db:
        return [{"action": r.action, "result": r.result} for r in db.scalars(select(AIConfigAuditEntry).where(
            AIConfigAuditEntry.user_id == account.user_id)).all()]


def snapshot(**workers):
    return {"models": {"fast": {"enabled": True}, "mid": {"enabled": True}, "deep": {"enabled": True},
                       "off": {"enabled": False}},
            "tiers": {"FAST": {"model": "fast", "enabled": True}, "PRIMARY_REASONING": {"model": "mid", "enabled": True},
                      "DEEP_REVIEW": {"model": "deep", "enabled": True}, "EMPTY": {"model": None, "enabled": True}},
            "schema": 2, "workers": workers}


# ───────────── resolution: FIXED, TIER ─────────────

def test_fixed_and_tier_modes_resolve_to_model_names():
    snap = snapshot(RANKER={"mode": "FIXED", "primary_model": "deep"}, TAILOR={"mode": "TIER", "tier": "FAST"})
    assert resolve_model(snap, "RANKER") == ("deep", "deep", None)
    assert resolve_model(snap, "TAILOR") == ("fast", "FAST", None)


def test_the_auto_router_can_no_longer_be_chosen(account):
    account.call("PUT", "/workers/RANKER", expect=422, json={"model_mode": "AUTO_ROUTER"})
    account.call("PUT", "/routing", expect=404, json={"auto_router_enabled": True})


def test_unusable_assignments_resolve_to_nothing_with_a_reason():
    snap = snapshot(RANKER={"mode": "FIXED", "primary_model": "off"}, TAILOR={"mode": "TIER", "tier": "EMPTY"},
                    REVIEWER={"mode": "TIER", "tier": "MISSING"})
    assert resolve_model(snap, "RANKER")[0] is None and "disabled" in resolve_model(snap, "RANKER")[2]
    assert resolve_model(snap, "TAILOR")[2] == "tier EMPTY has no model"
    assert resolve_model(snap, "REVIEWER")[2] == "tier MISSING does not exist"
    worker = resolve(snap, "FOLLOWUP", default=("the/default", "its/backup"))  # nobody assigned it a model
    assert (worker.model, worker.chain()) == ("the/default", ["its/backup"])
    worker = resolve(snap, "TAILOR", default=("the/default",))  # assigned, but unusable: nothing takes its place
    assert worker.model is None and worker.note == "tier EMPTY has no model"


# ───────────── the first configuration ─────────────

def test_a_new_account_starts_with_workers_on_the_default_model(anonymous, openrouter, monkeypatch):
    monkeypatch.setattr(get_settings(), "llm_provider", "openrouter")
    client = TestClient(app)
    user = client.post("/api/auth/signup", json={"email": f"seed-{uuid.uuid4().hex}@example.com",
                                                 "password": "a password for tests",
                                                 "confirm_password": "a password for tests"}).json()["user"]
    data = client.get("/api/settings/ai").json()
    workers = {w["worker_type"]: w["config"] for w in data["workers"]}
    assert set(workers) == set(WORKERS)
    assert {(w["mode"], w["primary_model"], w["tier"]) for w in workers.values()} == {("FIXED", None, None)}
    assert data["models"] == [] and {t["model"] for t in data["tiers"].values()} == {None}
    assert data["default_model"] == "default/model:free" and data["key_configured"] is False
    with SessionLocal() as db:
        version = db.scalar(select(AIConfigVersion).where(AIConfigVersion.user_id == user["id"]))
        assert version.version_number == 1 and version.source == "MIGRATION"


def test_the_overview_never_returns_the_key(account):
    data = account.get("")
    assert data["key_configured"] is True and API_KEY not in json.dumps(data)


def test_seeding_twice_is_harmless(account):
    with SessionLocal() as db:
        assert config.ensure_seeded(db, account.user_id) is False
        count = len(db.scalars(select(WorkerModelConfig).where(WorkerModelConfig.user_id == account.user_id)).all())
        assert count == len(WORKERS)


# ───────────── drafts, validation, preview, apply ─────────────

def test_edits_change_the_draft_but_not_the_active_configuration(account):
    account.apply()
    before = account.get("")["active_version"]
    account.worker("REVIEWER", model_mode="FIXED", primary_model="tier-2-reasoning")
    data = account.get("")
    assert data["active_version"] == before
    assert data["draft"]["workers"]["REVIEWER"]["primary_model"] == "tier-2-reasoning"
    assert data["active"]["workers"]["REVIEWER"]["mode"] == "TIER"
    assert resolve_model(data["active"], "REVIEWER")[0] == "tier-3-review"  # workers still use the active one


def test_preview_lists_changes_and_validation(account):
    account.apply()
    account.worker("REVIEWER", model_mode="FIXED", primary_model="tier-2-reasoning")
    account.worker("RANKER", context_window=16384)
    preview = account.call("POST", "/preview")
    labels = {c["label"]: c for c in preview["changes"]}
    assert labels["Reviewer · effective model"]["before"] == "tier-3-review"
    assert labels["Reviewer · effective model"]["after"] == "tier-2-reasoning"
    assert labels["Ranker · context window"]["after"] == 16384
    assert preview["can_apply"]
    assert any("Reviewer and Tailor use the same model" in w["message"] for w in preview["validation"]["warnings"])


def test_apply_creates_a_version_audit_entry_and_takes_effect(account, openrouter):
    account.apply()
    account.worker("REVIEWER", model_mode="FIXED", primary_model="tier-2-reasoning")
    out = account.apply()
    assert openrouter.calls == []  # applying asks no model
    assert out["status"] == "APPLIED" and out["version"] == 3
    versions = account.get("/versions")["versions"]
    assert [v["version"] for v in versions][:2] == [3, 2]
    assert versions[0]["changed_by"] == account.email and versions[0]["source"] == "USER"
    assert "Reviewer · effective model: tier-3-review → tier-2-reasoning" in versions[0]["summary"]
    assert model_resolution.get(account.user_id, "REVIEWER").model == "tier-2-reasoning"
    actions = [(a["action"], a["result"]) for a in audit_entries(account)]
    assert ("APPLY", "SUCCEEDED") in actions
    assert account.apply()["status"] == "UNCHANGED"


@pytest.mark.parametrize("changes, message", [
    ({"model_mode": "FIXED", "primary_model": "no-such-model"}, "is not one of your OpenRouter models"),
    ({"fallback_model": "tier-2-reasoning"}, "cannot be the primary model"),
    ({"context_window": 30000}, "exceeds the 24576-token context"),
    ({"model_mode": "FIXED", "primary_model": "tier-3-review", "reasoning_effort": "high"},
     "does not support reasoning effort"),
    ({"escalation": {"tier": "PRIMARY_REASONING", "conditions": ["LOW_CONFIDENCE"], "confidence_threshold": 0.8}},
     "same model"),
    ({"escalation": {"tier": "DEEP_REVIEW", "conditions": ["LOW_CONFIDENCE"]}}, "needs a confidence threshold"),
])
def test_invalid_configurations_are_rejected_before_anything_changes(account, changes, message):
    account.apply()
    account.worker("RANKER", **changes)
    preview = account.call("POST", "/preview")
    assert not preview["can_apply"]
    assert any(message in e["message"] and e["subject"] == "Ranker" for e in preview["validation"]["errors"]), \
        preview["validation"]["errors"]
    rejected = account.apply(expect=422)
    assert rejected["detail"]["validation"]["errors"]
    assert account.get("")["active_version"] == 2
    assert ("APPLY", "REJECTED") in [(a["action"], a["result"]) for a in audit_entries(account)]


def test_a_prompt_token_budget_is_versioned_and_resolved(account):
    account.apply()
    account.worker("RANKER", prompt_token_budget=7000)
    account.worker("REVIEWER", prompt_token_budget=7000)
    preview = account.call("POST", "/preview")
    labels = {c["label"]: c for c in preview["changes"]}
    assert labels["Ranker · prompt token budget"]["before"] is None
    assert labels["Ranker · prompt token budget"]["after"] == 7000
    assert any("Reviewer does not trim its prompt" in w["message"] for w in preview["validation"]["warnings"])
    assert model_resolution.get(account.user_id, "RANKER").prompt_token_budget is None  # the draft is not live
    assert account.apply()["status"] == "APPLIED"
    assert model_resolution.get(account.user_id, "RANKER").prompt_token_budget == 7000
    workers = {w["worker_type"]: w for w in account.get("")["workers"]}
    assert workers["RANKER"]["trims_prompt"] and not workers["REVIEWER"]["trims_prompt"]
    assert workers["RANKER"]["config"]["prompt_token_budget"] == 7000


@pytest.mark.parametrize("changes", [{"temperature": 3}, {"max_output_tokens": 0}, {"retry_count": 50},
                                     {"prompt_token_budget": 100},
                                     {"model_mode": "SOMETIMES"}, {"reasoning_effort": "extreme"},
                                     {"escalation": {"conditions": ["WHENEVER"]}}])
def test_out_of_range_values_are_refused_at_edit_time(account, changes):
    response = account.client.put("/api/settings/ai/workers/RANKER", json=changes)
    assert response.status_code == 422, response.text


@pytest.mark.parametrize("worker_type", sorted(WORKERS))
def test_every_worker_can_be_given_a_model_and_backups(account, worker_type):
    if WORKERS[worker_type].capability == "EMBEDDING":
        account.add_model("vendor/embed-small", model_type="EMBEDDING", embedding_dimensions=16)
        changes = {"primary_model": "vendor/embed-small", "enabled": True}
    else:
        for name in ("vendor/main", "vendor/backup:free", "vendor/second"):
            account.add_model(name, context_window=128000, supports_structured_output=True)
        changes = {"primary_model": "vendor/main", "fallback_model": "vendor/backup:free",
                   "secondary_models": ["vendor/second"]}
    account.apply()
    account.worker(worker_type, model_mode="FIXED", **changes)
    preview = account.call("POST", "/preview")
    assert preview["can_apply"], preview["validation"]["errors"]
    account.apply()
    resolved = model_resolution.get(account.user_id, worker_type)
    assert resolved.model == changes["primary_model"]
    assert resolved.fallback_model == changes.get("fallback_model")


def test_a_name_that_cannot_be_a_model_id_is_refused(account):
    for bad in ("Groq B4", "x\nB4", "x;y", "-leading"):
        response = account.client.put("/api/settings/ai/workers/JD_PARSER",
                                      json={"model_mode": "FIXED", "primary_model": bad})
        assert response.status_code == 422, (bad, response.text)


def test_structured_output_requirements_warn_or_block(account, openrouter):
    account.add_model("no-json")
    account.worker("REVIEWER", model_mode="FIXED", primary_model="no-json")
    warnings = account.call("POST", "/preview")["validation"]["warnings"]
    assert any("Structured Output Required" in w["message"] and w["subject"] == "Reviewer"
               for w in warnings)  # unknown: warn, allow, and say which worker
    account.call("PUT", "/models/no-json", json={"overrides": {"supports_structured_output": False}})
    errors = account.call("POST", "/preview")["validation"]["errors"]
    assert any("cannot return structured output" in e["message"] for e in errors)  # known lack: block


def test_small_context_models_warn_for_demanding_workers(account, openrouter):
    account.add_model("tiny", context_window=4096, supports_structured_output=True)
    account.worker("REVIEWER", model_mode="FIXED", primary_model="tiny")
    warnings = account.call("POST", "/preview")["validation"]["warnings"]
    assert any("may not satisfy Reviewer requirements" in w["message"] for w in warnings)


# ───────────── concurrency ─────────────

def test_an_edit_based_on_a_stale_revision_is_refused(account):
    revision = account.revision()
    account.worker("RANKER", temperature=0.2)
    response = account.client.put("/api/settings/ai/workers/TAILOR", json={"revision": revision, "temperature": 0.5})
    assert response.status_code == 409 and "changed the AI configuration" in response.json()["detail"]["message"]


def test_apply_refuses_a_draft_edited_after_its_preview(account):
    preview = account.call("POST", "/preview")
    account.worker("RANKER", temperature=0.3)
    response = account.client.post("/api/settings/ai/apply", json={"revision": preview["draft_revision"],
                                                                   "base_version": preview["base_version"]})
    assert response.status_code == 409


# ───────────── versions and rollback ─────────────

def test_rollback_applies_an_old_snapshot_as_a_new_version(account):
    account.apply()  # v2
    account.worker("REVIEWER", model_mode="FIXED", primary_model="tier-2-reasoning")
    account.apply()  # v3
    account.worker("RANKER", temperature=0.1)
    account.apply()  # v4
    versions = {v["version"]: v for v in account.get("/versions")["versions"]}
    v2 = account.get(f"/versions/{versions[2]['id']}")
    out = account.call("POST", f"/versions/{versions[2]['id']}/restore", json={"base_version": 4})
    assert out["version"] == 5
    v5 = account.get(f"/versions/{account.get('/versions')['versions'][0]['id']}")
    assert v5["snapshot"]["workers"] == v2["snapshot"]["workers"] and v5["restored_from_version"] == 2
    assert account.get(f"/versions/{versions[3]['id']}")["snapshot"]["workers"]["REVIEWER"]["mode"] == "FIXED"
    assert model_resolution.get(account.user_id, "REVIEWER").model == "tier-3-review"
    assert ("ROLLBACK", "SUCCEEDED") in [(a["action"], a["result"]) for a in audit_entries(account)]


def test_a_rollback_that_cannot_apply_keeps_the_draft(account):
    account.apply()
    account.worker("RANKER", temperature=0.4)
    first = account.get("/versions")["versions"][-1]
    response = account.client.post(f"/api/settings/ai/versions/{first['id']}/restore", json={"base_version": 99})
    assert response.status_code == 409
    assert account.get("")["draft"]["workers"]["RANKER"]["temperature"] == 0.4


def test_one_account_cannot_read_or_restore_anothers_versions(account, openrouter):
    other = TestClient(app)
    other.post("/api/auth/signup", json={"email": f"other-{uuid.uuid4().hex}@example.com",
                                         "password": "a password for tests", "confirm_password": "a password for tests"})
    theirs = other.get("/api/settings/ai/versions").json()["versions"][0]["id"]
    assert account.client.get(f"/api/settings/ai/versions/{theirs}").status_code == 404
    assert account.client.post(f"/api/settings/ai/versions/{theirs}/restore", json={}).status_code == 404


def test_other_accounts_use_their_own_config_and_keys(account, openrouter, monkeypatch):
    monkeypatch.setattr(get_settings(), "llm_provider", "openrouter")
    other = TestClient(app)
    other.post("/api/auth/signup", json={"email": f"x-{uuid.uuid4().hex}@example.com",
                                         "password": "a password for tests", "confirm_password": "a password for tests"})
    assert other.get("/api/settings/ai").json()["key_configured"] is False
    account.worker("RANKER", temperature=0.9)
    assert other.get("/api/settings/ai").json()["draft"]["workers"]["RANKER"]["temperature"] is None


def test_prompts_stay_in_app_prompts():
    from pathlib import Path

    from app import prompts

    assert prompts.PROMPT_VERSIONS["model_health"] == prompts.PROMPT_VERSIONS["worker_test"] == "v1"
    root = Path(__file__).resolve().parents[1] / "app" / "services"
    for name in ("ai_model_config.py", "model_resolution.py", "ai_registry.py"):
        assert "You are" not in (root / name).read_text()
    assert Account  # the fixture helper is importable


def test_discard_puts_the_draft_back_to_the_active_version_and_creates_no_version(account, openrouter):
    account.apply()
    active = account.get("")["active_version"]
    account.worker("RANKER", temperature=0.3, secondary_models=["tier-1-fast"])
    assert account.get("")["pending_changes"]
    out = account.call("POST", "/discard")
    assert out["status"] == "DISCARDED" and out["active_version"] == active
    after = account.get("")
    assert after["pending_changes"] == [] and after["active_version"] == active
    ranker = next(w for w in after["workers"] if w["worker_type"] == "RANKER")
    assert ranker["config"]["temperature"] is None and ranker["config"]["secondary_models"] == []


def test_a_model_keeps_its_own_fallbacks_and_rest_time_and_they_are_validated(account, openrouter):
    names = [m["name"] for m in account.get("")["models"]]
    model, other = names[0], names[1]
    account.call("PUT", f"/models/{model}", json={"revision": account.revision(), "fallback_models": [other, other],
                                                   "rest_seconds": 900})
    saved = next(m for m in account.get("")["models"] if m["name"] == model)
    assert saved["fallback_models"] == [other] and saved["rest_seconds"] == 900
    account.apply()
    assert model_resolution.active_snapshot(account.user_id)[1]["models"][model]["fallback_models"] == [other]
    account.call("PUT", f"/models/{model}", expect=422, json={"revision": account.revision(), "fallback_models": [model]})
    account.call("PUT", f"/models/{model}", expect=422, json={"revision": account.revision(), "rest_seconds": 5})
    account.call("PUT", f"/models/{model}", json={"revision": account.revision(), "fallback_models": ["not-a-model"]})
    errors = account.call("POST", "/preview")["validation"]["errors"]
    assert any("not-a-model" in e["message"] for e in errors)


def test_a_model_test_leaves_room_for_reasoning_and_names_an_empty_answer(account, openrouter):
    account.call("PUT", "/models/tier-2-reasoning", json={"revision": account.revision(),
                                                          "overrides": {"supports_reasoning": True}})
    assert account.call("POST", "/models/tier-2-reasoning/test")["success"]
    sent = openrouter.chat_bodies[-1]
    assert sent["max_tokens"] >= 512 and sent["reasoning"] == {"effort": "low"}  # room to think before {"ok": true}
    account.call("POST", "/models/tier-1-fast/test")
    assert "reasoning" not in openrouter.chat_bodies[-1]  # not known to reason: not sent
    openrouter.answer("tier-2-reasoning", "")  # a reasoning model that spent everything thinking
    out = account.call("POST", "/models/tier-2-reasoning/test")
    assert not out["success"] and "returned no output" in out["error"]


def test_removing_a_model_is_refused_while_used_and_can_be_undone(account, openrouter):
    account.apply()
    used = account.call("POST", "/models/tier-2-reasoning/remove", expect=409,
                        json={"revision": account.revision()})["detail"]
    assert "tier PRIMARY_REASONING" in used["references"]
    account.call("PUT", "/models/tier-2-reasoning", json={"revision": account.revision(), "fallback_models": ["cloud-mini"]})
    before = account.get("")["active_version"]
    removed = account.call("POST", "/models/cloud-mini/remove", json={"revision": account.revision()})
    assert removed["dropped"] == ["tier-2-reasoning's fallbacks"]  # a fallback is dropped, not a reason to refuse
    assert account.get("")["draft"]["models"]["tier-2-reasoning"]["fallback_models"] == []
    out = account.apply()
    overview = account.get("")
    assert "cloud-mini" not in [m["name"] for m in overview["models"]]
    assert [r["name"] for r in overview["removed_models"]] == ["cloud-mini"]
    assert out["version"] > before and "cloud-mini" not in model_resolution.active_snapshot(account.user_id)[1]["models"]
    account.call("POST", "/models/cloud-mini/restore", json={"revision": account.revision()})
    assert "cloud-mini" in [m["name"] for m in account.get("")["models"]]
    account.call("POST", "/discard")  # Undo of a refused restore: the model is removed again, not left in the draft
    assert "cloud-mini" not in [m["name"] for m in account.get("")["models"]]
    assert [r["name"] for r in account.get("")["removed_models"]] == ["cloud-mini"]
    account.call("POST", "/models/nothing-here/remove", expect=404, json={"revision": account.revision()})


def _backups(data, worker_type):
    config = data["draft"]["workers"][worker_type]
    return config["fallback_model"], config["secondary_models"]


def test_disabling_a_model_drops_it_from_backups_and_model_fallbacks_and_applies(account, openrouter):
    account.worker("RANKER", fallback_model="cloud-mini", secondary_models=["tier-3-review"])
    account.worker("REVIEWER", fallback_model="tier-1-fast", secondary_models=["cloud-mini", "tier-2-reasoning"])
    account.call("PUT", "/models/tier-2-reasoning", json={"revision": account.revision(),
                                                          "fallback_models": ["cloud-mini", "tier-1-fast"]})
    account.apply()
    out = account.call("PUT", "/models/cloud-mini", json={"revision": account.revision(), "enabled": False})
    assert out["dropped"] == ["Ranker (backup 1)", "Reviewer (backup 2)", "tier-2-reasoning's fallbacks"]
    data = account.get("")
    assert _backups(data, "RANKER") == ("tier-3-review", [])  # the next backup moves up
    assert _backups(data, "REVIEWER") == ("tier-1-fast", ["tier-2-reasoning"])  # order kept
    assert data["draft"]["models"]["tier-2-reasoning"]["fallback_models"] == ["tier-1-fast"]
    assert account.apply()["status"] != "FAILED"
    active = model_resolution.active_snapshot(account.user_id)[1]
    assert active["models"]["cloud-mini"]["enabled"] is False and active["workers"]["RANKER"]["fallback_model"] == "tier-3-review"
    with SessionLocal() as db:
        entry = db.scalar(select(AIConfigAuditEntry).where(AIConfigAuditEntry.user_id == account.user_id,
                                                           AIConfigAuditEntry.action == "DISABLE"))
        assert entry.changes == [{"model": "cloud-mini", "dropped_from": out["dropped"]}]
    again = account.call("PUT", "/models/cloud-mini", json={"revision": account.revision(), "enabled": True})
    assert again["dropped"] == [] and _backups(account.get(""), "RANKER") == ("tier-3-review", [])  # not restored


def test_a_main_or_tier_model_is_never_dropped_and_still_blocks_removal(account, openrouter):
    account.worker("REVIEWER", model_mode="FIXED", primary_model="cloud-mini")
    account.worker("RANKER", fallback_model="cloud-mini")
    account.apply()
    out = account.call("PUT", "/models/cloud-mini", json={"revision": account.revision(), "enabled": False})
    assert out["dropped"] == ["Ranker (backup 1)"]
    assert account.get("")["draft"]["workers"]["REVIEWER"]["primary_model"] == "cloud-mini"  # its own model: kept
    refused = account.apply(expect=422)["detail"]["validation"]["errors"]
    assert any("Reviewer has no usable model" in e["message"] for e in refused)
    account.call("PUT", "/models/cloud-mini", json={"revision": account.revision(), "enabled": True})
    account.worker("RANKER", fallback_model="cloud-mini")
    used = account.call("POST", "/models/cloud-mini/remove", expect=409, json={"revision": account.revision()})
    assert used["detail"]["references"] == ["Reviewer (its model)"]
    assert _backups(account.get(""), "RANKER") == ("cloud-mini", [])  # a refused removal drops nothing
    tier = account.call("POST", "/models/tier-1-fast/remove", expect=409, json={"revision": account.revision()})
    assert "tier FAST" in tier["detail"]["references"]


def test_validation_issues_name_what_they_are_about():
    from app.services.ai_model_config import _issue, issue_text
    assert _issue("workers.RANKER.fallback_model", "x")["subject"] == "Ranker"
    assert _issue("tiers.FAST.model", "x")["subject"] == "Tier FAST"
    assert _issue("models.gpt-4.1.fallback_models.0", "x")["subject"] == "Model gpt-4.1"
    assert "subject" not in _issue("somewhere", "x")
    assert issue_text(_issue("workers.RANKER.fallback_model", "The fallback model cannot be the primary model")) == \
        "Ranker: The fallback model cannot be the primary model"
    assert issue_text(_issue("workers.REVIEWER.mode", "Reviewer has no usable model")) == "Reviewer has no usable model"
