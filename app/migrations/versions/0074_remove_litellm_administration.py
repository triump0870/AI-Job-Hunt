"""Move AI configurations off the LiteLLM auto router and managed deployments

Job Hunt OS no longer deploys models or an auto router into LiteLLM. Each affected account gets a new configuration
version (source MIGRATION) in which:

* a worker on the auto router uses the tier it already had; if that tier has no model and the router was in use, it
  uses the router's default model, then its MEDIUM model;
* a tier or assignment that named the router names that same stand-in, and the router leaves every backup list;
* models Job Hunt OS had deployed, and routers people built in LiteLLM themselves, stay as ordinary models.

The saved draft (the configuration tables) changes the same way. Nothing is changed inside LiteLLM, no column is
dropped, and older versions stay as they were written: the app reads them through app.services.ai_snapshot, whose
rules are copied below so this migration never changes when the app does.

Downgrade keeps the new assignments, which the previous release also understands; roll back to an older version in
the app to use the auto router again.

An install that ran this step while it was numbered 0073 (before main took that number) skipped recruiter outreach: its
tables are created first.

Revision ID: 0074
Revises: 0073
Create Date: 2026-12-16 18:00:00
"""
import copy
import importlib.util
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import sqlalchemy as sa
from alembic import op

revision: str = '0074'
down_revision: str | None = '0073'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SCHEMA = 2
ROUTER = "AUTO_ROUTER"


def _routers(snapshot: dict[str, Any]) -> tuple[set[str], str | None]:
    """The router Job Hunt OS was set up to use, while it was in use, and the model that stands in for it.

    A router somebody built in LiteLLM themselves and assigned by name is just a model to this app: it is left alone."""
    models, routing = snapshot.get("models") or {}, snapshot.get("routing") or {}
    name = routing.get("auto_router_model_name")
    if not (routing.get("auto_router_enabled") and name and routing.get("classifier") != "DISABLED"):
        return set(), None
    for candidate in (routing.get("default_model"), (routing.get("tier_models") or {}).get("MEDIUM")):
        if candidate and candidate != name and (models.get(candidate) or {}).get("enabled", True):
            return {name}, candidate
    return {name}, None


def _without_router(config: dict[str, Any], tiers: dict[str, Any], models: dict[str, Any], routers: set[str],
                    rerouted: set[str], stand_in: str | None) -> None:
    """One worker, no longer on the router (`rerouted`: the tiers that named it). Backups and an escalation that would now repeat its model are dropped:
    they were valid behind the router and would be refused beside the model itself."""
    backups = [m for m in (config.get("fallback_model"), *(config.get("secondary_models") or [])) if m]
    policy = config.get("escalation") or {}

    def tier_model(name: str | None) -> str | None:
        tier = tiers.get(name or "") or {}
        model = tier.get("model") if tier.get("enabled", True) else None
        return model if model and (models.get(model) or {}).get("enabled", True) else None

    lost_tier = not policy.get("model") and policy.get("tier") in rerouted
    touched = (config.get("mode") == ROUTER or config.get("primary_model") in routers
               or bool(routers & {*backups, policy.get("model")}) or lost_tier
               or (config.get("mode") != "FIXED" and config.get("tier") in rerouted))
    if not touched:
        return
    if config.get("primary_model") in routers:
        config["primary_model"] = stand_in
    if config.get("mode") == ROUTER:
        config["mode"] = "TIER"
        if tier_model(config.get("tier")) is None and stand_in:
            config["mode"], config["primary_model"] = "FIXED", stand_in
    model = config.get("primary_model") if config.get("mode") == "FIXED" else tier_model(config.get("tier"))
    kept = [m for m in backups if m not in routers and m != model]
    config["fallback_model"], config["secondary_models"] = (kept[0] if kept else None), kept[1:]
    if policy.get("model") in routers:
        policy = {**policy, "model": stand_in} if stand_in else {}
    target = policy.get("model") or tier_model(policy.get("tier"))
    # Escalating to its own model, or through a tier the router left empty, would be refused at the next save.
    nowhere = target == model if target else lost_tier
    config["escalation"] = policy if policy and not nowhere else None


