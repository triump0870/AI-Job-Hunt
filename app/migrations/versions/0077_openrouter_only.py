"""OpenRouter is the only AI provider

LiteLLM, saved connections and direct OpenAI, Anthropic and Gemini keys are gone, so an account has one AI setup, in
which a model is named by its OpenRouter id ("vendor/model" instead of "openrouter/vendor/model").

* An account with an OpenRouter setup keeps it, its draft and its versions, with the models renamed.
* An account that used OpenRouter directly before it had a setup of its own there keeps asking what it asked.
* An account with only a LiteLLM setup keeps every assignment that OpenRouter served, whether the model came from
  OpenRouter's list, an OpenRouter connection, or a LiteLLM alias of an OpenRouter model. A worker on any other model
  (Ollama, Groq, …) has no model of its own afterwards: it follows the default model from Settings.
* A stage model saved in Settings (ranking, tailoring, review, follow-up) becomes the model of that worker, when the
  worker has none of its own. This includes an account that saved one and has no AI setup yet.
* An OpenRouter key saved on a connection moves to Settings when Settings had none.

Deleted for good: models OpenRouter does not serve, LiteLLM's address and key, saved connections, and saved OpenAI,
Anthropic and Gemini keys. Telemetry rows stay. BACK UP THE DATABASE FIRST.

Downgrade restores the tables and columns, empty, and deletes the AI setup: the previous release then creates a new
one. Only a backup brings the old one back.

Revision ID: 0077
Revises: 0076
Create Date: 2027-01-01 10:00:00
"""
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

import sqlalchemy as sa
from alembic import op

revision: str = '0077'
down_revision: str | None = '0076'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

PREFIX = "openrouter/"
MODEL_TYPES = ("FAST", "BALANCED", "REASONING", "DEEP_REASONING", "EMBEDDING", "CUSTOM")
MODES = ("FIXED", "TIER")
STAGE_WORKERS = {"rank": ("RANKER",), "tailor": ("TAILOR", "EVIDENCE_EXTRACTION"), "review": ("REVIEWER",),
                 "followup": ("FOLLOWUP",)}
EMBEDDER = "EMBEDDER"
# What a model's snapshot entry holds besides its name.
FACTS = ("supports_structured_output", "supports_tools", "supports_reasoning", "supports_vision", "context_window",
         "max_context_window", "max_output_tokens", "embedding_dimensions", "rest_seconds")
OLD_FACTS = ("provider", "underlying_model", "connection_id", "upstream_model", "managed", "deployment_params",
             "router_models", "present_in_litellm", "source")
# Snapshot key → worker column.
ASSIGNMENT = {"mode": "model_mode", "primary_model": "primary_model", "tier": "tier_name",
              "fallback_model": "fallback_model", "secondary_models": "secondary_models", "escalation": "escalation"}
TUNING = ("temperature", "max_output_tokens", "context_window", "prompt_token_budget", "reasoning_effort",
          "timeout_seconds", "retry_count", "max_concurrency")

_json = sa.JSON(none_as_null=True)


def _table(table: str, /, **columns: Any) -> sa.TableClause:
    return sa.table(table, sa.column("id", sa.Integer), sa.column("user_id", sa.Integer),
                    *(sa.column(n, t) for n, t in columns.items()))


STAMP = {"created_at": sa.DateTime, "updated_at": sa.DateTime}
MODELS = _table("ai_models", litellm_model_name=sa.String, display_name=sa.String, provider=sa.String,
                underlying_model=sa.String, connection_id=sa.Integer, upstream_model=sa.String, enabled=sa.Boolean,
                model_type=sa.String, fallback_models=_json, removed_at=sa.DateTime, source=sa.String,
                managed=sa.Boolean, present_in_litellm=sa.Boolean, health_status=sa.String, **STAMP)
TIERS = _table("model_tiers", route=sa.String, name=sa.String, litellm_model_name=sa.String, enabled=sa.Boolean)
WORKERS = _table("worker_model_configs", route=sa.String, worker_type=sa.String, model_mode=sa.String,
                 primary_model=sa.String, tier_name=sa.String, fallback_model=sa.String, secondary_models=_json,
                 escalation=_json, enabled=sa.Boolean, temperature=sa.Float, max_output_tokens=sa.Integer,
                 context_window=sa.Integer, prompt_token_budget=sa.Integer, reasoning_effort=sa.String,
                 timeout_seconds=sa.Integer, retry_count=sa.Integer, max_concurrency=sa.Integer,
                 use_structured_output=sa.Boolean, **STAMP)
