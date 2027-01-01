"""Model failover: route health, thresholds, ordering by algorithm, the API and an end-to-end switch."""
import uuid
from datetime import UTC, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select

from app.db import SessionLocal
from app.main import app
from app.models import AppSetting, FailoverEvent, LLMRequestLog, ModelRouteState
from app.services import failover, failover_settings, model_health, model_resolution, rate_limits
from app.services.llm import LLMClient, LLMRateLimitError
from app.services.llm_telemetry import LLMCall
from app.services.model_resolution import resolve
from tests.conftest import ensure_test_user
from tests.test_ai_models import snapshot
from tests.test_llm_pipeline import gateway, ranking_prompt, run  # noqa: F401

client = TestClient(app)
CFG = failover_settings.resolve({})


@pytest.fixture
def owner():
    return ensure_test_user().id


@pytest.fixture(autouse=True)
def clean():
    def wipe():
        with SessionLocal() as db:
            db.execute(delete(ModelRouteState))
            db.execute(delete(FailoverEvent))
            db.execute(delete(LLMRequestLog).where(LLMRequestLog.request_id.like("failover-test-%")))
            for row in db.scalars(select(AppSetting)).all():  # thresholds a test saved never leak into the next one
                if "failover" in (row.preferences or {}):
                    row.preferences = {k: v for k, v in row.preferences.items() if k != "failover"}
            db.commit()
        model_health.reset_cache()
        failover.reset_cache()
    wipe()
    yield
    wipe()


def outcome(owner, model="mid", status="SUCCEEDED", error_type=None, worker="RANKER", rate_limit=None):
    model_health.record_outcome({"user_id": owner, "provider": "openrouter", "requested_model": model,
                                 "status": status, "error_type": error_type, "worker_type": worker}, rate_limit=rate_limit)


def route(owner, model="mid", worker=""):
    with SessionLocal() as db:
        return db.scalar(select(ModelRouteState).where(ModelRouteState.user_id == owner,
                                                       ModelRouteState.model == model,
                                                       ModelRouteState.worker_type == worker))


def events(owner):
    with SessionLocal() as db:
        return db.scalars(select(FailoverEvent).where(FailoverEvent.user_id == owner).order_by(FailoverEvent.id)).all()


# ───────────── judging a window: pure ─────────────

def rows(n_ok=0, n_fail=0, kind="PROVIDER_ERROR", latency=100):
    return ([{"status": "SUCCEEDED", "latency_ms": latency}] * n_ok
            + [{"status": "FAILED", "error_type": kind}] * n_fail)


def test_too_few_requests_are_never_judged():
    assert model_health.judge(model_health.summarize(rows(0, 4)), CFG) is None  # 4 < min_samples (5)


def test_failure_rate_rate_limits_and_schema_failures_breach_thresholds():
    assert model_health.judge(model_health.summarize(rows(2, 6)), CFG)[0] == "ERROR_RATE"
    assert model_health.judge(model_health.summarize(rows(10, 3, "RATE_LIMIT")), CFG)[0] == "RATE_LIMIT"
    assert model_health.judge(model_health.summarize(rows(2, 6, "SCHEMA_VALIDATION")), CFG)[0] == "SCHEMA"
    assert model_health.judge(model_health.summarize(rows(10, 0, latency=90000)), CFG) is None  # slow is not failing


def test_configuration_errors_say_nothing_about_a_model():
    stats = model_health.summarize(rows(5, 3, "CONFIGURATION") + rows(0, 1))
    assert stats.samples == 6 and stats.failures == 1


# ───────────── per-request outcomes rest and recover a route ─────────────

def test_a_rate_limit_rests_the_model_once_and_notifies(owner):
    outcome(owner, status="FAILED", error_type="RATE_LIMIT")
    outcome(owner, status="FAILED", error_type="RATE_LIMIT")  # still cooling: the same outage, not a new event
    state = route(owner)
    assert state.state == "COOLING" and state.cooling_until > model_health.utcnow()
    assert model_health.resting(owner, "mid", "RANKER") and not model_health.resting(owner, "other", "RANKER")
    found = events(owner)
    assert len(found) == 1 and found[0].cause == "RATE_LIMIT" and "mid" in found[0].message


