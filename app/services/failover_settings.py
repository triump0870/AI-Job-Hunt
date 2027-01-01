"""An account's own failover settings (AI Orchestration → Models & routing → Reliability).

Stored in AppSetting.preferences["failover"]. A value the account never set follows the default below, so nothing
changes for an account that never opens the screen. Failover is on by default but only acts on a worker that has a
secondary model (a fallback or `secondary_models`); a worker with none behaves exactly as before.

Every reader here is cheap and never raises: a broken or missing value falls back to the default.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import AppSetting


@dataclass(frozen=True)
class Field:
    name: str
    label: str
    help: str
    kind: str  # "bool" or "int"
    default: Any
    low: int = 0
    high: int = 0


FIELDS: tuple[Field, ...] = (
    Field("enabled", "Automatic failover", "Use a worker's backups when its model is rate limited or failing.", "bool",
          True),
    Field("notify", "Notify me when a model switches", "Browser notification (and in-app message) on every switch.",
          "bool", True),
    Field("rate_limit_rest_minutes", "Rest after a rate limit (minutes)",
          "A model that answers 429 is not used for this long. 0: one minute, doubling each time. A longer time the "
          "provider gives wins, and so does a model's own rest time.", "int", 0, 0, 1440),
    Field("usage_limit_rest_minutes", "Rest after a usage limit (minutes)",
          "For a used-up allowance (a 5-hour or weekly cap) when the provider does not say when it resets.", "int", 300,
          0, 10_080),
)
# When a model counts as failing, and how it comes back (app.services.model_health). Fixed: the same for everyone.
TUNING: dict[str, Any] = {
    "window_minutes": 60,  # older requests are ignored
    "min_samples": 5,  # below this a route is never judged: unknown stays healthy
    "max_failure_pct": 50, "max_rate_limits": 3, "max_schema_failure_pct": 60,  # over the window
    "consecutive_failures": 4,  # failures in a row that rest a model at once
    "cooldown_seconds": 60, "max_cooldown_seconds": 900,  # the first rest, doubling up to the longest
    "recovery_successes": 2,  # answers after a rest before the model is trusted again
}
BY_NAME = {f.name: f for f in FIELDS}
DEFAULTS: dict[str, Any] = {f.name: f.default for f in FIELDS}


class FailoverSettingError(ValueError):
    pass


def _saved(preferences: dict[str, Any] | None) -> dict[str, Any]:
    stored = (preferences or {}).get("failover")
    return stored if isinstance(stored, dict) else {}


def resolve(stored: dict[str, Any] | None) -> dict[str, Any]:
    stored = stored or {}
    out: dict[str, Any] = dict(TUNING)
    for f in FIELDS:
        raw = stored.get(f.name)
        if f.kind == "bool":
            out[f.name] = raw if isinstance(raw, bool) else f.default
        else:
            try:
                out[f.name] = max(f.low, min(f.high, int(raw))) if raw is not None else f.default
            except (TypeError, ValueError):
                out[f.name] = f.default
    return out


def for_user(db: Session, user_id: int) -> dict[str, Any]:
    """The account's failover settings, defaults filled in. Never raises."""
    try:
        prefs = db.scalar(select(AppSetting.preferences).where(AppSetting.user_id == user_id)) or {}
        return resolve(_saved(prefs))
    except Exception:  # noqa: BLE001  a settings read never stops a request
        return resolve({})


def describe(db: Session, user_id: int) -> dict[str, Any]:
    values = for_user(db, user_id)
    return {"values": {f.name: values[f.name] for f in FIELDS},
            "fields": [{"name": f.name, "label": f.label, "help": f.help, "type": f.kind, "min": f.low, "max": f.high,
                        "default": f.default} for f in FIELDS]}


def update(db: Session, user_id: int, changes: dict[str, Any]) -> dict[str, Any]:
    """Save an account's changes. A value equal to the default is stored as "follow the default". Commits."""
    from sqlalchemy.orm.attributes import flag_modified

    from app.services.user_settings import lock_settings_row, settings_for

    clean: dict[str, Any] = {}
    for name, raw in (changes or {}).items():
        f = BY_NAME.get(name)
        if f is None:
            raise FailoverSettingError(f"'{name}' is not a failover setting")
        if f.kind == "bool":
            if not isinstance(raw, bool):
                raise FailoverSettingError(f"{f.label}: on or off")
            value: Any = raw
        else:
            try:
                value = int(raw)
            except (TypeError, ValueError):
                raise FailoverSettingError(f"{f.label}: enter a whole number") from None
            if not f.low <= value <= f.high:
                raise FailoverSettingError(f"{f.label}: between {f.low} and {f.high}")
        clean[name] = None if value == f.default else value
    row = lock_settings_row(db, settings_for(db, user_id))
    prefs = dict(row.preferences or {})
    merged = {k: v for k, v in _saved(prefs).items() if k in BY_NAME} | clean
    prefs["failover"] = {k: v for k, v in merged.items() if v is not None}
    row.preferences = prefs
    flag_modified(row, "preferences")
    db.commit()
    return describe(db, user_id)
