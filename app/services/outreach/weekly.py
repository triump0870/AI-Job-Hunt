"""The weekly outreach check: what needs looking at, and follow-up drafts ready for approval. It sends nothing, and
needs no LinkedIn access: Claude (or the person) does the checking in the browser afterwards."""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import OutreachMessage, OutreachRecruiter
from app.services.outreach import budget, config, events, invites, messages


def run(db: Session, actor: str = "scheduler") -> dict:
    expired = invites.expire_leases(db)
    checks = invites.acceptance_checks(db)["checks"]
    drafted = []
    accepted = db.scalars(select(OutreachRecruiter).where(OutreachRecruiter.stage == "accepted")).all()
    for recruiter in accepted:
        has_message = db.scalar(select(OutreachMessage.id).where(
            OutreachMessage.recruiter_id == recruiter.id, OutreachMessage.kind == "followup").limit(1))
        if has_message is None:
            message = messages.ensure_template_draft(db, recruiter, actor)
            if message is not None:
                drafted.append({"message_id": message.id, "recruiter_id": recruiter.id,
                                "full_name": recruiter.full_name})
    waiting = db.scalars(select(OutreachMessage).where(OutreachMessage.kind == "followup",
                                                       OutreachMessage.status == "draft")).all()
    uncertain = db.scalars(select(OutreachRecruiter.id).join_from(
        OutreachRecruiter, invites.OutreachInvite, invites.OutreachInvite.recruiter_id == OutreachRecruiter.id)
        .where(invites.OutreachInvite.status == "uncertain")).all()
    report = budget.report(db, config.load(db))
    events.record(db, "weekly", 0, None, "checked", actor,
                  {"acceptance_checks": len(checks), "drafted": len(drafted), "expired_leases": expired})
    db.commit()
    lines = [f"{len(checks)} invited recruiter(s) are due an acceptance check.",
             f"{len(drafted)} new follow-up draft(s); {len(waiting)} draft(s) wait for approval in total.",
             (f"{report['budgets']['invites_week']['left']} invite(s) left this week; "
              f"{report['budgets']['notes_month']['left']} note(s) left this month.")]
    if uncertain:
        lines.append(f"{len(uncertain)} invite(s) are uncertain (a lease ran out): check LinkedIn's sent invitations.")
    if report["paused"]:
        lines.append(f"Invites are paused until {report['paused']['until']}.")
    return {"sent": 0, "acceptance_checks": checks, "new_drafts": drafted, "drafts_waiting": len(waiting),
            "uncertain_invites": len(uncertain), "budgets": report, "report": " ".join(lines),
            "next": "Show the person this report. Check acceptances in LinkedIn and approve drafts before sending."}