def test_failures_in_a_row_rest_the_route_for_that_worker_only(owner):
    for _ in range(CFG["consecutive_failures"] - 1):
        outcome(owner, status="FAILED", error_type="PROVIDER_ERROR")
    assert not model_health.resting(owner, "mid", "RANKER")
    outcome(owner, status="FAILED", error_type="PROVIDER_ERROR")
    assert model_health.resting(owner, "mid", "RANKER") and not model_health.resting(owner, "mid", "TAILOR")


def test_a_success_between_failures_resets_the_run(owner):
    for _ in range(CFG["consecutive_failures"] - 1):
        outcome(owner, status="FAILED", error_type="PROVIDER_ERROR")
    outcome(owner)  # success
    outcome(owner, status="FAILED", error_type="PROVIDER_ERROR")
    assert not model_health.resting(owner, "mid", "RANKER")


def test_disabled_failover_and_configuration_errors_never_rest_a_route(owner):
    outcome(owner, status="FAILED", error_type="CONFIGURATION")
    assert route(owner) is None
    with SessionLocal() as db:
        failover_settings.update(db, owner, {"enabled": False})
    outcome(owner, status="FAILED", error_type="RATE_LIMIT")
    assert route(owner) is None
    with SessionLocal() as db:
        failover_settings.update(db, owner, {"enabled": True})


def test_a_rested_route_recovers_after_its_cooldown_and_enough_probe_successes(owner):
    outcome(owner, status="FAILED", error_type="RATE_LIMIT")
    with SessionLocal() as db:
        db.query(ModelRouteState).update({"cooling_until": model_health.utcnow() - timedelta(seconds=1)})
        db.commit()
    model_health.reset_cache()
    assert not model_health.resting(owner, "mid", "RANKER")  # half-open: traffic probes it
    outcome(owner)
    assert route(owner).state == "COOLING"  # one success is not enough (recovery_successes = 2)
    outcome(owner)
    assert route(owner).state == "HEALTHY"
    assert [e.cause for e in events(owner)] == ["RATE_LIMIT", "RECOVERED"]


def test_a_failed_probe_rests_the_route_again_for_longer(owner):
    outcome(owner, status="FAILED", error_type="RATE_LIMIT")
    first = route(owner).cooling_until - model_health.utcnow()
    with SessionLocal() as db:
        db.query(ModelRouteState).update({"cooling_until": model_health.utcnow() - timedelta(seconds=1)})
        db.commit()
    model_health.reset_cache()
    outcome(owner, status="FAILED", error_type="RATE_LIMIT")
    state = route(owner)
    assert state.stats["trips"] == 2 and state.cooling_until - model_health.utcnow() > first


def test_the_sweep_rests_a_route_whose_window_breaches_a_threshold(owner):
    with SessionLocal() as db:
        for i in range(8):
            ok = i < 2
            db.add(LLMRequestLog(request_id=f"failover-test-{uuid.uuid4()}", user_id=owner, provider="openrouter", stage="OTHER",
                                 requested_model="mid", model="mid", worker_type="RANKER",
                                 status="SUCCEEDED" if ok else "FAILED", error_type=None if ok else "PROVIDER_ERROR",
                                 latency_ms=100, created_at=model_health.utcnow()))
        db.commit()
        result = model_health.evaluate(db, owner)
    assert result["tripped"] == 1 and route(owner, worker="RANKER").state == "DEGRADED"
    assert events(owner)[0].cause == "ERROR_RATE"
    with SessionLocal() as db:
        assert model_health.evaluate(db, owner)["tripped"] == 0  # already resting: no second event
    assert len(events(owner)) == 1


# ───────────── choosing a model ─────────────

def worker():
    return resolve(snapshot(RANKER={"mode": "FIXED", "primary_model": "mid", "fallback_model": "fast",
                                    "secondary_models": ["deep", "mid", "fast"]}), "RANKER")


def test_secondary_models_are_ordered_and_deduplicated():
    w = worker()
    assert w.model == "mid" and w.chain() == ["fast", "deep"]