VERSIONS = _table("ai_config_versions", route=sa.String, version_number=sa.Integer, configuration_snapshot=sa.JSON,
                  changed_by=sa.String, source=sa.String, change_summary=sa.Text, changes=sa.JSON,
                  created_at=sa.DateTime)
CONNECTIONS = _table("ai_connections", preset=sa.String, api_key_enc=sa.Text, removed_at=sa.DateTime)
SETTINGS = _table("app_settings", llm_provider=sa.String, model=sa.String, preferences=_json,
                  openrouter_api_key_enc=sa.Text)
LOGS = _table("llm_request_logs", fallback_used=sa.Boolean, routing_cause=sa.String)
COOLDOWNS = _table("provider_cooldowns", provider=sa.String)


# ───────────── names: pure ─────────────

def openrouter_id(name: str | None) -> str | None:
    """The OpenRouter id in "openrouter/vendor/model" or "vendor/model". OpenRouter's own models really are called
    openrouter/free and openrouter/auto, so a name with one slash is already an id."""
    name = (name or "").strip()
    if name.startswith(PREFIX) and name.count("/") >= 2:
        name = name[len(PREFIX):]
    return name if "/" in name else None


def served_id(name: str, entry: dict[str, Any], openrouter_connections: set[int]) -> str | None:
    """What OpenRouter calls a catalog model; None when something else served it."""
    if entry.get("connection_id") is not None:
        if entry["connection_id"] not in openrouter_connections:
            return None
        return openrouter_id(entry.get("upstream_model") or name)
    return openrouter_id(entry.get("underlying_model")) if (entry.get("provider") or "").lower() == "openrouter" else None


def convert(snapshot: dict[str, Any], connections: set[int], known: dict[str, str]) -> dict[str, Any]:
    """A configuration snapshot with OpenRouter ids, without what OpenRouter does not serve. `known` adds the names
    the catalog has now to the ones the snapshot explains itself."""
    ids = dict(known)
    for name, entry in (snapshot.get("models") or {}).items():
        served = served_id(name, entry, connections)
        if served:
            ids[name] = served

    def named(name: str | None) -> str | None:
        if not name:
            return None
        return ids.get(name) or (openrouter_id(name) if name.startswith(PREFIX) else None)

    def names(values: Any, without: str | None = None) -> list[str]:
        found = (named(v) for v in values or [] if isinstance(v, str))
        return [v for v in dict.fromkeys(found) if v and v != without]

    models: dict[str, Any] = {}
    for name, entry in (snapshot.get("models") or {}).items():
        new = ids.get(name)
        if new is None or (new in models and not name.startswith(PREFIX)):
            continue
        models[new] = {**{k: v for k, v in entry.items() if k not in OLD_FACTS},
                       "fallback_models": names(entry.get("fallback_models"), new)}
        if models[new].get("model_type") not in MODEL_TYPES:
            models[new]["model_type"] = "CUSTOM"
    tiers = {name: {**tier, "model": named(tier.get("model"))} for name, tier in (snapshot.get("tiers") or {}).items()}

    def tier_model(name: str | None) -> str | None:
        tier = tiers.get(name or "") or {}
        return tier.get("model") if tier.get("enabled", True) else None

    workers = {}
    for worker, config in (snapshot.get("workers") or {}).items():
        primary = named(config.get("primary_model")) if config.get("mode") == "FIXED" else None
        tier = config.get("tier") if config.get("mode") != "FIXED" and tier_model(config.get("tier")) else None
        model = primary or tier_model(tier)
        new = {**config, "mode": "TIER" if tier else "FIXED", "primary_model": primary, "tier": tier,
               "fallback_model": None, "secondary_models": [], "escalation": None}
        if model is None:  # settings chosen for a model it no longer has do not fit the default model
            new.update(dict.fromkeys(TUNING))
            if worker == EMBEDDER:
                new["enabled"] = False
        else:
            backups = names((config.get("fallback_model"), *(config.get("secondary_models") or [])), model)
            new["fallback_model"], new["secondary_models"] = (backups[0] if backups else None), backups[1:]
            policy = config.get("escalation") or {}
            target = named(policy.get("model")) if policy.get("model") else tier_model(policy.get("tier"))
            if target and target != model:
                new["escalation"] = {**policy, "model": target if policy.get("model") else None}
        workers[worker] = new
    return {"schema": 2, "models": models, "tiers": tiers, "workers": workers}


