"""The shape of a stored AI configuration snapshot (AIConfigVersion.configuration_snapshot), and how an older one is
read.

Versions are immutable, so a snapshot keeps the shape it was written in. `upgrade` turns any of them into the current
shape when it is read: resolution, validation, diffs and roll back only ever see the current one.

Schema 2 (this one) dropped what Job Hunt OS used to deploy into LiteLLM: the auto router and managed deployments. A
worker on the auto router moves to the tier it already had; only when that tier has no model, and the router really was
in use, it takes the router's own default (then MEDIUM) model. Nothing else is guessed: a worker left without a model
says so on the Models screen.
"""
from __future__ import annotations

import copy
from typing import Any

SCHEMA = 2
ROUTER = "AUTO_ROUTER"
RETIRED_WORKERS = frozenset({"RESUME_MATCHER", "JOB_NORMALIZATION"})  # never sent a request
RETIRED_CONDITIONS = frozenset({"AMBIGUOUS", "FATAL_REQUIREMENT_UNCERTAIN", "MANUAL"})  # nothing ever raised them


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


def _without_retired(snapshot: dict[str, Any]) -> dict[str, Any]:
    """The snapshot without workers that no longer exist and escalation conditions that never fired. An escalation
    left with no condition never ran either, so it goes too. The same object when there is nothing to drop."""
    workers = snapshot.get("workers") or {}
    kept = {}
    for name, config in workers.items():
        if name in RETIRED_WORKERS:
            continue
        policy = config.get("escalation") or {}
        conditions = [c for c in policy.get("conditions") or [] if c not in RETIRED_CONDITIONS]
        if conditions != list(policy.get("conditions") or []):
            config = {**config, "escalation": {**policy, "conditions": conditions} if conditions else None}
        kept[name] = config
    return snapshot if kept == workers else {**snapshot, "workers": kept}


def upgrade(snapshot: dict[str, Any] | None) -> dict[str, Any]:
    """The snapshot in the current shape. One already in it (or an empty one) is returned as it is."""
    if not snapshot:
        return {}
    snapshot = _without_retired(snapshot)
    if (snapshot.get("schema") or 1) >= SCHEMA:
        return snapshot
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