def test_a_healthy_primary_is_left_alone(owner):
    w = worker()
    assert failover.apply(w, owner) is w


def test_a_resting_primary_moves_to_the_next_healthy_model_and_keeps_the_rest_as_fallbacks(owner):
    outcome(owner, status="FAILED", error_type="RATE_LIMIT")
    moved = failover.apply(worker(), owner)
    assert moved.model == "fast" and moved.failed_over_from == "mid"
    assert moved.chain() == ["deep"]  # a rate-limited primary is not called at all while another model can answer
    assert "failover" in moved.note


def test_a_limited_model_hands_over_in_the_configured_order(owner):
    outcome(owner, status="FAILED", error_type="RATE_LIMIT")
    assert failover.apply(worker(), owner).model == "fast"


def test_settings_an_account_saved_before_are_ignored_and_dropped_on_the_next_save(owner):
    """Thresholds and the routing algorithm used to be editable: an old value neither applies nor survives a save."""
    from app.services.user_settings import settings_for

    with SessionLocal() as db:
        settings_for(db, owner).preferences = {"failover": {"algorithm": "LATENCY", "max_failure_pct": 5,
                                                           "rate_limit_rest_minutes": 7}}
        db.commit()
        values = failover_settings.for_user(db, owner)
        assert values["max_failure_pct"] == 50 and values["rate_limit_rest_minutes"] == 7 and "algorithm" not in values
        failover_settings.update(db, owner, {"notify": False})
        db.expire_all()
        assert settings_for(db, owner).preferences["failover"] == {"rate_limit_rest_minutes": 7, "notify": False}
        failover_settings.update(db, owner, {"notify": True, "rate_limit_rest_minutes": 0})


def test_a_worker_without_secondary_models_is_never_changed(owner):
    outcome(owner, status="FAILED", error_type="RATE_LIMIT")
    alone = resolve(snapshot(RANKER={"mode": "FIXED", "primary_model": "mid"}), "RANKER")
    assert failover.apply(alone, owner) is alone


def test_failover_fails_open(owner, monkeypatch):
    outcome(owner, status="FAILED", error_type="RATE_LIMIT")
    monkeypatch.setattr(failover, "order", lambda *a, **k: 1 / 0)
    w = worker()
    assert failover.apply(w, owner) is w


# ───────────── thresholds ─────────────

def test_settings_are_validated_and_defaults_are_not_stored(owner):
    with SessionLocal() as db:
        out = failover_settings.update(db, owner, {"usage_limit_rest_minutes": 60, "notify": False})
        assert out["values"] == {"enabled": True, "notify": False, "rate_limit_rest_minutes": 0,
                                 "usage_limit_rest_minutes": 60}
        for bad in ({"usage_limit_rest_minutes": -1}, {"algorithm": "LATENCY"}, {"max_failure_pct": 30},
                    {"nonsense": 1}, {"enabled": "yes"}):
            with pytest.raises(failover_settings.FailoverSettingError):
                failover_settings.update(db, owner, bad)
        failover_settings.update(db, owner, {"usage_limit_rest_minutes": 300, "notify": True})
        assert failover_settings.for_user(db, owner) == failover_settings.resolve({})


def test_api_settings_routes_events_and_reset(owner):
    name = "usage_limit_rest_minutes"
    assert client.get("/api/failover/settings").json()["values"][name] == 300
    assert client.put("/api/failover/settings", json={"values": {name: 20}}).json()["values"][name] == 20
    assert client.put("/api/failover/settings", json={"values": {name: -1}}).status_code == 400
    client.put("/api/failover/settings", json={"values": {name: 300}})
    outcome(owner, status="FAILED", error_type="RATE_LIMIT")
    listed = client.get("/api/failover/routes").json()
    assert len(listed["routes"]) == 1 and listed["routes"][0]["model"] == "mid" and listed["routes"][0]["resting"]
    feed = client.get("/api/failover/events?since_id=0").json()
    assert len(feed["events"]) == 1 and feed["latest_id"] == feed["events"][0]["id"] and feed["notify"]
    assert client.get(f"/api/failover/events?since_id={feed['latest_id']}").json()["events"] == []
    client.post("/api/failover/events/ack", json={"up_to_id": feed["latest_id"]})
    assert client.get("/api/failover/events?since_id=0").json()["events"][0]["acknowledged"]
    assert client.post("/api/failover/routes/reset", json={"model": "mid"}).status_code == 200
    assert client.get("/api/failover/routes").json()["routes"] == []
    assert client.post("/api/failover/routes/reset", json={"model": "never-seen"}).status_code == 404