def asked_directly(snapshot: dict[str, Any]) -> dict[str, Any]:
    """What an account that never went through LiteLLM really asked: a worker's own OpenRouter model with its
    OpenRouter backups, or the default model. Its other settings had no effect there, so they must not start now."""
    workers = {}
    for worker, config in (snapshot.get("workers") or {}).items():
        if worker == EMBEDDER:
            workers[worker] = config
            continue
        names = (config.get("primary_model") if config.get("mode") == "FIXED" else None, config.get("fallback_model"),
                 *(config.get("secondary_models") or []))
        primary, *backups = (n if n and n.startswith(PREFIX) else None for n in names)
        tier = (snapshot.get("tiers") or {}).get(config.get("tier") or "") if config.get("mode") != "FIXED" else None
        tier = config["tier"] if ((tier or {}).get("model") or "").startswith(PREFIX) else None
        if not primary and not tier:
            backups = []
        workers[worker] = {**config, **dict.fromkeys(TUNING), "mode": "TIER" if tier else "FIXED", "tier": tier,
                           "escalation": None,
                           "primary_model": primary, "fallback_model": None, "secondary_models": backups,
                           "enabled": True}
    return {**snapshot, "workers": workers}


def assign_stages(snapshot: dict[str, Any], stages: dict[str, str]) -> bool:
    """Give a worker with no model its saved stage model, adding a worker the setup lacks. True when one was given."""
    changed = False
    workers = snapshot.setdefault("workers", {})
    for stage, model in stages.items():
        for worker in STAGE_WORKERS[stage]:
            config = workers.setdefault(worker, {
                **dict.fromkeys((*ASSIGNMENT, *TUNING)), "mode": "FIXED", "secondary_models": [], "enabled": True,
                "use_structured_output": True})
            if not config.get("primary_model") and not config.get("tier"):
                config.update(mode="FIXED", primary_model=model)
                changed = True
    return changed


def add_missing(snapshot: dict[str, Any]) -> None:
    """Every model the setup names is in its catalog."""
    named = {t.get("model") for t in snapshot["tiers"].values()}
    for config in snapshot["workers"].values():
        named |= {config.get("primary_model"), config.get("fallback_model"), *(config.get("secondary_models") or []),
                  (config.get("escalation") or {}).get("model")}
    for entry in snapshot["models"].values():
        named |= set(entry.get("fallback_models") or [])
    for name in sorted(n for n in named if n and n not in snapshot["models"]):
        snapshot["models"][name] = {"display_name": name, "enabled": True, "model_type": "CUSTOM",
                                    **dict.fromkeys(FACTS), "overrides": {}, "fallback_models": []}


# ───────────── one account ─────────────

def _ai_settings(bind: Any, row: Any) -> tuple[dict[str, str], bool]:
    """Settings in the new shape; returns the stage models to hand to workers, and whether requests went straight to a
    provider instead of through LiteLLM."""
    preferences = dict(row.preferences or {})
    ai = dict(preferences.get("ai") or {})
    provider = ai.get("llm_provider") or ""
    direct = (ai.get("previous_provider") or "") if provider == "litellm" else provider
    ours = direct in ("", "openrouter")
    model = openrouter_id(ai.get("model")) if ours else None
    stages = {stage: served for stage, name in (ai.get("stage_models") or {}).items()
              if stage in STAGE_WORKERS and ours and (served := openrouter_id(name)) and served != model}
    if ai:
        ai = {**{k: v for k, v in ai.items() if k not in ("previous_provider", "stage_models")},
              "llm_provider": provider if provider in ("openrouter", "mock") else "", "model": model or ""}
        preferences["ai"] = ai
    bind.execute(sa.update(SETTINGS).where(SETTINGS.c.id == row.id).values(
        preferences=preferences or None, model=model or "openrouter/free",
        llm_provider="mock" if provider == "mock" or (not provider and row.llm_provider == "mock") else "openrouter"))
    return stages, (provider or row.llm_provider) != "litellm"


