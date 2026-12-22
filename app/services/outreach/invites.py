"""Connection invites: rounds, the send queue, the lease Claude sends under, and acceptances.

The flow for one invite:
1. outreach_queue_invites puts recruiters in a round's queue (refusing anyone already contacted);
2. the person approves the round's queue (outreach_approve_invite_queue): nothing unapproved is ever handed out;
3. outreach_next_invite hands Claude one invite under a lease, or `stop` once a cap or a pause is reached;
4. Claude opens the invite dialog and calls outreach_confirm_invite_target with the name it shows and whether it asks
   for an email: Job Hunt OS answers `go`, or records the skip itself;
5. Claude sends and records the result. A lease that runs out with no result becomes `uncertain` and is never handed
   out again, because the click may have happened.
"""
from __future__ import annotations

import secrets
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import OutreachInvite, OutreachRecruiter, OutreachRound, now
from app.services.outreach import budget, config, events, messages, notes, records
from app.services.outreach.config import ACCEPTANCE_CHECK_DAYS
from app.services.outreach.text import contains_first_name, normalise_slug, plain
from app.settings import get_settings

RESULT_STATUSES = ("sent", "failed", "limit_hit", "skipped_email_required", "skipped_already_pending",
                   "skipped_name_mismatch")


class Refused(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


# ───────────── rounds ─────────────

def create_round(db: Session, name: str, countries_: list[str] | None = None, role_focus: str = "",
                 actor: str = "claude") -> tuple[OutreachRound, bool]:
    from app.services.outreach.countries import normalise_code

    clean = plain(name, 160)
    if not clean:
        raise ValueError("A round needs a name")
    existing = db.scalar(select(OutreachRound).where(OutreachRound.name == clean))
    if existing is not None:
        return existing, False
    round_ = OutreachRound(name=clean, countries=[normalise_code(c) for c in countries_ or []],
                           role_focus=plain(role_focus, 300), summary="")
    db.add(round_)
    db.flush()
    events.record(db, "round", round_.id, None, "created", actor)
    db.commit()
    return round_, True


def round_by_id(db: Session, round_id: int) -> OutreachRound:
    round_ = db.get(OutreachRound, int(round_id))
    if round_ is None:
        raise records.NotFound(f"Outreach round {round_id} was not found")
    return round_


# ───────────── queue ─────────────

def _refusal(db: Session, recruiter: OutreachRecruiter) -> str | None:
    if recruiter.stage == "skip":
        return "MARKED_SKIP"
    if recruiter.stage != "not_contacted":
        return "ALREADY_CONTACTED"
    if recruiter.connection_degree == "1st":
        return "ALREADY_CONNECTED"
    if not recruiter.linkedin_slug:
        return "NEEDS_SLUG"
    if records.has_live_invite(db, recruiter.id):
        return "ALREADY_INVITED"
    if recruiter.company_id is None:
        return "NO_COMPANY"
    return None


def _interleave(recruiters: list[OutreachRecruiter]) -> list[OutreachRecruiter]:
    """Most relevant first, spread across companies: one per company per pass."""
    by_company: dict[int | None, list[OutreachRecruiter]] = {}
    for r in sorted(recruiters, key=lambda r: (-(r.relevance_score or 0), r.id)):
        by_company.setdefault(r.company_id, []).append(r)
    order = sorted(by_company.values(), key=lambda group: (-(group[0].relevance_score or 0), group[0].id))
    result: list[OutreachRecruiter] = []
    while any(order):
        for group in order:
            if group:
                result.append(group.pop(0))
    return result


def queue(db: Session, round_id: int, recruiter_ids: list[int], with_notes: bool = False,
          actor: str = "claude") -> dict:
    round_ = round_by_id(db, round_id)
    settings = config.load(db)
    accepted: list[OutreachRecruiter] = []
    refused = []
    for recruiter_id in records.ids(recruiter_ids, "recruiter_id", 200):
        recruiter = db.get(OutreachRecruiter, recruiter_id)
        if recruiter is None:
            refused.append({"recruiter_id": recruiter_id, "code": "NOT_FOUND"})
            continue
        code = _refusal(db, recruiter)
        if code:
            refused.append({"recruiter_id": recruiter_id, "code": code})
        else:
            accepted.append(recruiter)
    last = db.scalar(select(OutreachInvite.position).where(OutreachInvite.round_id == round_.id)
                     .order_by(OutreachInvite.position.desc()).limit(1)) or 0
    note_budget = notes.notes_left(db, settings) if with_notes else 0
    queued = []
    for offset, recruiter in enumerate(_interleave(accepted), start=1):
        note = None
        if with_notes and note_budget > 0:
            drafted = notes.draft(db, recruiter.id)
            note = drafted["note"]
            if note:
                note_budget -= 1
        invite = OutreachInvite(recruiter_id=recruiter.id, round_id=round_.id, position=last + offset,
                                note_text=note, with_note=bool(note), approved=False, status="queued")
        try:
            with db.begin_nested():
                db.add(invite)
                db.flush()
        except IntegrityError:
            refused.append({"recruiter_id": recruiter.id, "code": "ALREADY_INVITED"})
            continue
        events.record(db, "invite", invite.id, None, "queued", actor, {"round_id": round_.id,
                                                                        "with_note": invite.with_note})
        queued.append(invite)
    round_.approved_at = None if queued else round_.approved_at
    db.commit()
    left = budget.remaining(db, settings)
    fits = min(left["invites_day"], left["invites_week"])
    waiting = db.scalars(select(OutreachInvite).where(OutreachInvite.round_id == round_.id,
                                                      OutreachInvite.status == "queued")
                         .order_by(OutreachInvite.position)).all()
    return {"round_id": round_.id, "queued": len(queued), "refused": refused,
            "fits_now": [invite_dict(i) for i in waiting[:fits]],
            "waits": [invite_dict(i) for i in waiting[fits:]],
            "invites_left_today": left["invites_day"], "invites_left_this_week": left["invites_week"],
            "approval_needed": True,
            "next": "Show the person this queue and ask them to approve it; only then call "
                    "outreach_approve_invite_queue."}


def approve_queue(db: Session, round_id: int, actor: str = "user") -> dict:
    round_ = round_by_id(db, round_id)
    rows = db.scalars(select(OutreachInvite).where(OutreachInvite.round_id == round_.id,
                                                   OutreachInvite.status == "queued",
                                                   OutreachInvite.approved.is_(False))).all()
    for invite in rows:
        invite.approved = True
        events.record(db, "invite", invite.id, "queued", "approved", actor, {"round_id": round_.id})
    round_.approved_at = now()
    db.commit()
    return {"round_id": round_.id, "approved": len(rows)}


def cancel(db: Session, invite_ids: list[int], actor: str = "user") -> dict:
    results = []
    for invite_id in records.ids(invite_ids, "invite_id"):
        invite = db.get(OutreachInvite, invite_id)
        if invite is None:
            results.append({"invite_id": invite_id, "status": "NOT_FOUND"})
            continue
        try:
            events.invite(db, invite, "cancelled", actor)
            results.append({"invite_id": invite_id, "status": "cancelled"})
        except events.IllegalMove:
            results.append({"invite_id": invite_id, "status": "NOT_CANCELLABLE", "current": invite.status})
    db.commit()
    return {"results": results}


# ───────────── sending ─────────────

def expire_leases(db: Session, at: datetime | None = None) -> int:
    moment = at or now()
    rows = db.scalars(select(OutreachInvite).where(OutreachInvite.status == "in_progress",
                                                   OutreachInvite.lease_expires_at < moment)).all()
    for invite in rows:
        events.invite(db, invite, "uncertain", "scheduler", {"code": "LEASE_RAN_OUT"})
        invite.error = "The lease ran out with no result; the invite may have been sent. Check LinkedIn."
    if rows:
        db.commit()
    return len(rows)


def _stop(reason: str, message: str, **extra) -> dict:
    return {"stop": True, "reason": reason, "message": message, **extra}


def next_invite(db: Session, round_id: int, actor: str = "claude") -> dict:
    round_ = round_by_id(db, round_id)
    expire_leases(db)
    settings = config.load(db)
    pause = budget.active_pause(db)
    if pause is not None:
        return _stop("PAUSED", "LinkedIn reported a limit; every invite queue is paused. Tell the person.",
                     paused=budget.pause_dict(pause))
    left = budget.remaining(db, settings)
    leased = len(db.scalars(select(OutreachInvite.id).where(OutreachInvite.status == "in_progress")).all())
    if left["invites_day"] - leased <= 0:
        return _stop("DAILY_CAP", f"The daily cap of {settings.caps['invites_day']} invites is reached.")
    if left["invites_week"] - leased <= 0:
        return _stop("WEEKLY_CAP", f"The weekly cap of {settings.caps['invites_week']} invites is reached.")
    statement = (select(OutreachInvite).where(OutreachInvite.round_id == round_.id, OutreachInvite.status == "queued",
                                              OutreachInvite.approved.is_(True))
                 .order_by(OutreachInvite.position, OutreachInvite.id).limit(1))
    if db.get_bind().dialect.name == "postgresql":
        statement = statement.with_for_update(skip_locked=True)
    invite = db.scalar(statement)
    while invite is not None and (reason := _ineligible(invite.recruiter)):
        events.invite(db, invite, "cancelled", "scheduler", {"code": reason})  # skipped or connected since queueing
        db.flush()  # sessions here do not autoflush: without this the same invite comes back
        invite = db.scalar(statement)
    if invite is None:
        unapproved = db.scalar(select(OutreachInvite.id).where(
            OutreachInvite.round_id == round_.id, OutreachInvite.status == "queued",
            OutreachInvite.approved.is_(False)).limit(1))
        if unapproved:
            return _stop("NOT_APPROVED", "This round's queue is waiting for the person's approval.")
        return _stop("QUEUE_EMPTY", "Nothing is left to send in this round.")
    if invite.with_note and budget.remaining(db, settings)["notes_month"] <= 0:
        invite.with_note, invite.note_text = False, None  # the note allowance ran out: send without a note
    invite.lease_token = secrets.token_hex(24)
    invite.lease_expires_at = now() + timedelta(minutes=get_settings().outreach_invite_lease_minutes)
    events.invite(db, invite, "in_progress", actor)
    db.commit()
    recruiter = invite.recruiter
    return {"stop": False, "invite_id": invite.id, "lease_token": invite.lease_token,
            "lease_expires_at": invite.lease_expires_at.isoformat() + "Z", "recruiter_id": recruiter.id,
            "linkedin_slug": recruiter.linkedin_slug, "profile_url": recruiter.profile_url,
            "expected_name": recruiter.full_name, "expected_first_name": recruiter.first_name,
            "company": recruiter.company.name if recruiter.company else None,
            "note": invite.note_text, "with_note": invite.with_note,
            "invites_left_today": left["invites_day"] - leased - 1,
            "next": "Open the profile, open the Connect dialog, then call outreach_confirm_invite_target before "
                    "clicking Send."}


def _ineligible(recruiter: OutreachRecruiter) -> str | None:
    """Why a recruiter may no longer be sent an invite, decided again right before each send."""
    if recruiter.stage == "skip":
        return "recruiter_skipped"
    if recruiter.connection_degree == "1st":
        return "already_connected"
    return None


def _leased(db: Session, invite_id: int, lease_token: str) -> OutreachInvite:
    invite = db.get(OutreachInvite, int(invite_id))
    if invite is None:
        raise records.NotFound(f"Outreach invite {invite_id} was not found")
    if not lease_token or not invite.lease_token or not secrets.compare_digest(str(lease_token), invite.lease_token):
        raise Refused("LEASE_MISMATCH", "This invite is not leased with that token; call outreach_next_invite")
    return invite


def confirm_target(db: Session, invite_id: int, lease_token: str, observed_name: str, asks_for_email: bool,
                   already_pending: bool = False, actor: str = "claude") -> dict:
    """Checked before the click: is this the right person, and does LinkedIn want their email? Job Hunt OS decides."""
    invite = _leased(db, invite_id, lease_token)
    if invite.status != "in_progress":
        raise Refused("NOT_IN_PROGRESS", f"This invite is {invite.status}; it cannot be sent now")
    if invite.lease_expires_at and invite.lease_expires_at < now():
        expire_leases(db)
        raise Refused("LEASE_RAN_OUT", "The lease ran out; call outreach_next_invite for a fresh one")
    recruiter = invite.recruiter
    decision, status = "go", None
    if reason := _ineligible(recruiter):
        events.invite(db, invite, "cancelled", actor, {"code": reason})
        invite.lease_token = None
        db.commit()
        return {"invite_id": invite.id, "decision": "skip", "status": "cancelled", "reason": reason,
                "message": "Do not send: this recruiter is no longer eligible. Move on to outreach_next_invite."}
    if already_pending:
        decision, status = "skip", "skipped_already_pending"
    elif asks_for_email:
        decision, status = "skip", "skipped_email_required"
    elif not contains_first_name(observed_name, recruiter.first_name):
        decision, status = "skip", "skipped_name_mismatch"
    if status:
        events.invite(db, invite, status, actor, {"code": status})
        invite.lease_token = None
        if status == "skipped_already_pending":
            events.advance(db, recruiter, "invited", actor, {"invite_id": invite.id, "code": status})
    else:
        invite.target_confirmed_at = now()
    db.commit()
    return {"invite_id": invite.id, "decision": decision, "status": invite.status,
            "message": "Send it now, then record the result." if decision == "go" else
            "Do not send. The skip is recorded; move on to outreach_next_invite."}


def record_result(db: Session, invite_id: int, lease_token: str, status: str, detail: str | None = None,
                  actor: str = "claude") -> dict:
    if status not in RESULT_STATUSES:
        raise ValueError(f"status must be one of {', '.join(RESULT_STATUSES)}")
    invite = db.get(OutreachInvite, int(invite_id))
    if invite is None:
        raise records.NotFound(f"Outreach invite {invite_id} was not found")
    if invite.status == status:
        return {"invite_id": invite.id, "status": status, "result": "ALREADY_RECORDED"}
    invite = _leased(db, invite_id, lease_token)
    if status == "sent" and invite.target_confirmed_at is None:
        raise Refused("CONFIRM_FIRST", "Call outreach_confirm_invite_target before sending")
    settings = config.load(db)
    recruiter = invite.recruiter
    events.invite(db, invite, status, actor, {"code": status})
    invite.error = plain(detail, 300) or None
    result: dict = {"invite_id": invite.id, "status": status, "result": "RECORDED"}
    if status == "sent":
        invite.sent_at = now()
        invite.lease_token = None
        events.advance(db, recruiter, "invited", actor, {"invite_id": invite.id})
    elif status == "skipped_already_pending":
        invite.lease_token = None
        events.advance(db, recruiter, "invited", actor, {"invite_id": invite.id, "code": status})
    elif status == "limit_hit":
        pause = budget.pause_until_next_week(db, settings, "LinkedIn reported an invitation limit", actor)
        events.invite(db, invite, "queued", actor, {"code": "requeued_after_limit"})
        invite.lease_token, invite.lease_expires_at = None, None
        result.update({"paused": budget.pause_dict(pause),
                       "tell_the_person": "LinkedIn reported a limit. Every invite queue is paused until the "
                                          "next weekly reset."})
    else:
        invite.lease_token = None
    db.commit()
    return result


def resolve_uncertain(db: Session, invite_id: int, was_sent: bool, actor: str = "user") -> dict:
    """Only a person (or Claude, after checking LinkedIn's sent invitations) settles an uncertain invite."""
    invite = db.get(OutreachInvite, int(invite_id))
    if invite is None:
        raise records.NotFound(f"Outreach invite {invite_id} was not found")
    if invite.status != "uncertain":
        raise Refused("NOT_UNCERTAIN", f"This invite is {invite.status}")
    events.invite(db, invite, "sent" if was_sent else "failed", actor, {"code": "resolved"})
    if was_sent:
        invite.sent_at = invite.sent_at or invite.lease_expires_at or now()
        events.advance(db, invite.recruiter, "invited", actor, {"invite_id": invite.id})
    db.commit()
    return {"invite_id": invite.id, "status": invite.status}


# ───────────── acceptances ─────────────

def acceptance_checks(db: Session, limit: int = 100) -> dict:
    cutoff = now() - timedelta(days=ACCEPTANCE_CHECK_DAYS)
    rows = db.execute(select(OutreachInvite, OutreachRecruiter)
                      .join(OutreachRecruiter, OutreachRecruiter.id == OutreachInvite.recruiter_id)
                      .where(OutreachInvite.status == "sent", OutreachInvite.sent_at <= cutoff,
                             OutreachRecruiter.stage == "invited")
                      .order_by(OutreachInvite.sent_at).limit(limit)).all()
    return {"checks": [{"recruiter_id": r.id, "full_name": r.full_name, "linkedin_slug": r.linkedin_slug,
                        "profile_url": r.profile_url, "company": r.company.name if r.company else None,
                        "invited_at": i.sent_at.isoformat() + "Z",
                        "days_since": (now() - i.sent_at).days} for i, r in rows],
            "instructions": "Open LinkedIn's connections list (My Network → Connections), find who is now a 1st-degree "
                            "connection and submit their slugs with outreach_record_acceptances."}


def record_acceptances(db: Session, slugs: list[str], actor: str = "claude") -> dict:
    if not isinstance(slugs, list) or len(slugs) > 200:
        raise ValueError("slugs must be a list of at most 200 LinkedIn slugs")
    results = []
    for raw in slugs:
        slug = normalise_slug(str(raw)) or ""
        recruiter = records.by_slug(db, slug) if slug else None
        if recruiter is None:
            results.append({"slug": raw, "status": "NOT_FOUND"})
            continue
        if recruiter.stage in ("accepted", "messaged", "replied"):
            results.append({"slug": slug, "recruiter_id": recruiter.id, "status": "ALREADY_ACCEPTED"})
            continue
        if recruiter.stage != "invited":
            results.append({"slug": slug, "recruiter_id": recruiter.id, "status": "NOT_INVITED",
                            "stage": recruiter.stage})
            continue
        recruiter.connection_degree = "1st"
        recruiter.accepted_at = now()
        events.advance(db, recruiter, "accepted", actor)
        message = messages.ensure_template_draft(db, recruiter, actor)
        results.append({"slug": slug, "recruiter_id": recruiter.id, "status": "ACCEPTED",
                        "followup_message_id": message.id if message else None})
    db.commit()
    return {"results": results, "accepted": sum(1 for r in results if r["status"] == "ACCEPTED"),
            "next": "Draft each follow-up with outreach_get_followup_context and outreach_save_followup_draft."}


def invite_dict(invite: OutreachInvite) -> dict:
    recruiter = invite.recruiter
    return {"invite_id": invite.id, "round_id": invite.round_id, "position": invite.position,
            "recruiter_id": invite.recruiter_id, "full_name": recruiter.full_name if recruiter else None,
            "company": recruiter.company.name if recruiter and recruiter.company else None,
            "linkedin_slug": recruiter.linkedin_slug if recruiter else None,
            "relevance_score": recruiter.relevance_score if recruiter else None,
            "status": invite.status, "approved": invite.approved, "with_note": invite.with_note,
            "note": invite.note_text, "sent_at": invite.sent_at.isoformat() + "Z" if invite.sent_at else None,
            "error": invite.error}