# ───────────── end to end through the gateway ─────────────

def test_a_rate_limited_primary_fails_over_to_a_secondary_model_and_back(gateway, openrouter):  # noqa: F811
    gateway.worker("RANKER", fallback_model="tier-1-fast", secondary_models=["tier-3-review"])
    gateway.apply()
    uid = gateway.user_id
    primary = model_resolution.get(uid, "RANKER").model
    assert model_resolution.get(uid, "RANKER").chain() == ["tier-1-fast", "tier-3-review"]

    openrouter.rate_limited.add(primary)
    assert run(gateway, ranking_prompt()).routing["requested_model"] == "tier-1-fast"  # the backup answers this one ...
    assert model_health.resting(uid, primary, "RANKER")

    openrouter.chat_bodies.clear()
    result = run(gateway, ranking_prompt())  # ... and is asked first from now on
    assert result.routing["requested_model"] == "tier-1-fast" and len(openrouter.chat_bodies) == 1
    with SessionLocal() as db:
        last = db.scalars(select(LLMRequestLog).where(LLMRequestLog.user_id == uid)
                          .order_by(LLMRequestLog.id.desc())).first()
    assert last.requested_model == "tier-1-fast" and last.routing_cause == "FAILOVER"
    assert last.failed_over_from == primary  # the request's own fact, read by Running workers for finished tasks
    assert [e.cause for e in events(uid)] == ["RATE_LIMIT"]
    with SessionLocal() as db:  # Running workers reads the same plan: where the next request goes and why
        plan = LLMClient.for_user(db, uid).route_for("RANKER")
    assert plan["route"] == "OPENROUTER" and plan["model"] == "tier-1-fast" and plan["failed_over_from"] == primary
    assert plan["primary"] == primary and plan["mode"] == "TIER" and plan["configured"] == "PRIMARY_REASONING"
    assert LLMClient and LLMCall  # imported for the fixtures' sake


# ───────────── a model's own fallbacks ─────────────

def test_a_models_own_fallbacks_follow_the_workers_backups_and_take_over_when_it_rests(owner):
    snap = snapshot(RANKER={"mode": "FIXED", "primary_model": "mid", "fallback_model": "fast"})
    snap["models"]["mid"]["fallback_models"] = ["deep", "fast", "mid", "off"]  # repeats, itself, a disabled one
    w = resolve(snap, "RANKER")
    assert w.model_fallbacks == ("deep", "fast") and w.chain() == ["fast", "deep"]
    alone = resolve(snapshot(RANKER={"mode": "FIXED", "primary_model": "mid"}) | {
        "models": {**snapshot()["models"], "mid": {"enabled": True, "fallback_models": ["deep"]}}}, "RANKER")
    assert alone.chain() == ["deep"]  # no backups on the worker: the model's fallback still applies
    outcome(owner, status="FAILED", error_type="RATE_LIMIT")
    moved = failover.apply(alone, owner)
    assert moved.model == "deep" and moved.failed_over_from == "mid" and moved.chain() == []


def test_a_model_rests_for_its_own_time_before_it_is_tried_again(owner, monkeypatch):
    monkeypatch.setattr(model_resolution, "active_snapshot",
                        lambda uid: (3, {"models": {"mid": {"enabled": True, "rest_seconds": 3600}}}))
    outcome(owner, status="FAILED", error_type="RATE_LIMIT")
    rest = route(owner).cooling_until - model_health.utcnow()
    assert timedelta(minutes=59) < rest <= timedelta(hours=1)
    assert model_health._cooldown(CFG, 1) == timedelta(seconds=CFG["cooldown_seconds"])  # no rest time: the setting
    assert model_health._cooldown(CFG, 3, 3600) == timedelta(hours=1)  # a model's own rest time never grows
    assert model_health._cooldown(CFG, 2) == timedelta(seconds=2 * CFG["cooldown_seconds"])  # the setting doubles