def _from_rows(models: list[Any], tiers: list[Any], workers: list[Any]) -> dict[str, Any]:
    return {"models": {m.litellm_model_name: {k: getattr(m, k) for k in (
                "display_name", "provider", "underlying_model", "connection_id", "upstream_model", "enabled",
                "model_type", "fallback_models")} for m in models if m.removed_at is None},
            "tiers": {t.name: {"model": t.litellm_model_name, "enabled": t.enabled} for t in tiers},
            "workers": {w.worker_type: {key: getattr(w, column) for key, column in ASSIGNMENT.items()}
                        | {"enabled": w.enabled} | {k: getattr(w, k) for k in TUNING} for w in workers}}


def _save_rows(bind: Any, user_id: int, route: str, setup: dict[str, Any], tiers: list[Any],
               workers: list[Any], now: datetime) -> None:
    def columns(new: dict[str, Any]) -> dict[str, Any]:
        return {**{column: new.get(key) or None for key, column in ASSIGNMENT.items()},
                "enabled": new.get("enabled", True), **{k: new.get(k) for k in TUNING}}

    for row in tiers:
        new = setup["tiers"].get(row.name) or {}
        bind.execute(sa.update(TIERS).where(TIERS.c.id == row.id).values(litellm_model_name=new.get("model")))
    for row in workers:
        new = setup["workers"].get(row.worker_type)
        if new is None:
            new = {"mode": "FIXED", "enabled": row.enabled}
        bind.execute(sa.update(WORKERS).where(WORKERS.c.id == row.id).values(**columns(new)))
    # Only a worker that took over a stage model; the app adds the others on first use.
    stored = {row.worker_type for row in workers}
    for worker in sorted({w for names in STAGE_WORKERS.values() for w in names} - stored):
        new = setup["workers"].get(worker)
        if new and new.get("primary_model"):
            bind.execute(sa.insert(WORKERS).values(
                user_id=user_id, route=route, worker_type=worker, use_structured_output=True, created_at=now,
                updated_at=now, **columns(new)))


def _save_models(bind: Any, user_id: int, models: list[Any], ids: dict[int, str], setups: list[dict[str, Any]],
                 now: datetime) -> None:
    by_name = {m.litellm_model_name: ids[m.id] for m in models if m.id in ids}
    kept: dict[str, Any] = {}
    # One row per id: a usable one, then the one added from OpenRouter's own list.
    for row in sorted(models, key=lambda m: (m.removed_at is not None, not m.enabled,
                                             not m.litellm_model_name.startswith(PREFIX), m.id)):
        new = ids.get(row.id)
        if new is None or new in kept:
            bind.execute(sa.delete(MODELS).where(MODELS.c.id == row.id))
            continue
        kept[new] = row
        backups = [b for b in dict.fromkeys(
            by_name.get(n) or (openrouter_id(n) if n.startswith(PREFIX) else None) for n in row.fallback_models or [])
            if b and b != new]
        shown = row.display_name or new
        bind.execute(sa.update(MODELS).where(MODELS.c.id == row.id).values(
            litellm_model_name=new, fallback_models=backups or None, source="OPENROUTER",
            display_name=new if shown == row.litellm_model_name else shown,
            model_type=row.model_type if row.model_type in MODEL_TYPES else "CUSTOM"))
    for name in sorted({n for setup in setups for n in setup["models"]} - kept.keys()):
        bind.execute(sa.insert(MODELS).values(
            user_id=user_id, litellm_model_name=name, display_name=name, enabled=True, model_type="CUSTOM",
            source="OPENROUTER", managed=False, present_in_litellm=False, health_status="UNKNOWN",
            created_at=now, updated_at=now))