def upgrade_snapshot(snapshot: dict[str, Any] | None) -> dict[str, Any]:
    """The snapshot in the current shape. One already in it (or an empty one) is returned as it is."""
    if not snapshot or (snapshot.get("schema") or 1) >= SCHEMA:
        return snapshot or {}
    out = copy.deepcopy(snapshot)
    routers, stand_in = _routers(out)
    models = out.get("models") or {}
    for entry in models.values():
        if entry.get("model_type") == ROUTER:
            entry["model_type"] = "CUSTOM"
        entry.pop("managed", None)
        entry.pop("deployment_params", None)
        entry["fallback_models"] = [m for m in entry.get("fallback_models") or [] if m not in routers]
    tiers = out.get("tiers") or {}
    rerouted = {name for name, tier in tiers.items() if tier.get("model") in routers}
    for name in rerouted:
        tiers[name]["model"] = stand_in
    workers = out.get("workers") or {}
    for config in workers.values():
        _without_router(config, tiers, models, routers, rerouted, stand_in)
    # The AUTO tier only ever named the router: with nothing in it and nobody on it, it goes too.
    used = {w.get("tier") for w in workers.values()} | {(w.get("escalation") or {}).get("tier")
                                                        for w in workers.values()}
    if "AUTO" in tiers and not tiers["AUTO"].get("model") and "AUTO" not in used:
        del tiers["AUTO"]
    out.update(schema=SCHEMA, models=models, tiers=tiers, workers=workers,
               routing={"send_metadata": (out.get("routing") or {}).get("send_metadata", True)})
    return out


# ───────────── the tables, as of this revision ─────────────

VERSIONS = sa.table("ai_config_versions", *(sa.column(n, t) for n, t in (
    ("id", sa.Integer), ("user_id", sa.Integer), ("version_number", sa.Integer),
    ("configuration_snapshot", sa.JSON), ("changed_by", sa.String), ("source", sa.String),
    ("change_summary", sa.Text), ("changes", sa.JSON), ("created_at", sa.DateTime))))
WORKERS = sa.table("worker_model_configs", *(sa.column(n, t) for n, t in (
    ("id", sa.Integer), ("user_id", sa.Integer), ("worker_type", sa.String), ("model_mode", sa.String),
    ("primary_model", sa.String), ("tier_name", sa.String), ("fallback_model", sa.String),
    ("secondary_models", sa.JSON(none_as_null=True)), ("escalation", sa.JSON(none_as_null=True)))))
TIERS = sa.table("model_tiers", *(sa.column(n, t) for n, t in (
    ("id", sa.Integer), ("user_id", sa.Integer), ("name", sa.String), ("litellm_model_name", sa.String),
    ("enabled", sa.Boolean))))
MODELS = sa.table("ai_models", *(sa.column(n, t) for n, t in (
    ("id", sa.Integer), ("user_id", sa.Integer), ("litellm_model_name", sa.String), ("model_type", sa.String),
    ("enabled", sa.Boolean), ("fallback_models", sa.JSON(none_as_null=True)), ("managed", sa.Boolean),
    ("removed_at", sa.DateTime))))
ROUTING = sa.table("ai_routing_configs", *(sa.column(n, t) for n, t in (
    ("id", sa.Integer), ("user_id", sa.Integer), ("auto_router_enabled", sa.Boolean),
    ("auto_router_model_name", sa.String), ("classifier", sa.String), ("default_model", sa.String),
    ("tier_models", sa.JSON), ("send_metadata", sa.Boolean))))