def test_a_rate_limit_rests_the_model_for_the_accounts_rate_limit_rest(owner):
    with SessionLocal() as db:
        failover_settings.update(db, owner, {"rate_limit_rest_minutes": 30})
    outcome(owner, status="FAILED", error_type="RATE_LIMIT")
    rest = route(owner).cooling_until - model_health.utcnow()
    assert timedelta(minutes=29) < rest <= timedelta(minutes=30)
    cfg = {**CFG, "rate_limit_rest_minutes": 30}
    assert model_health._cooldown(cfg, 4, None, "RATE_LIMIT") == timedelta(minutes=30)  # never grows
    assert model_health._cooldown(cfg, 1, None, "ERROR_RATE") == timedelta(seconds=CFG["cooldown_seconds"])  # 429s only
    assert model_health._cooldown(cfg, 1, 3600, "RATE_LIMIT") == timedelta(hours=1)  # the model's own time wins


PLAN_CAP = ('{"error":"You reached the Free usage limit. Pro is $20/month for $60 of usage, '
              'with no 5-hour or weekly caps: https://example.com/upgrade"}')


def test_a_usage_cap_rests_the_model_for_the_accounts_usage_rest(owner):
    outcome(owner, status="FAILED", error_type="RATE_LIMIT", rate_limit=rate_limits.classify(PLAN_CAP))
    rest = route(owner).cooling_until - model_health.utcnow()
    assert timedelta(hours=4, minutes=59) < rest <= timedelta(hours=5)  # the default: 300 minutes, not 60 seconds
    assert "usage limit reached" in route(owner).reason


def test_a_named_reset_holds_the_model_until_then_even_when_it_is_already_resting(owner):
    outcome(owner, status="FAILED", error_type="RATE_LIMIT")  # a plain 429: the 60-second cooldown
    assert route(owner).cooling_until - model_health.utcnow() <= timedelta(seconds=60)
    reset = model_health.utcnow() + timedelta(hours=3)
    reset_ms = int(reset.replace(tzinfo=UTC).timestamp() * 1000)
    quota = rate_limits.classify(f'"free-models-per-day" "X-RateLimit-Reset":"{reset_ms}"')
    assert quota.kind == rate_limits.QUOTA
    outcome(owner, status="FAILED", error_type="RATE_LIMIT", rate_limit=quota)
    assert abs((route(owner).cooling_until - reset).total_seconds()) < 1  # held until the provider's reset
    assert [e.cause for e in events(owner)] == ["RATE_LIMIT"]  # one outage, one event


def test_a_request_too_large_for_the_rate_limit_does_not_rest_the_model(owner):
    too_large = rate_limits.classify("Request too large for model `x` on tokens per minute (TPM): Limit 8000, "
                                     "Requested 9197, please reduce your message size and try again")
    outcome(owner, status="FAILED", error_type="RATE_LIMIT", rate_limit=too_large)
    assert route(owner) is None and not model_health.resting(owner, "mid")
    stats = model_health.summarize([{"status": "FAILED", "error_type": "RATE_LIMIT",
                                     "error_message": "Request too large for model x"}] * 5)
    assert stats.rate_limits == 0 and stats.samples == 0


def test_a_usage_capped_model_through_the_gateway_rests_until_the_usage_rest(gateway, openrouter):  # noqa: F811
    uid = gateway.user_id
    primary = model_resolution.get(uid, "RANKER").model
    openrouter.rate_limited.add(primary)
    openrouter.rate_limit_messages[primary] = PLAN_CAP
    with pytest.raises(LLMRateLimitError) as raised:
        run(gateway, ranking_prompt())
    assert raised.value.rate_limit.kind == rate_limits.USAGE_CAP
    assert model_health.limited_until(uid, primary) - model_health.utcnow() > timedelta(hours=4)


