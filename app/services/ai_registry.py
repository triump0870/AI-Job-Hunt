"""The model registry: the OpenRouter models an account chose, what is known about each, and whether it works.

    openrouter_candidates()  the top models OpenRouter lists for some criteria, to choose from
    discover_openrouter()    adds the chosen ones to the catalog and refreshes what OpenRouter says about the rest
    test_model()             one tiny request to a model → success, latency, what answered
    test_worker()            a worker's fixture task through the real LLM layer, with the draft or active configuration

Facts come only from what OpenRouter reports. What it does not say stays NULL — unknown — and the UI shows "unknown"
rather than a guess.
"""
from __future__ import annotations

import time
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import AIModel
from app.prompts import build_model_health_prompt, build_worker_test_prompt
from app.services import ai_model_config as config
from app.services import model_market, model_resolution
from app.services.ai_workers import WORKERS
from app.services.external_api import RateLimitedCooldown
from app.services.llm.providers.base import NOT_CONFIGURED, EmbedRequest, ProviderError
from app.services.llm.providers.openrouter import OpenRouter
from app.services.redaction import redact_text
from app.settings import get_settings

JSON_TYPES = {"string": str, "number": (int, float), "array": list, "object": dict, "boolean": bool}


# ───────────── choose the top models, then add them to the catalog ─────────────

OPENROUTER_RANKS = ("cheapest", "context", "newest", "quality")
OPENROUTER_MAX_PICK = 50


def _listed(user_id: int, source: str, *, refresh: bool = False) -> list[model_market.MarketModel]:
    """One of OpenRouter's public model lists (cached for MODEL_MARKET_CACHE_HOURS); raises when there is none."""
    if not get_settings().model_market_enabled:
        raise config.AIConfigError("Reading public model catalogs is switched off on this server (MODEL_MARKET_ENABLED)")
    state = model_market.load(user_id, [source], refresh=refresh)[source]
    rows = model_market.parse_openrouter(state.data) if state.data is not None else []
    if not rows:
        raise config.AIConfigError(f"Could not read OpenRouter's model list: {state.error or 'it listed no models'}",
                                   status="UNAVAILABLE")
    return rows


def _quality_available() -> bool:
    return bool(get_settings().artificial_analysis_api_key)


def openrouter_candidates(db: Session, user_id: int, criteria: model_market.PickCriteria) -> dict[str, Any]:
    """The top `limit` OpenRouter models for the criteria, for the person to choose from. Adds nothing."""
    if criteria.rank not in OPENROUTER_RANKS:
        raise config.AIConfigError(f"Rank by one of: {', '.join(OPENROUTER_RANKS)}")
    if criteria.rank == "quality" and not _quality_available():
        raise config.AIConfigError("Ranking by quality needs ARTIFICIAL_ANALYSIS_API_KEY on the server")
    rows = _listed(user_id, "openrouter_embeddings" if criteria.embedding else "openrouter")
    if criteria.rank == "quality":
        state = model_market.load(user_id, ["artificial_analysis"])["artificial_analysis"]
        model_market.attach_benchmarks(rows, model_market.parse_artificial_analysis(state.data)
                                       if state.data is not None else {})
    have = set(db.scalars(select(AIModel.model_name).where(AIModel.user_id == user_id,
                                                           AIModel.removed_at.is_(None))).all())
    picked, matching = model_market.pick_top(rows, criteria, have, max_pick=OPENROUTER_MAX_PICK)
    return {"models": picked, "matching": matching, "listed": len(rows),
            "ranks": [r for r in OPENROUTER_RANKS if r != "quality" or _quality_available()]}


def _facts(row: model_market.MarketModel) -> dict[str, Any]:
    return {"context_window": row.context_window, "max_output_tokens": row.max_output_tokens,
            "supports_structured_output": row.structured_output, "supports_tools": row.tools,
            "supports_reasoning": row.reasoning, "supports_vision": row.vision}