def _draft(bind: Any, user_id: int) -> None:
    """Apply the same rules to the account's draft rows."""
    def rows(table: Any) -> list[Any]:
        return list(bind.execute(sa.select(table).where(table.c.user_id == user_id)))

    workers, tiers, models = rows(WORKERS), rows(TIERS), rows(MODELS)
    routing = next(iter(rows(ROUTING)), None)
    before = {
        "models": {m.litellm_model_name: {"model_type": m.model_type,
                                          "enabled": m.enabled and m.removed_at is None,
                                          "fallback_models": m.fallback_models} for m in models},
        "tiers": {t.name: {"model": t.litellm_model_name, "enabled": t.enabled} for t in tiers},
        "workers": {w.worker_type: {"mode": w.model_mode, "primary_model": w.primary_model, "tier": w.tier_name,
                                    "fallback_model": w.fallback_model, "secondary_models": w.secondary_models,
                                    "escalation": w.escalation} for w in workers},
        "routing": {} if routing is None else {
            "auto_router_enabled": routing.auto_router_enabled, "classifier": routing.classifier,
            "auto_router_model_name": routing.auto_router_model_name, "default_model": routing.default_model,
            "tier_models": routing.tier_models, "send_metadata": routing.send_metadata}}
    after = upgrade_snapshot({"schema": 1, **before})
    for w in workers:
        new, old = after["workers"][w.worker_type], before["workers"][w.worker_type]
        if new != old:
            bind.execute(sa.update(WORKERS).where(WORKERS.c.id == w.id).values(
                model_mode=new["mode"], primary_model=new["primary_model"], fallback_model=new["fallback_model"],
                secondary_models=new["secondary_models"] or None, escalation=new["escalation"] or None))
    for t in tiers:
        new = after["tiers"].get(t.name)
        if new is None:
            bind.execute(sa.delete(TIERS).where(TIERS.c.id == t.id))
        elif new["model"] != t.litellm_model_name:
            bind.execute(sa.update(TIERS).where(TIERS.c.id == t.id).values(litellm_model_name=new["model"]))
    for m in models:
        new = after["models"][m.litellm_model_name]
        if m.managed or m.model_type != new["model_type"] or (m.fallback_models or []) != new["fallback_models"]:
            bind.execute(sa.update(MODELS).where(MODELS.c.id == m.id).values(
                managed=False, model_type=new["model_type"], fallback_models=new["fallback_models"] or None))
    if routing is not None:
        bind.execute(sa.update(ROUTING).where(ROUTING.c.id == routing.id).values(auto_router_enabled=False))


# Everything the upgrade can change that decides where a request goes. A model's type and `managed` do not.
RECORDED = (("workers", "mode"), ("workers", "primary_model"), ("workers", "fallback_model"),
            ("workers", "secondary_models"), ("workers", "escalation"), ("tiers", "model"),
            ("models", "fallback_models"))


def changes_between(before: dict[str, Any], after: dict[str, Any]) -> list[dict[str, Any]]:
    changes = []
    for part, field in RECORDED:
        for name in sorted(before.get(part) or {}):
            was, now = before[part][name].get(field), ((after.get(part) or {}).get(name) or {}).get(field)
            if (was or None) != (now or None):
                changes.append({"path": f"{part}.{name}.{field}", "label": f"{name} · {field.replace('_', ' ')}",
                                "before": was, "after": now, "kind": "changed"})
    return changes


def upgrade_rows(bind: Any) -> None:
    moment = datetime.now(UTC).replace(tzinfo=None)
    latest = sa.select(VERSIONS.c.user_id, sa.func.max(VERSIONS.c.version_number).label("number")).group_by(
        VERSIONS.c.user_id).subquery()
    active = list(bind.execute(sa.select(VERSIONS).join(latest, sa.and_(
        VERSIONS.c.user_id == latest.c.user_id, VERSIONS.c.version_number == latest.c.number))))
    for user_id in sorted({r[0] for table in (WORKERS, MODELS, ROUTING, TIERS)
                           for r in bind.execute(sa.select(table.c.user_id).distinct())}):
        _draft(bind, user_id)
    for row in active:
        before = row.configuration_snapshot or {}
        after = upgrade_snapshot(before)
        changes = changes_between(before, after)
        if not changes:
            continue
        bind.execute(sa.insert(VERSIONS).values(
            user_id=row.user_id, version_number=row.version_number + 1, configuration_snapshot=after,
            changed_by="system", source="MIGRATION", changes=changes, created_at=moment,
            change_summary="The LiteLLM auto router was removed from workers, tiers and backups"))


def _repair_outreach() -> None:
    if "outreach_rounds" in sa.inspect(op.get_bind()).get_table_names():
        return
    path = Path(__file__).parent / "0073_recruiter_outreach.py"
    spec = importlib.util.spec_from_file_location("_skipped_0073_recruiter_outreach", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.upgrade()


def upgrade() -> None:
    _repair_outreach()
    upgrade_rows(op.get_bind())


def downgrade() -> None:
    """Data only: the assignments written above are valid in the previous release too."""
