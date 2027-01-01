"""The shape of a stored AI configuration snapshot (AIConfigVersion.configuration_snapshot), and how an older one is
read.

Versions are immutable, so a snapshot keeps what it was written with. `upgrade` leaves out what no longer exists when it
is read: resolution, validation, diffs and roll back only ever see the current shape.
"""
from __future__ import annotations

from typing import Any

SCHEMA = 2
RETIRED_WORKERS = frozenset({"RESUME_MATCHER", "JOB_NORMALIZATION"})  # never sent a request
RETIRED_CONDITIONS = frozenset({"AMBIGUOUS", "FATAL_REQUIREMENT_UNCERTAIN", "MANUAL"})  # nothing ever raised them


def upgrade(snapshot: dict[str, Any] | None) -> dict[str, Any]:
    """The snapshot without workers that no longer exist and escalation conditions that never fired. An escalation
    left with no condition never ran either, so it goes too. The same object when there is nothing to drop."""
    if not snapshot:
        return {}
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