def test_a_rate_limited_model_test_rests_that_model_not_the_model_list():
    from app.services.external_api import cooldown_provider

    assert cooldown_provider("OPENROUTER", "llm", {"model": "vendor/guard-8b"}) == "MODEL:vendor/guard-8b"
    assert cooldown_provider("OPENROUTER", "embedding", {"model": "vendor/embed"}) == "MODEL:vendor/embed"
    assert cooldown_provider("OPENROUTER_CATALOG", "model_market", None) == "OPENROUTER_CATALOG"
    assert cooldown_provider("APIFY", "actor", {"model": "x"}) == "APIFY"


def test_apply_during_a_cooldown_is_a_429_not_a_server_error(monkeypatch):
    from app.services import ai_model_config
    from app.services.external_api import RateLimitedCooldown

    def cooling(*_a, **_k):
        raise RateLimitedCooldown("OPENROUTER", 12)

    monkeypatch.setattr(ai_model_config, "apply", cooling)
    response = client.post("/api/settings/ai/apply", json={})
    assert response.status_code == 429 and "OPENROUTER" in response.json()["detail"]


def test_a_resting_backup_moves_behind_the_healthy_ones_while_the_primary_keeps_its_place(owner):
    w = resolve(snapshot(RANKER={"mode": "FIXED", "primary_model": "mid", "fallback_model": "fast",
                                 "secondary_models": ["deep"]}), "RANKER")
    assert w.chain() == ["fast", "deep"]
    outcome(owner, model="fast", status="FAILED", error_type="RATE_LIMIT")
    moved = failover.apply(w, owner)
    assert moved.model == "mid" and moved.failed_over_from is None and moved.chain() == ["deep"]  # fast: rate limited


# ───────────── OpenRouter's shared free-model quota ─────────────

RPM = "LLMRateLimitError: Rate limit exceeded: requests per minute"
FREE_QUOTA = "LLMRateLimitError: Rate limit exceeded: free-models-per-day. Add 10 credits"


def limit(owner, model, message, *, worker="RANKER"):
    model_health.record_outcome({"user_id": owner, "provider": "openrouter", "requested_model": model,
                                 "status": "FAILED", "error_type": "RATE_LIMIT", "worker_type": worker,
                                 "error_message": message}, rate_limit=rate_limits.classify(message))


def test_the_free_quota_is_told_from_an_ordinary_limit():
    assert rate_limits.free_pool(FREE_QUOTA) and not rate_limits.free_pool(RPM)


def test_the_free_quota_rests_every_free_model_for_every_worker_and_no_paid_one(owner):
    limit(owner, "a/one:free", FREE_QUOTA)
    assert model_health.resting(owner, "b/two:free", "REVIEWER") and model_health.limited_until(owner, "b/two:free", "TAILOR")
    assert model_health.resting(owner, "openrouter/free") and not model_health.resting(owner, "a/paid")
    assert route(owner, model_health.FREE_QUOTA).state == "COOLING" and route(owner, "a/one:free") is None
    assert [e.message.split(":")[0] for e in events(owner)] == ["Every free OpenRouter model is resting"]
    limit(owner, "b/two:free", FREE_QUOTA)  # the same outage again: still one event
    assert len(events(owner)) == 1


def test_any_other_limit_rests_only_its_model(owner):
    limit(owner, "a/one:free", RPM)
    assert model_health.resting(owner, "a/one:free") and not model_health.resting(owner, "b/two:free")
    assert route(owner, model_health.FREE_QUOTA) is None


def test_the_free_quota_rest_ends_and_recovers_like_any_route(owner):
    limit(owner, "a/one:free", FREE_QUOTA)
    with SessionLocal() as db:
        db.execute(ModelRouteState.__table__.update().where(ModelRouteState.model == model_health.FREE_QUOTA)
                   .values(cooling_until=model_health.utcnow() - timedelta(seconds=1)))
        db.commit()
    model_health.reset_cache()
    assert not model_health.resting(owner, "b/two:free")  # half-open: traffic probes it
    for _ in range(CFG["recovery_successes"]):
        outcome(owner, model="b/two:free")
    assert route(owner, model_health.FREE_QUOTA).state == "HEALTHY"