def _account(bind: Any, user_id: int, connections: set[int], stages: dict[str, str], direct: bool, now: datetime) -> None:
    def rows(table: Any, *where: Any) -> list[Any]:
        return list(bind.execute(sa.select(table).where(table.c.user_id == user_id, *where)))

    versions = sorted(rows(VERSIONS), key=lambda v: v.version_number)
    own = any(v.route == "openrouter" for v in versions)
    route = "openrouter" if own else "litellm"
    models, tiers, workers = rows(MODELS), rows(TIERS, TIERS.c.route == route), rows(WORKERS, WORKERS.c.route == route)
    served = {m.id: served_id(m.litellm_model_name, m._mapping, connections) for m in models}
    ids = {row_id: new for row_id, new in served.items() if new}
    known = {m.litellm_model_name: ids[m.id] for m in models if m.id in ids and m.enabled and m.removed_at is None}

    def converted(snapshot: dict[str, Any] | None) -> dict[str, Any]:
        snapshot = snapshot or {}
        return convert(asked_directly(snapshot) if direct and not own else snapshot, connections, known)

    active = None
    for version in versions:
        if version.route != route:
            continue
        active = converted(version.configuration_snapshot)
        if own:
            bind.execute(sa.update(VERSIONS).where(VERSIONS.c.id == version.id).values(configuration_snapshot=active))
    # A LiteLLM draft nobody applied is dropped: what the workers really used is what carries over.
    draft = (converted(_from_rows(models, tiers, workers)) if own or active is None
             else converted(versions[-1].configuration_snapshot))
    assign_stages(draft, stages)
    add_missing(draft)
    if active is not None and (assign_stages(active, stages) or not own):
        add_missing(active)
        bind.execute(sa.insert(VERSIONS).values(
            user_id=user_id, route=route, version_number=versions[-1].version_number + 1,
            configuration_snapshot=active, changed_by="system", source="MIGRATION", changes=[], created_at=now,
            change_summary="OpenRouter is the only AI provider: workers on other models follow the default model"))
    _save_rows(bind, user_id, route, draft, tiers, workers, now)
    _save_models(bind, user_id, models, ids, [draft, *([active] if active else [])], now)
    for table in (TIERS, WORKERS):
        bind.execute(sa.delete(table).where(table.c.user_id == user_id, table.c.route != route))
    old = VERSIONS.c.route != route if own else VERSIONS.c.version_number <= (versions[-1].version_number
                                                                              if versions else 0)
    bind.execute(sa.delete(VERSIONS).where(VERSIONS.c.user_id == user_id, old))


def _move_data(bind: Any) -> None:
    now = datetime.now(UTC).replace(tzinfo=None)
    keys: dict[int, str] = {}
    connections: dict[int, set[int]] = {}
    for row in bind.execute(sa.select(CONNECTIONS).where(CONNECTIONS.c.preset == "openrouter")
                            .order_by(CONNECTIONS.c.id)):
        connections.setdefault(row.user_id, set()).add(row.id)
        if row.api_key_enc and row.removed_at is None:
            keys.setdefault(row.user_id, row.api_key_enc)
    stages: dict[int, tuple[dict[str, str], bool]] = {}
    for row in list(bind.execute(sa.select(SETTINGS))):
        stages[row.user_id] = _ai_settings(bind, row)
        if keys.get(row.user_id) and not row.openrouter_api_key_enc:
            bind.execute(sa.update(SETTINGS).where(SETTINGS.c.id == row.id)
                         .values(openrouter_api_key_enc=keys[row.user_id]))
    users = {u for table in (MODELS, TIERS, WORKERS, VERSIONS)
             for u in bind.execute(sa.select(table.c.user_id).distinct()).scalars()}
    users |= {user_id for user_id, (chosen, _direct) in stages.items() if chosen}
    for user_id in sorted(u for u in users if u is not None):
        _account(bind, user_id, connections.get(user_id, set()), *stages.get(user_id, ({}, False)), now)
    bind.execute(sa.update(LOGS).where(LOGS.c.fallback_used.is_(True), LOGS.c.routing_cause.is_(None))
                 .values(routing_cause="FALLBACK"))
    # Runtime state kept under the old names and for providers that are gone.
    bind.execute(sa.text("DELETE FROM model_route_states"))
    for prefix in ("MODEL:", "LITELLM", "OPENAI", "ANTHROPIC", "GEMINI", "OLLAMA", "GROQ"):
        bind.execute(sa.delete(COOLDOWNS).where(COOLDOWNS.c.provider.like(f"{prefix}%")))
    bind.execute(sa.text("INSERT INTO ai_config_states (user_id, draft_revision, created_at, updated_at) "
                         "SELECT user_id, draft_revision, created_at, updated_at FROM litellm_connections "
                         "WHERE user_id IS NOT NULL"))


# ───────────── the schema ─────────────