def discover_openrouter(db: Session, user_id: int, ids: list[str]) -> dict[str, Any]:
    """Add the chosen OpenRouter models to the catalog, and refresh what OpenRouter states about the ones already in
    it. Never adds a model nobody chose, and never deletes one OpenRouter stopped listing (an assignment may use it)."""
    config.ensure_seeded(db, user_id)
    chosen = list(dict.fromkeys(str(i).strip() for i in ids or [] if str(i).strip()))
    if len(chosen) > OPENROUTER_MAX_PICK:
        raise config.AIConfigError(f"Add at most {OPENROUTER_MAX_PICK} OpenRouter models at a time")
    started = config.utcnow()
    rows = {m.model_name: m for m in db.scalars(select(AIModel).where(AIModel.user_id == user_id)).all()}
    listed = {row.model_id: row for row in _listed(user_id, "openrouter", refresh=True)}
    embedders: dict[str, model_market.MarketModel] = {}
    if set(chosen) - listed.keys() or any(m.model_type == "EMBEDDING" and m.removed_at is None for m in rows.values()):
        embedders = {row.model_id: row for row in _listed(user_id, "openrouter_embeddings", refresh=True)}
    listed = {**listed, **embedders}
    unknown = [i for i in chosen if i not in listed]
    if unknown:
        raise config.AIConfigError(f"OpenRouter does not list {', '.join(unknown[:5])}", unknown=unknown)
    before = {name: config.model_snapshot(row) for name, row in rows.items()}
    known = [name for name, row in rows.items() if row.removed_at is None]
    added, missing = [], []
    for name in dict.fromkeys([*chosen, *known]):
        row = rows.get(name)
        if name not in listed:
            missing.append(name)
            continue
        market = listed[name]
        if row is None:
            row = AIModel(user_id=user_id, model_name=name, display_name=market.name or name, source="OPENROUTER",
                          model_type="EMBEDDING" if name in embedders else "CUSTOM", created_at=started)
            db.add(row)
            rows[name] = row
            added.append(name)
        elif row.removed_at is not None:  # choosing it again brings it back usable, as Restore does
            row.removed_at, row.enabled = None, True
        for key, value in _facts(market).items():
            setattr(row, key, value)
        row.last_synced_at = row.updated_at = started
    db.flush()
    changed = any(config.model_snapshot(row) != before.get(name) for name, row in rows.items() if name in before)
    state = config.locked_state(db, user_id)
    if changed or added:
        state.draft_revision += 1
    config.audit(db, user_id, "DISCOVER", actor=config._actor(db, user_id),
                 changes=[{"added": added, "missing": missing, "models": len(chosen)}])
    db.commit()
    return {"models": len(chosen), "added": added, "missing": missing, "facts_changed": changed,
            "draft_revision": state.draft_revision}


# ───────────── tests ─────────────

TEST_MAX_TOKENS = 512
# A fixed, fictional input for an embedding model's test: no account data is ever sent.
EMBEDDING_TEST_INPUT = "Job Hunt OS embedding test"


def _record(db: Session, user_id: int, name: str, result: dict[str, Any], *, health: bool = True) -> None:
    """Keep a test's outcome on the model (`health` False: it says nothing about the model) and in the audit."""
    row = db.scalar(select(AIModel).where(AIModel.user_id == user_id, AIModel.model_name == name))
    if row is not None and health:
        row.health_status = "HEALTHY" if result["success"] else "UNHEALTHY"
        row.health_checked_at, row.health_latency_ms, row.health_error = config.utcnow(), result["latency_ms"], \
            result["error"]
        if result.get("embedding_dimensions"):
            row.embedding_dimensions = result["embedding_dimensions"]  # measured, not guessed
    config.audit(db, user_id, "MODEL_TEST", actor=config._actor(db, user_id),
                 result="SUCCEEDED" if result["success"] else "FAILED", changes=[{"model": name}],
                 error=result["error"])
    db.commit()


def test_embedding_model(db: Session, user_id: int, name: str) -> dict[str, Any]:
    """Embed one fixed sentence; records health and the vector size the model actually returned."""
    from app.services.ai_config import resolve as resolve_ai_config
    from app.services.user_settings import ai_overrides, user_keys

    settings = get_settings()
    guard = resolve_ai_config(settings, ai_overrides(db, user_id))["require_free"]
    adapter = OpenRouter(user_keys(db, user_id).get("openrouter"), user_id, settings)
    db.commit()  # no transaction across the model call
    result: dict[str, Any] = {"model": name, "success": False, "latency_ms": None, "answered_by": None,
                              "embedding_dimensions": None, "error": None}
    clock, health = time.monotonic(), True
    try:
        answer = adapter.embed(EmbedRequest(name, [EMBEDDING_TEST_INPUT], 0, require_free=guard,
                                            operation="model_test",
                                            timeout=int(settings.rag_embed_timeout_seconds or 60)))
        if not answer.vectors[0]:
            raise ProviderError("FAILED", "The model returned no vector; it may not be an embedding model")
        result.update(success=True, embedding_dimensions=len(answer.vectors[0]), answered_by=answer.model)
    except ProviderError as exc:
        health, result["error"] = exc.kind not in (NOT_CONFIGURED, "AUTH"), redact_text(str(exc), 500)
    except RateLimitedCooldown as exc:
        health, result["error"] = False, redact_text(str(exc), 500)
    result["latency_ms"] = int((time.monotonic() - clock) * 1000)
    _record(db, user_id, name, result, health=health)
    return result