def test_a_person_sees_the_free_quota_rest_and_can_end_it(owner):
    limit(owner, "a/one:free", FREE_QUOTA)
    item = next(r for r in client.get("/api/failover/routes").json()["routes"] if r["model"] == model_health.FREE_QUOTA)
    assert item["free_quota"] is True
    response = client.post("/api/failover/routes/reset", json={"model": model_health.FREE_QUOTA, "worker_type": ""})
    assert response.status_code == 200, response.text
    assert not model_health.resting(owner, "b/two:free")


# ───────────── skipping and holding rate-limited models ─────────────

def chained(**escalation):
    snap = snapshot(RANKER={"mode": "FIXED", "primary_model": "mid", "fallback_model": "fast",
                            "secondary_models": ["deep"], **({"escalation": escalation} if escalation else {})})
    return resolve(snap, "RANKER")


def test_an_error_rested_backup_is_still_a_last_resort(owner):
    for _ in range(CFG["consecutive_failures"]):
        outcome(owner, model="fast", status="FAILED", error_type="PROVIDER_ERROR")
    assert failover.apply(chained(), owner).chain() == ["deep", "fast"]  # errors, not a rate limit: kept last


def test_when_every_model_is_rate_limited_the_request_is_held_until_the_first_clears(owner):
    w = chained()
    assert failover.held_seconds(w, owner) is None
    for model in ("mid", "fast"):
        outcome(owner, model=model, status="FAILED", error_type="RATE_LIMIT")
    assert failover.held_seconds(w, owner) is None  # deep can still answer
    outcome(owner, model="deep", status="FAILED", error_type="RATE_LIMIT")
    held = failover.held_seconds(w, owner)
    assert held and held <= CFG["cooldown_seconds"]
    with backoff_bypass():
        assert failover.held_seconds(w, owner) is None  # a task a person asked to run now still sends
    assert client.put("/api/failover/settings", json={"values": {"enabled": False}}).status_code == 200
    failover.reset_cache()
    assert failover.held_seconds(w, owner) is None


def backoff_bypass():
    from app.services import backoff

    return backoff.bypass()


def test_the_escalation_model_falls_back_only_to_its_own_fallbacks(owner):
    snap = snapshot(RANKER={"mode": "FIXED", "primary_model": "mid", "fallback_model": "fast",
                            "escalation": {"model": "deep", "conditions": ["LOW_CONFIDENCE"],
                                           "confidence_threshold": 0.9}})
    snap["models"]["deep"]["fallback_models"] = ["big"]
    w = resolve(snap, "RANKER")
    assert w.escalation.fallbacks == ("big",) and "big" in w.capabilities
    assert failover.escalation_target(w, owner) == "deep"
    outcome(owner, model="deep", status="FAILED", error_type="RATE_LIMIT")
    assert failover.escalation_target(w, owner) == "big"
    outcome(owner, model="big", status="FAILED", error_type="RATE_LIMIT")
    assert failover.escalation_target(w, owner) is None  # never "fast", the worker's own backup


# ───────────── end to end: holds and escalation ─────────────

def rest(uid, model, minutes=60):
    with SessionLocal() as db:
        model_health.trip(db, uid, model, "", cause="RATE_LIMIT", reason="test", cfg=CFG,
                          not_before=model_health.utcnow() + timedelta(minutes=minutes))
        db.commit()
    model_health.reset_cache()


def escalating(account, **extra):
    account.worker("RANKER", escalation={"model": "tier-3-review", "conditions": ["LOW_CONFIDENCE"],
                                         "confidence_threshold": 0.85, **extra})
    account.apply()