def _in(column: str, values: Sequence[str]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def _owner(table: str) -> sa.Column:
    return sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id', name=f'fk_{table}_user_id', ondelete='CASCADE'),
                     nullable=False)


def _stamps() -> tuple[sa.Column, sa.Column]:
    return (sa.Column('created_at', sa.DateTime(), nullable=False),
            sa.Column('updated_at', sa.DateTime(), nullable=False))


def _checks(model_types: Sequence[str], modes: Sequence[str]) -> None:
    for table, name, column, values in (('ai_models', 'ck_ai_models_model_type', 'model_type', model_types),
                                        ('worker_model_configs', 'ck_worker_model_configs_model_mode', 'model_mode',
                                         modes)):
        with op.batch_alter_table(table) as batch:
            batch.drop_constraint(name, type_='check')
            batch.create_check_constraint(name, _in(column, values))


DROPPED_MODEL_COLUMNS = ('connection_id', 'upstream_model', 'provider', 'underlying_model', 'router_models', 'managed',
                         'deployment_params', 'present_in_litellm')
DROPPED_LOG_COLUMNS = ('connection_id', 'litellm_call_id', 'model_group', 'routing_tier', 'fallback_used',
                       'generation_ms', 'gateway_overhead_ms')
DROPPED_KEYS = ('openai_api_key_enc', 'anthropic_api_key_enc', 'gemini_api_key_enc')
NAMED = (('ai_models', 'uq_ai_models_user_name', ['user_id', 'model_name'], ['user_id', 'litellm_model_name'], False),
         ('model_tiers', 'uq_model_tiers_user_name', ['user_id', 'name'], ['user_id', 'route', 'name'], True))


def upgrade() -> None:
    op.create_table('ai_config_states', sa.Column('id', sa.Integer(), primary_key=True), _owner('ai_config_states'),
                    sa.Column('draft_revision', sa.Integer(), nullable=False, server_default='0'), *_stamps())
    op.create_index('ix_ai_config_states_user_id', 'ai_config_states', ['user_id'], unique=True)
    # Renaming may pass through two rows with one name, so the unique rule returns afterwards.
    with op.batch_alter_table('ai_models') as batch:
        batch.drop_constraint('uq_ai_models_user_name', type_='unique')
    _move_data(op.get_bind())

    with op.batch_alter_table('ai_models') as batch:
        batch.drop_constraint('fk_ai_models_connection_id', type_='foreignkey')
        for column in DROPPED_MODEL_COLUMNS:
            batch.drop_column(column)
        batch.alter_column('litellm_model_name', new_column_name='model_name', existing_type=sa.String(200),
                           existing_nullable=False)
    with op.batch_alter_table('model_tiers') as batch:
        batch.drop_constraint('uq_model_tiers_user_name', type_='unique')
        batch.drop_column('route')
        batch.alter_column('litellm_model_name', new_column_name='model_name', existing_type=sa.String(200),
                           existing_nullable=True)
    for table, name, columns, _old, _routed in NAMED:
        with op.batch_alter_table(table) as batch:
            batch.create_unique_constraint(name, columns)
    with op.batch_alter_table('worker_model_configs') as batch:
        batch.drop_constraint('uq_worker_model_configs_user_worker', type_='unique')
        batch.drop_column('route')
        batch.create_unique_constraint('uq_worker_model_configs_user_worker', ['user_id', 'worker_type'])
    with op.batch_alter_table('ai_config_versions') as batch:
        batch.drop_column('route')
        batch.drop_column('sync_result')
    with op.batch_alter_table('ai_config_audit') as batch:
        batch.drop_column('sync_result')
    _checks(MODEL_TYPES, MODES)
    with op.batch_alter_table('app_settings') as batch:
        for column in DROPPED_KEYS:
            batch.drop_column(column)
    op.drop_index('ix_llm_request_logs_litellm_call_id', table_name='llm_request_logs')
    with op.batch_alter_table('llm_request_logs') as batch:
        for column in DROPPED_LOG_COLUMNS:
            batch.drop_column(column)
        batch.add_column(sa.Column('generation_id', sa.String(80), nullable=True))
    op.create_index('ix_llm_request_logs_generation_id', 'llm_request_logs', ['generation_id'])
    for table in ('ai_connections', 'litellm_connections', 'ai_routing_configs', 'provider_rate_windows'):
        op.drop_table(table)


