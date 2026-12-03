"""The only place an outreach status changes. Every change is checked against the allowed moves and written to
outreach_events, so history is never lost. `detail` holds codes and ids, never message text."""
from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import (
    OUTREACH_ACTORS,
    OutreachCompany,
    OutreachEvent,
    OutreachInvite,
    OutreachMessage,
    OutreachRecruiter,
    now,
)

STAGE_ORDER = {"not_contacted": 0, "invited": 1, "accepted": 2, "messaged": 3, "replied": 4}
STAGE_LABELS = {"not_contacted": "Not contacted", "invited": "Invited", "accepted": "Accepted",
                "messaged": "Messaged", "replied": "Replied", "skip": "Skip"}
LABEL_STAGES = {label.lower(): stage for stage, label in STAGE_LABELS.items()}

# Allowed moves per entity. A move to the same status is a no-op and writes nothing.
INVITE_MOVES = {
    "queued": {"in_progress", "cancelled", "skipped_already_pending"},
    "in_progress": {"sent", "skipped_email_required", "skipped_already_pending", "skipped_name_mismatch", "failed",
                    "limit_hit", "uncertain", "queued", "cancelled"},
    "uncertain": {"sent", "failed"},  # only a person resolves an uncertain invite
    "limit_hit": {"queued", "cancelled"},
    "failed": {"queued", "cancelled"},
    "sent": set(), "cancelled": set(), "skipped_email_required": set(), "skipped_already_pending": set(),
    "skipped_name_mismatch": set(),
}
MESSAGE_MOVES = {"draft": {"approved", "skipped"}, "approved": {"sent", "skipped", "draft"}, "sent": set(),
                 "skipped": {"draft"}, "received": set()}
COMPANY_MOVES = {"candidate": {"active", "dropped"}, "active": {"dropped", "candidate"}, "dropped": {"candidate",
                                                                                                   "active"}}


class IllegalMove(ValueError):
    def __init__(self, entity: str, from_status: str | None, to_status: str):
        super().__init__(f"A {entity} cannot move from {from_status} to {to_status}")
        self.code = "ILLEGAL_MOVE"


def record(db: Session, entity: str, entity_id: int, from_status: str | None, to_status: str, actor: str,
           detail: dict[str, Any] | None = None) -> None:
    if actor not in OUTREACH_ACTORS:
        raise ValueError(f"Unknown actor {actor}")
    db.add(OutreachEvent(entity=entity, entity_id=entity_id, from_status=from_status, to_status=to_status,
                         actor=actor, at=now(), detail=detail or {}))


def _move(db: Session, entity: str, obj: Any, attribute: str, to: str, moves: dict[str, set[str]] | None, actor: str,
          detail: dict[str, Any] | None) -> bool:
    current = getattr(obj, attribute)
    if current == to:
        return False
    if moves is not None and to not in moves.get(current, set()):
        raise IllegalMove(entity, current, to)
    setattr(obj, attribute, to)
    if obj.id is None:
        db.flush()
    record(db, entity, obj.id, current, to, actor, detail)
    return True


def invite(db: Session, row: OutreachInvite, to: str, actor: str, detail: dict[str, Any] | None = None) -> bool:
    return _move(db, "invite", row, "status", to, INVITE_MOVES, actor, detail)


def message(db: Session, row: OutreachMessage, to: str, actor: str, detail: dict[str, Any] | None = None) -> bool:
    return _move(db, "message", row, "status", to, MESSAGE_MOVES, actor, detail)


def company(db: Session, row: OutreachCompany, to: str, actor: str, detail: dict[str, Any] | None = None) -> bool:
    return _move(db, "company", row, "status", to, COMPANY_MOVES, actor, detail)


def advance(db: Session, recruiter: OutreachRecruiter, to: str, actor: str,
            detail: dict[str, Any] | None = None) -> bool:
    """Move a recruiter forward along Not contacted → … → Replied; never backwards. Skip is set with skip()."""
    current = recruiter.stage
    if current == "skip" or STAGE_ORDER.get(to, -1) <= STAGE_ORDER.get(current, -1):
        return False
    return _move(db, "recruiter", recruiter, "stage", to, None, actor, detail)


def skip(db: Session, recruiter: OutreachRecruiter, reason: str, actor: str) -> bool:
    """Mark a recruiter Skip and cancel every invite to them that has not reached the click: a queued one, or a
    leased one whose target was not yet confirmed. A confirmed one may already be sent, so it is left to finish."""
    recruiter.skip_reason = reason[:300] if reason else recruiter.skip_reason
    recruiter.selected = False
    pending = db.scalars(select(OutreachInvite).where(
        OutreachInvite.recruiter_id == recruiter.id, OutreachInvite.status.in_(("queued", "in_progress")))).all()
    for row in pending:
        if row.status == "queued" or row.target_confirmed_at is None:
            row.lease_token = None
            invite(db, row, "cancelled", actor, {"code": "recruiter_skipped"})
    return _move(db, "recruiter", recruiter, "stage", "skip", None, actor, {"reason_length": len(reason or "")})


def unskip(db: Session, recruiter: OutreachRecruiter, actor: str) -> bool:
    if recruiter.stage != "skip":
        return False
    recruiter.skip_reason = None
    return _move(db, "recruiter", recruiter, "stage", "not_contacted", None, actor, None)


def most_advanced(a: str, b: str) -> str:
    if "skip" in (a, b):
        return "skip"
    return a if STAGE_ORDER.get(a, 0) >= STAGE_ORDER.get(b, 0) else b
