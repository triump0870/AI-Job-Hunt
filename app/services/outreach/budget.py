"""Budgets that protect the LinkedIn account. Usage is never a stored counter: it is counted from the rows that
record what really happened (sent invites, invites with a note, searches, sent messages) inside the current window.
Windows follow the account's time zone (default IST): days start at midnight, weeks on Monday, months on the 1st."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import OutreachInvite, OutreachMessage, OutreachPause, OutreachSearch, now
from app.services.outreach import events
from app.services.outreach.config import OutreachConfig

# Statuses that used up an invite: LinkedIn may have counted it.
COUNTED_INVITE_STATUSES = ("sent", "uncertain")


@dataclass(frozen=True)
class Windows:
    day: datetime
    week: datetime
    month: datetime
    next_day: datetime
    next_week: datetime
    next_month: datetime


def _utc(local: datetime) -> datetime:
    return local.astimezone(UTC).replace(tzinfo=None)


def windows(config: OutreachConfig, at: datetime | None = None) -> Windows:
    """Window starts and ends as naive UTC, the way every timestamp is stored."""
    tz = config.tz
    local = (at or now()).replace(tzinfo=UTC).astimezone(tz)
    day = local.replace(hour=0, minute=0, second=0, microsecond=0)
    week = day - timedelta(days=day.weekday())
    month = day.replace(day=1)
    next_month = (month + timedelta(days=32)).replace(day=1)
    return Windows(day=_utc(day), week=_utc(week), month=_utc(month), next_day=_utc(day + timedelta(days=1)),
                   next_week=_utc(week + timedelta(days=7)), next_month=_utc(next_month))


def used(db: Session, config: OutreachConfig, at: datetime | None = None) -> dict[str, int]:
    w = windows(config, at)

    # A sent invite counts when it was sent; an uncertain one (its lease ran out, it may have been sent) when its
    # lease ended. It uses up budget without being recorded as sent.
    attempted = func.coalesce(OutreachInvite.sent_at, OutreachInvite.lease_expires_at)

    def invites(since: datetime, notes: bool = False) -> int:
        statement = select(func.count(OutreachInvite.id)).where(
            OutreachInvite.status.in_(COUNTED_INVITE_STATUSES), attempted >= since)
        if notes:
            statement = statement.where(OutreachInvite.with_note.is_(True))
        return db.scalar(statement) or 0

    return {
        "invites_day": invites(w.day),
        "invites_week": invites(w.week),
        "notes_month": invites(w.month, notes=True),
        "searches_month": db.scalar(select(func.count(OutreachSearch.id)).where(
            OutreachSearch.searched_at >= w.month)) or 0,
        "messages_day": db.scalar(select(func.count(OutreachMessage.id)).where(
            OutreachMessage.kind == "followup", OutreachMessage.status == "sent",
            OutreachMessage.sent_at >= w.day)) or 0,
    }


def remaining(db: Session, config: OutreachConfig, at: datetime | None = None) -> dict[str, int]:
    counts = used(db, config, at)
    return {name: max(0, config.caps[name] - counts[name]) for name in config.caps}


def report(db: Session, config: OutreachConfig, at: datetime | None = None) -> dict:
    """Every budget with its cap, use, what is left and when it resets; plus any pause."""
    counts, w = used(db, config, at), windows(config, at)
    resets = {"invites_day": w.next_day, "invites_week": w.next_week, "notes_month": w.next_month,
              "searches_month": w.next_month, "messages_day": w.next_day}
    pause = active_pause(db, at)
    return {
        "budgets": {name: {"cap": config.caps[name], "used": counts[name],
                           "left": max(0, config.caps[name] - counts[name]),
                           "resets_at": resets[name].isoformat() + "Z"} for name in config.caps},
        "timezone": config.timezone,
        "paused": pause_dict(pause),
    }


def active_pause(db: Session, at: datetime | None = None) -> OutreachPause | None:
    moment = at or now()
    return db.scalar(select(OutreachPause).where(OutreachPause.cleared_at.is_(None), OutreachPause.until > moment)
                     .order_by(OutreachPause.until.desc()).limit(1))


def pause_dict(pause: OutreachPause | None) -> dict | None:
    if pause is None:
        return None
    return {"id": pause.id, "until": pause.until.isoformat() + "Z", "reason": pause.reason}


def pause_until_next_week(db: Session, config: OutreachConfig, reason: str, actor: str) -> OutreachPause:
    """LinkedIn reported a limit: every queue waits until the next weekly reset."""
    until = windows(config).next_week
    pause = active_pause(db)
    if pause is not None and pause.until >= until:
        return pause
    pause = OutreachPause(until=until, reason=reason[:300])
    db.add(pause)
    db.flush()
    events.record(db, "pause", pause.id, None, "paused", actor, {"until": until.isoformat()})
    return pause


def clear_pause(db: Session, actor: str = "user") -> bool:
    pause = active_pause(db)
    if pause is None:
        return False
    pause.cleared_at = now()
    events.record(db, "pause", pause.id, "paused", "cleared", actor)
    db.commit()
    return True
