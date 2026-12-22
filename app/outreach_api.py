"""Recruiter outreach in the web app: the Outreach screen and Settings → Outreach.

The same services as the MCP tools (app.services.outreach), acting as the person (`actor="user"`). Approving a queue
or a follow-up here is the person's own approval. Nothing here contacts LinkedIn.
"""
from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session
from starlette.background import BackgroundTask

from app.auth import get_user_db
from app.models import (
    OutreachCompany,
    OutreachEvent,
    OutreachInvite,
    OutreachMessage,
    OutreachRecruiter,
    OutreachRound,
)
from app.services.outreach import (
    budget,
    config,
    countries,
    events,
    invites,
    messages,
    records,
    sponsors,
    summary,
    tracker_export,
    tracker_import,
)
from app.services.outreach.text import name_key

router = APIRouter(prefix="/api/outreach", tags=["outreach"])
MAX_UPLOAD = tracker_import.MAX_FILE_BYTES


def _refused(exc: Exception) -> HTTPException:
    if isinstance(exc, records.NotFound):
        return HTTPException(404, str(exc))
    code = getattr(exc, "code", "INVALID")
    return HTTPException(409 if code not in ("INVALID",) else 422, {"code": code, "message": str(exc)})


def _guard(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except (records.NotFound, invites.Refused, messages.Refused, events.IllegalMove, ValueError) as exc:
        raise _refused(exc) from exc


# ───────────── overview ─────────────

@router.get("/summary")
def get_summary(country: str | None = None, round_id: int | None = None,
                db: Session = Depends(get_user_db)) -> dict[str, Any]:
    settings = config.load(db)
    return {**_guard(summary.summary, db, round_id, country), "budgets": budget.report(db, settings),
            "countries": [countries.as_dict(c) for c in countries.all_countries(db)],
            "attention": _attention(db), "companies": db.scalar(select(func.count(OutreachCompany.id))) or 0,
            "followup_chars": settings.followup_chars}


def _attention(db: Session) -> dict[str, Any]:
    """What waits for the person: invites to approve (and the newest round that has some), invites that may or may not
    have gone out, and follow-up drafts."""
    waiting = [(round_id, count) for round_id, count in db.execute(
        select(OutreachInvite.round_id, func.count(OutreachInvite.id))
        .where(OutreachInvite.status == "queued", OutreachInvite.approved.is_(False))
        .group_by(OutreachInvite.round_id)).all() if round_id is not None]
    unsure = dict(db.execute(select(OutreachInvite.round_id, func.count(OutreachInvite.id))
                             .where(OutreachInvite.status == "uncertain").group_by(OutreachInvite.round_id)).all())
    by_status = dict(db.execute(select(OutreachMessage.status, func.count(OutreachMessage.id))
                                .where(OutreachMessage.status.in_(("draft", "approved")))
                                .group_by(OutreachMessage.status)).all())
    return {"invites_to_approve": sum(n for _, n in waiting),
            "approve_round_id": max((r for r, _ in waiting), default=None),
            "uncertain_invites": sum(unsure.values()),
            "uncertain_round_id": max((r for r in unsure if r is not None), default=None),
            "drafts": by_status.get("draft", 0), "approved_messages": by_status.get("approved", 0)}


@router.post("/pause/clear")
def clear_pause(db: Session = Depends(get_user_db)) -> dict[str, Any]:
    return {"cleared": budget.clear_pause(db, "user")}


# ───────────── companies ─────────────

@router.get("/companies")
def list_companies(country: str | None = None, q: str | None = None, db: Session = Depends(get_user_db)) -> dict:
    statement = select(OutreachCompany).order_by(OutreachCompany.name)
    if country:
        statement = statement.where(OutreachCompany.country == countries.normalise_code(country))
    if q:
        statement = statement.where(OutreachCompany.name.ilike(f"%{q.strip()[:100]}%"))
    rows = db.scalars(statement.limit(500)).all()
    counts = dict(db.execute(select(OutreachRecruiter.company_id, func.count(OutreachRecruiter.id))
                             .group_by(OutreachRecruiter.company_id)).all())
    return {"companies": [{**records.company_dict(c), "confidence": sponsors.best_confidence(db, c.id),
                           "recruiters": counts.get(c.id, 0)} for c in rows]}


@router.get("/companies/{company_id}")
def get_company(company_id: int, db: Session = Depends(get_user_db)) -> dict:
    company = _guard(records.company_by_id, db, company_id)
    people = db.scalars(select(OutreachRecruiter).where(OutreachRecruiter.company_id == company.id)
                        .order_by(OutreachRecruiter.relevance_score.desc().nullslast(), OutreachRecruiter.id)).all()
    return {**records.company_dict(company), "evidence": sponsors.evidence_dicts(db, company.id),
            "recruiters": [records.recruiter_dict(r, untrusted=False) for r in people]}


# ───────────── recruiters ─────────────

@router.get("/recruiters")
def list_recruiters(stage: str | None = None, company_id: int | None = None, country: str | None = None,
                    q: str | None = None, needs_slug: bool | None = None, limit: int = 100, offset: int = 0,
                    db: Session = Depends(get_user_db)) -> dict:
    statement = select(OutreachRecruiter).outerjoin(OutreachCompany,
                                                    OutreachCompany.id == OutreachRecruiter.company_id)
    if stage:
        statement = statement.where(OutreachRecruiter.stage == events.LABEL_STAGES.get(stage.lower(), stage))
    if company_id is not None:
        statement = statement.where(OutreachRecruiter.company_id == company_id)
    if country:
        statement = statement.where(OutreachCompany.country == countries.normalise_code(country))
    if needs_slug is not None:
        statement = statement.where(OutreachRecruiter.needs_slug.is_(needs_slug))
    if q:
        text = q.strip()[:100]
        statement = statement.where(or_(OutreachRecruiter.name_key.contains(name_key(text)),
                                        OutreachCompany.name.ilike(f"%{text}%")))
    total = db.scalar(select(func.count()).select_from(statement.subquery())) or 0
    rows = db.scalars(statement.order_by(OutreachRecruiter.updated_at.desc(), OutreachRecruiter.id.desc())
                      .limit(max(1, min(limit, 500))).offset(max(0, offset))).all()
    return {"total": total, "recruiters": [records.recruiter_dict(r, untrusted=False) for r in rows]}


class RecruiterChange(BaseModel):
    skip: bool | None = None
    skip_reason: str | None = Field(default=None, max_length=300)
    selected: bool | None = None


@router.patch("/recruiters/{recruiter_id}")
def change_recruiter(recruiter_id: int, change: RecruiterChange, db: Session = Depends(get_user_db)) -> dict:
    from app.services.outreach import selection

    recruiter = _guard(records.recruiter_by_id, db, recruiter_id)
    if change.skip is True:
        events.skip(db, recruiter, change.skip_reason or "Skipped by the person", "user")
    elif change.skip is False:
        events.unskip(db, recruiter, "user")
    db.commit()
    if change.selected is not None:
        _guard(selection.select_recruiters, db, [recruiter.id], change.selected, None, "user")
    return records.recruiter_dict(recruiter, untrusted=False)


@router.get("/recruiters/{recruiter_id}/history")
def recruiter_history(recruiter_id: int, db: Session = Depends(get_user_db)) -> dict:
    recruiter = _guard(records.recruiter_by_id, db, recruiter_id)
    invite_ids = db.scalars(select(OutreachInvite.id).where(OutreachInvite.recruiter_id == recruiter.id)).all()
    message_ids = db.scalars(select(OutreachMessage.id).where(OutreachMessage.recruiter_id == recruiter.id)).all()
    rows = db.scalars(select(OutreachEvent).where(or_(
        (OutreachEvent.entity == "recruiter") & (OutreachEvent.entity_id == recruiter.id),
        (OutreachEvent.entity == "invite") & OutreachEvent.entity_id.in_(invite_ids or [-1]),
        (OutreachEvent.entity == "message") & OutreachEvent.entity_id.in_(message_ids or [-1]),
    )).order_by(OutreachEvent.at, OutreachEvent.id)).all()
    return {"events": [{"entity": e.entity, "entity_id": e.entity_id, "from": e.from_status, "to": e.to_status,
                        "actor": e.actor, "at": e.at.isoformat() + "Z"} for e in rows]}


# ───────────── rounds and invites ─────────────

@router.get("/rounds")
def list_rounds(db: Session = Depends(get_user_db)) -> dict:
    rows = db.scalars(select(OutreachRound).order_by(OutreachRound.id.desc())).all()
    counts: dict[int, dict[str, int]] = {}
    for round_id, status, count in db.execute(select(OutreachInvite.round_id, OutreachInvite.status,
                                                     func.count(OutreachInvite.id))
                                              .group_by(OutreachInvite.round_id, OutreachInvite.status)).all():
        if round_id is not None:
            counts.setdefault(round_id, {})[status] = count
    waiting = dict(db.execute(select(OutreachInvite.round_id, func.count(OutreachInvite.id))
                              .where(OutreachInvite.status == "queued", OutreachInvite.approved.is_(False))
                              .group_by(OutreachInvite.round_id)).all())
    return {"rounds": [{"round_id": r.id, "name": r.name, "countries": r.countries, "role_focus": r.role_focus,
                        "approved_at": r.approved_at.isoformat() + "Z" if r.approved_at else None,
                        "invites": counts.get(r.id, {}), "to_approve": waiting.get(r.id, 0)} for r in rows]}


@router.get("/rounds/{round_id}/invites")
def round_invites(round_id: int, db: Session = Depends(get_user_db)) -> dict:
    round_ = _guard(invites.round_by_id, db, round_id)
    rows = db.scalars(select(OutreachInvite).where(OutreachInvite.round_id == round_.id)
                      .order_by(OutreachInvite.position, OutreachInvite.id)).all()
    return {"round_id": round_.id, "name": round_.name, "invites": [invites.invite_dict(i) for i in rows]}


@router.post("/rounds/{round_id}/approve")
def approve_round(round_id: int, db: Session = Depends(get_user_db)) -> dict:
    return _guard(invites.approve_queue, db, round_id, "user")


class Ids(BaseModel):
    ids: list[int] = Field(min_length=1, max_length=200)


@router.post("/invites/cancel")
def cancel_invites(body: Ids, db: Session = Depends(get_user_db)) -> dict:
    return _guard(invites.cancel, db, body.ids, "user")


class Resolve(BaseModel):
    was_sent: bool


@router.post("/invites/{invite_id}/resolve")
def resolve_invite(invite_id: int, body: Resolve, db: Session = Depends(get_user_db)) -> dict:
    return _guard(invites.resolve_uncertain, db, invite_id, body.was_sent, "user")


# ───────────── messages ─────────────

@router.get("/messages")
def list_messages(status: str | None = None, db: Session = Depends(get_user_db)) -> dict:
    statement = select(OutreachMessage).order_by(OutreachMessage.updated_at.desc())
    if status:
        statement = statement.where(OutreachMessage.status == status)
    rows = db.scalars(statement.limit(300)).all()
    return {"messages": [{**messages.message_dict(m), "full_name": m.recruiter.full_name,
                          "company": m.recruiter.company.name if m.recruiter.company else None} for m in rows]}


@router.post("/messages/approve")
def approve_messages(body: Ids, db: Session = Depends(get_user_db)) -> dict:
    return _guard(messages.approve, db, body.ids, "user")


@router.post("/messages/{message_id}/skip")
def skip_message(message_id: int, db: Session = Depends(get_user_db)) -> dict:
    return _guard(messages.skip, db, message_id, "user")


class DraftEdit(BaseModel):
    body: str = Field(min_length=1, max_length=5000)
    job_ids: list[int] = Field(default_factory=list, max_length=5)


@router.put("/messages/{message_id}")
def edit_message(message_id: int, edit: DraftEdit, db: Session = Depends(get_user_db)) -> dict:
    message = db.get(OutreachMessage, message_id)
    if message is None:
        raise HTTPException(404, "Message not found")
    result = _guard(messages.save_draft, db, message.recruiter_id, edit.body, edit.job_ids, "user")
    if not result.get("ok"):
        raise HTTPException(422, result)
    return result


# ───────────── tracker import / export ─────────────

@router.post("/import")
async def import_tracker(file: UploadFile = File(...), dry_run: bool = Form(True),
                         db: Session = Depends(get_user_db)) -> dict:
    content = await file.read(MAX_UPLOAD + 1)
    if len(content) > MAX_UPLOAD:
        raise HTTPException(413, "The workbook is larger than 20 MB")
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "tracker.xlsx"
        path.write_bytes(content)
        try:
            return tracker_import.run(db, str(path), dry_run)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except Exception as exc:  # a corrupt or non-xlsx upload
            raise HTTPException(422, "The file could not be read as an .xlsx workbook") from exc


@router.get("/export")
def export_tracker(db: Session = Depends(get_user_db)) -> FileResponse:
    folder = tempfile.mkdtemp(prefix="outreach-export-")
    path = Path(folder) / "Recruiter_Outreach_Tracker.xlsx"
    tracker_export.run(db, str(path))

    def cleanup() -> None:
        path.unlink(missing_ok=True)
        Path(folder).rmdir()

    return FileResponse(path, filename=path.name, background=BackgroundTask(cleanup),
                        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


# ───────────── settings ─────────────

@router.get("/settings")
def get_outreach_settings(db: Session = Depends(get_user_db)) -> dict:
    settings = config.load(db)
    return {"caps": settings.caps, "default_caps": config.DEFAULT_CAPS, "timezone": settings.timezone,
            "note_template": settings.note_template, "default_note_template": config.DEFAULT_NOTE_TEMPLATE,
            "note": settings.note, "followup_chars": settings.followup_chars,
            "selection": {**{k: list(v) if isinstance(v, tuple) else v for k, v in settings.selection.__dict__.items()}},
            "apify_search": settings.apify_search, "apify_available": config.apify_available(),
            "countries": [countries.as_dict(c) for c in countries.all_countries(db)]}


@router.put("/settings")
def put_outreach_settings(changes: dict[str, Any], db: Session = Depends(get_user_db)) -> dict:
    _guard(config.save, db, changes)
    return get_outreach_settings(db)


class CountryIn(BaseModel):
    code: str = Field(min_length=2, max_length=20)
    name: str = Field(default="", max_length=80)
    visa_label: str = Field(default="", max_length=120)
    visa_short: str = Field(default="", max_length=60)
    linkedin_geo_urn: str | None = Field(default=None, max_length=40)
    sponsor_source: str = Field(default="", max_length=300)


@router.put("/countries")
def put_country(country: CountryIn, db: Session = Depends(get_user_db)) -> dict:
    return countries.as_dict(_guard(countries.upsert, db, country.model_dump()))