def test_model(db: Session, user_id: int, name: str) -> dict[str, Any]:
    """A tiny, safe request straight to one model, sent the way a worker would send it (the account's own key and
    free-only guard). Records the model's health; no account data is sent. A setup problem (no key, the guard) is
    reported without calling the model unhealthy."""
    from app.services.llm import LLMCall, LLMClient, LLMConfigError, LLMError

    row = db.scalar(select(AIModel).where(AIModel.user_id == user_id, AIModel.model_name == name))
    if row is None:
        raise config.NotFound(f"Unknown model {name}")
    if row.model_type == "EMBEDDING":
        return test_embedding_model(db, user_id, name)
    worker = model_resolution.ResolvedWorker(
        worker_type="MODEL_TEST", mode="FIXED", configured=name, model=name, max_output_tokens=TEST_MAX_TOKENS,
        temperature=0, reasoning_effort="low",  # withheld from a model not known to reason
        retry_count=0, capabilities={name: config.model_snapshot(row)})
    client = LLMClient.for_user(db, user_id)
    db.commit()  # no transaction across the model call; its telemetry is written from another session
    result: dict[str, Any] = {"model": name, "success": False, "latency_ms": None, "answered_by": None,
                              "structured_output": None, "error": None}
    clock, health = time.monotonic(), True
    try:
        answer = client.generate_prompt(build_model_health_prompt(), LLMCall(
            workflow_type="system", worker_type="MODEL_TEST", resolved=worker, no_escalation=True))
        if not answer.data:
            raise LLMError("The model returned no output. A reasoning model may need more tokens than the test allows, "
                           "or the model may not answer chat requests")
        result.update(success=True, answered_by=answer.model,
                      structured_output=isinstance(answer.data, dict) and answer.data.get("ok") is True)
    except LLMConfigError as exc:
        health, result["error"] = exc.kind == "MODEL_MISSING", redact_text(str(exc), 500)
    except (LLMError, ValueError) as exc:
        result["error"] = redact_text(str(exc), 500)
    result["latency_ms"] = int((time.monotonic() - clock) * 1000)
    _record(db, user_id, name, result, health=health)
    return result


def _schema_check(expected: dict[str, str]):
    def check(data: dict[str, Any]) -> dict[str, Any]:
        def wrong(value: Any, kind: str) -> bool:
            # JSON booleans are Python ints; a boolean is only right where the schema asks for one.
            return not isinstance(value, JSON_TYPES[kind]) or (isinstance(value, bool) and kind != "boolean")

        problems = [f"{key} ({kind})" for key, kind in expected.items() if wrong(data.get(key), kind)]
        if problems:
            raise ValueError("missing or mistyped: " + ", ".join(problems))
        return data
    return check


def test_worker(db: Session, user_id: int, worker_type: str, *, use_draft: bool = True) -> dict[str, Any]:
    """Run the worker's fixture task through the real LLM layer with the draft (or active) configuration.

    Sends fictional sample data only, never a real application. Recorded in Monitoring like any request.
    """
    from app.services.llm import LLMCall, LLMClient, LLMError

    if worker_type not in WORKERS:
        raise config.NotFound(f"Unknown worker {worker_type}")
    config.ensure_seeded(db, user_id)
    active = config.active_version(db, user_id)
    snapshot = config.draft_snapshot(db, user_id) if use_draft else config.snapshot_of(active)
    if WORKERS[worker_type].capability == "EMBEDDING":
        model, _assigned, note = model_resolution.resolve_model(snapshot, worker_type)
        if model is None:
            return {"worker_type": worker_type, "configuration": "draft" if use_draft else "active", "model": None,
                    "success": False, "error": f"No embedding model is assigned ({note})"}
        out = test_embedding_model(db, user_id, model)
        expected = ((snapshot.get("models") or {}).get(model) or {}).get("embedding_dimensions")
        if out["success"] and expected and out["embedding_dimensions"] != expected:
            out.update(success=False, error=f"{model} returned {out['embedding_dimensions']}-dimension vectors; "
                                            f"the configuration says {expected}")
        return {"worker_type": worker_type, "configuration": "draft" if use_draft else "active", **out}
    client = LLMClient.for_user(db, user_id)
    resolved = model_resolution.resolve(snapshot, worker_type, None if use_draft else active.version_number,
                                        default=client.default_models(worker_type))
    prompt, expected = build_worker_test_prompt(worker_type)
    db.commit()  # no transaction across the model call; its telemetry is written from another session
    out: dict[str, Any] = {"worker_type": worker_type, "configuration": "draft" if use_draft else "active",
                           "model": resolved.model, "assignment": resolved.configured, "note": resolved.note,
                           "success": False, "schema_ok": None, "error": None}
    clock = time.monotonic()
    try:
        result = client.generate_prompt(prompt, LLMCall(workflow_type="system", worker_type=worker_type,
                                                        resolved=resolved,
                                                        validate=_schema_check(expected)))
        out.update(success=True, schema_ok=True, routing=result.routing,
                   answered_by=result.model, latency_ms=(result.routing or {}).get("latency_ms"),
                   input_tokens=result.usage.input_tokens if result.usage else None,
                   output_tokens=result.usage.output_tokens if result.usage else None)
    except ValueError as exc:  # the answer arrived but did not match the fixture's schema
        out.update(schema_ok=False, error=redact_text(str(exc), 500))
    except LLMError as exc:
        out.update(error=redact_text(str(exc), 500), schema_ok=False if "JSON" in str(exc) else None)
    out.setdefault("latency_ms", int((time.monotonic() - clock) * 1000))
    if out.get("latency_ms") is None:
        out["latency_ms"] = int((time.monotonic() - clock) * 1000)
    config.audit(db, user_id, "WORKER_TEST", actor=config._actor(db, user_id),
                 result="SUCCEEDED" if out["success"] else "FAILED",
                 changes=[{"worker_type": worker_type, "configuration": out["configuration"]}], error=out["error"])
    db.commit()
    return out