def test_a_rate_limited_escalation_model_keeps_the_first_answer_without_calling_it(gateway, openrouter):  # noqa: F811
    from app.models import SystemLogEntry

    escalating(gateway)
    rest(gateway.user_id, "tier-3-review")
    openrouter.answer("tier-2-reasoning", {"score": 60, "confidence": 0.5})
    result = run(gateway, ranking_prompt(), workflow_type="job", entity_id=7)
    assert result.data == {"score": 60, "confidence": 0.5}
    assert result.routing["escalation_skipped"] == {"reason": "LOW_CONFIDENCE", "cause": "RATE_LIMITED",
                                                    "model": "tier-3-review"}
    assert [b["model"] for b in openrouter.chat_bodies] == ["tier-2-reasoning"]  # nothing sent to the resting model
    with SessionLocal() as db:
        line = db.scalars(select(SystemLogEntry).where(SystemLogEntry.user_id == gateway.user_id,
                                                       SystemLogEntry.operation == "escalation_skipped")).one()
    assert line.status == "RATE_LIMITED" and line.entity_id == 7 and "first answer stands" in line.message


def test_an_escalation_that_hits_a_429_keeps_the_first_answer(gateway, openrouter):  # noqa: F811
    escalating(gateway)
    openrouter.answer("tier-2-reasoning", {"score": 60, "confidence": 0.5})
    openrouter.rate_limited.add("tier-3-review")
    result = run(gateway, ranking_prompt())
    assert result.data["score"] == 60 and result.routing["escalation_skipped"]["cause"] == "RATE_LIMIT"
    assert [b["model"] for b in openrouter.chat_bodies] == ["tier-2-reasoning", "tier-3-review"]


def test_a_schema_failure_with_nowhere_to_escalate_keeps_its_own_error(gateway, openrouter):  # noqa: F811
    from app.services.llm import LLMResponseError

    gateway.worker("RANKER", escalation={"model": "tier-3-review", "conditions": ["SCHEMA_FAILURE"]})
    gateway.apply()
    rest(gateway.user_id, "tier-3-review")
    openrouter.answer("tier-2-reasoning", "this is not json")
    with pytest.raises(LLMResponseError) as raised:
        run(gateway, ranking_prompt())
    assert not getattr(raised.value, "_jobhunt_escalated", False)  # its correction retry is still allowed
    assert [b["model"] for b in openrouter.chat_bodies] == ["tier-2-reasoning"]


def test_every_model_rate_limited_sends_nothing_and_gives_the_wait(gateway, openrouter):  # noqa: F811
    gateway.worker("RANKER", fallback_model="tier-1-fast")
    gateway.apply()
    uid = gateway.user_id
    for model in (model_resolution.get(uid, "RANKER").model, "tier-1-fast"):
        rest(uid, model, minutes=10)
    before = len(logs_of(uid))
    with pytest.raises(LLMRateLimitError) as raised:
        run(gateway, ranking_prompt())
    assert 0 < raised.value.held_seconds <= 600 and openrouter.chat_bodies == []
    assert len(logs_of(uid)) == before  # a held request is not a provider call


def test_a_rate_limited_backup_is_not_asked(gateway, openrouter):  # noqa: F811
    gateway.worker("RANKER", fallback_model="tier-1-fast", secondary_models=["tier-3-review"])
    gateway.apply()
    rest(gateway.user_id, "tier-1-fast")
    openrouter.rate_limited.add("tier-2-reasoning")
    run(gateway, ranking_prompt())
    assert [b["model"] for b in openrouter.chat_bodies] == ["tier-2-reasoning", "tier-3-review"]


def test_with_failover_off_a_resting_model_is_waited_for_not_replaced(gateway, openrouter):  # noqa: F811
    gateway.worker("RANKER", fallback_model="tier-1-fast")
    gateway.apply()
    with SessionLocal() as db:
        failover_settings.update(db, gateway.user_id, {"enabled": False})
        db.commit()
    failover.reset_cache()
    openrouter.rate_limited.add("tier-2-reasoning")
    run(gateway, ranking_prompt())  # an error still reaches the backup
    with pytest.raises(LLMRateLimitError):  # but now the model's own cooldown is running
        run(gateway, ranking_prompt())
    assert [b["model"] for b in openrouter.chat_bodies] == ["tier-2-reasoning", "tier-1-fast"]


def logs_of(uid):
    with SessionLocal() as db:
        return db.scalars(select(LLMRequestLog).where(LLMRequestLog.user_id == uid)).all()