def downgrade() -> None:
    for table in ('worker_model_configs', 'model_tiers', 'ai_config_versions', 'ai_models', 'model_route_states'):
        op.execute(f"DELETE FROM {table}")
    statuses = _in('status', ('UNKNOWN', 'CONNECTED', 'DISCONNECTED', 'AUTH_FAILED', 'UNAVAILABLE'))
    op.create_table(
        'litellm_connections', sa.Column('id', sa.Integer(), primary_key=True), _owner('litellm_connections'),
        sa.Column('base_url', sa.String(500), nullable=True), sa.Column('api_key_enc', sa.Text(), nullable=True),
        sa.Column('sync_mode', sa.String(20), nullable=False, server_default='disabled'),
        sa.Column('status', sa.String(20), nullable=False, server_default='UNKNOWN'),
        sa.Column('litellm_version', sa.String(40), nullable=True),
        sa.Column('last_checked_at', sa.DateTime(), nullable=True),
        sa.Column('last_latency_ms', sa.Integer(), nullable=True), sa.Column('last_error', sa.Text(), nullable=True),
        sa.Column('last_discovery_at', sa.DateTime(), nullable=True),
        sa.Column('sync_status', sa.String(20), nullable=False, server_default='SYNCED'),
        sa.Column('last_sync_at', sa.DateTime(), nullable=True), sa.Column('last_sync_error', sa.Text(), nullable=True),
        sa.Column('applying_since', sa.DateTime(), nullable=True),
        sa.Column('draft_revision', sa.Integer(), nullable=False, server_default='0'), *_stamps(),
        sa.CheckConstraint(statuses, name='ck_litellm_connections_status'),
        sa.CheckConstraint(_in('sync_mode', ('disabled', 'admin_api', 'config_file')),
                           name='ck_litellm_connections_sync_mode'),
        sa.CheckConstraint(_in('sync_status', ('SYNCED', 'PENDING', 'APPLYING', 'OUT_OF_SYNC', 'FAILED')),
                           name='ck_litellm_connections_sync_status'))
    op.create_index('ix_litellm_connections_user_id', 'litellm_connections', ['user_id'], unique=True)
    op.create_table(
        'ai_connections', sa.Column('id', sa.Integer(), primary_key=True), _owner('ai_connections'),
        sa.Column('name', sa.String(100), nullable=False), sa.Column('preset', sa.String(30), nullable=False),
        sa.Column('base_url', sa.String(500), nullable=True), sa.Column('api_key_enc', sa.Text(), nullable=True),
        sa.Column('status', sa.String(20), nullable=False), sa.Column('last_checked_at', sa.DateTime(), nullable=True),
        sa.Column('last_latency_ms', sa.Integer(), nullable=True), sa.Column('last_error', sa.Text(), nullable=True),
        sa.Column('removed_at', sa.DateTime(), nullable=True), *_stamps(),
        sa.CheckConstraint(statuses, name='ck_ai_connections_status'))
    op.create_index('ix_ai_connections_user_id', 'ai_connections', ['user_id'])
    op.create_index('uq_ai_connections_user_name', 'ai_connections', ['user_id', 'name'], unique=True,
                    postgresql_where=sa.text('removed_at IS NULL'), sqlite_where=sa.text('removed_at IS NULL'))
    op.create_table(
        'ai_routing_configs', sa.Column('id', sa.Integer(), primary_key=True), _owner('ai_routing_configs'),
        sa.Column('auto_router_enabled', sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column('auto_router_model_name', sa.String(200), nullable=True),
        sa.Column('manage_auto_router', sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column('classifier', sa.String(20), nullable=False, server_default='HEURISTIC'),
        sa.Column('classifier_model', sa.String(200), nullable=True),
        sa.Column('classifier_plugin', sa.String(300), nullable=True), sa.Column('tier_models', sa.JSON(), nullable=True),
        sa.Column('default_model', sa.String(200), nullable=True),
        sa.Column('send_metadata', sa.Boolean(), nullable=False, server_default=sa.true()), *_stamps(),
        sa.CheckConstraint(_in('classifier', ('DISABLED', 'HEURISTIC', 'HEURISTIC_V2', 'LLM', 'CUSTOM')),
                           name='ck_ai_routing_configs_classifier'))
    op.create_index('ix_ai_routing_configs_user_id', 'ai_routing_configs', ['user_id'], unique=True)
    op.create_table(
        'provider_rate_windows', sa.Column('id', sa.Integer(), primary_key=True), _owner('provider_rate_windows'),
        sa.Column('provider', sa.String(230), nullable=False), sa.Column('tokens_limit', sa.Integer(), nullable=True),
        sa.Column('tokens_remaining', sa.Integer(), nullable=True),
        sa.Column('tokens_reset_at', sa.DateTime(), nullable=True),
        sa.Column('tokens_reserved', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('requests_limit', sa.Integer(), nullable=True),
        sa.Column('requests_remaining', sa.Integer(), nullable=True),
        sa.Column('requests_reset_at', sa.DateTime(), nullable=True),
        sa.Column('requests_window', sa.String(10), nullable=True),
        sa.Column('observed_at', sa.DateTime(), nullable=False), sa.Column('updated_at', sa.DateTime(), nullable=False),
        sa.UniqueConstraint('user_id', 'provider', name='uq_provider_rate_windows_user_provider'))
    op.create_index('ix_provider_rate_windows_user_id', 'provider_rate_windows', ['user_id'])

    op.drop_index('ix_llm_request_logs_generation_id', table_name='llm_request_logs')
    with op.batch_alter_table('llm_request_logs') as batch:
        batch.drop_column('generation_id')
        for name, kind in (('connection_id', sa.Integer()), ('litellm_call_id', sa.String(64)),
                           ('model_group', sa.String(200)), ('routing_tier', sa.String(30)),
                           ('fallback_used', sa.Boolean()), ('generation_ms', sa.Integer()),
                           ('gateway_overhead_ms', sa.Integer())):
            batch.add_column(sa.Column(name, kind, nullable=True))
    op.create_index('ix_llm_request_logs_litellm_call_id', 'llm_request_logs', ['litellm_call_id'])
    with op.batch_alter_table('app_settings') as batch:
        for column in DROPPED_KEYS:
            batch.add_column(sa.Column(column, sa.Text(), nullable=True))
    _checks((*MODEL_TYPES[:-1], 'AUTO_ROUTER', 'CUSTOM'), (*MODES, 'AUTO_ROUTER'))
    with op.batch_alter_table('ai_config_audit') as batch:
        batch.add_column(sa.Column('sync_result', sa.JSON(), nullable=True))
    with op.batch_alter_table('ai_config_versions') as batch:
        batch.add_column(sa.Column('sync_result', sa.JSON(), nullable=True))
        batch.add_column(sa.Column('route', sa.String(20), nullable=False, server_default='litellm'))
    with op.batch_alter_table('worker_model_configs') as batch:
        batch.drop_constraint('uq_worker_model_configs_user_worker', type_='unique')
        batch.add_column(sa.Column('route', sa.String(20), nullable=False, server_default='litellm'))
        batch.create_unique_constraint('uq_worker_model_configs_user_worker', ['user_id', 'route', 'worker_type'])
    for table, name, _columns, _old, routed in NAMED:
        with op.batch_alter_table(table) as batch:
            batch.drop_constraint(name, type_='unique')
            batch.alter_column('model_name', new_column_name='litellm_model_name', existing_type=sa.String(200),
                               existing_nullable=routed)
            if routed:
                batch.add_column(sa.Column('route', sa.String(20), nullable=False, server_default='litellm'))
    for table, name, _columns, old, _routed in NAMED:
        with op.batch_alter_table(table) as batch:
            batch.create_unique_constraint(name, old)
    with op.batch_alter_table('ai_models') as batch:
        for name, kind in (('connection_id', sa.Integer()), ('upstream_model', sa.String(300)),
                           ('provider', sa.String(60)), ('underlying_model', sa.String(300)),
                           ('router_models', sa.JSON()), ('deployment_params', sa.JSON())):
            batch.add_column(sa.Column(name, kind, nullable=True))
        for name in ('managed', 'present_in_litellm'):
            batch.add_column(sa.Column(name, sa.Boolean(), nullable=False, server_default=sa.false()))
        batch.create_foreign_key('fk_ai_models_connection_id', 'ai_connections', ['connection_id'], ['id'],
                                 ondelete='SET NULL')
    op.drop_table('ai_config_states')
