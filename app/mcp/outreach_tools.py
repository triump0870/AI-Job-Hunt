"""Recruiter outreach operations Claude Desktop may call (`outreach_*`).

Claude does every LinkedIn action in the person's own browser and records each result here; no handler calls
LinkedIn, a model, or sends anything. Each handler calls app.services.outreach and returns JSON with stable ids.
Write handlers are idempotent: the same input twice does not create a second row. Refusals come back as
{"ok": false, "code", "error"} so Claude can correct the one call.
"""
from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from functools import wraps
from typing import Any

from sqlalchemy.orm import Session

from app.prompts.mcp_outreach import MCP_OUTREACH_PROMPT_VERSION, OUTREACH_RULES
from app.services.outreach import (
    budget,
    config,
    countries,
    events,
    invites,
    messages,
    notes,
    records,
    search,
    selection,
    sponsors,
    summary,
    tracker_export,
    tracker_import,
    weekly,
)
from app.settings import get_settings


def _handler(fn: Callable[..., dict[str, Any]]) -> Callable[..., dict[str, Any]]:
    @wraps(fn)
    def run(db: Session, **arguments: Any) -> dict[str, Any]:
        if not get_settings().outreach_enabled:
            return {"ok": False, "code": "DISABLED", "error": "Recruiter outreach is turned off on this server"}
        try:
            result = fn(db, **arguments)
        except (records.NotFound, LookupError) as exc:
            db.rollback()
            return {"ok": False, "code": "NOT_FOUND", "error": str(exc)}
        except (invites.Refused, messages.Refused) as exc:
            db.rollback()
            return {"ok": False, "code": exc.code, "error": str(exc)}
        except events.IllegalMove as exc:
            db.rollback()
            return {"ok": False, "code": exc.code, "error": str(exc)}
        except ValueError as exc:
            db.rollback()
            return {"ok": False, "code": "INVALID", "error": str(exc)}
        return {"ok": True, **result} if "ok" not in result else result
    return run


def _company_ref(company: Any) -> int | str:
    if isinstance(company, int) and not isinstance(company, bool):
        return company
    if isinstance(company, str) and company.strip():
        return company.strip()
    raise ValueError("company must be a company id or name")


# ───────────── A. companies and visa sponsorship ─────────────

@_handler
def outreach_find_sponsor_companies(db: Session, country: str, city: str | None = None,
                                    min_confidence: str | None = None, exclude_contacted: bool = True,
                                    limit: int = 30) -> dict:
    if not 1 <= int(limit) <= 100:
        raise ValueError("limit must be between 1 and 100")
    return sponsors.find_companies(db, country, city, min_confidence, bool(exclude_contacted), int(limit))


@_handler
def outreach_refresh_sponsor_register(db: Session, country: str, file_path: str | None = None) -> dict:
    return sponsors.refresh_register(db, country, file_path)


@_handler
def outreach_verify_sponsor(db: Session, company: Any, country: str) -> dict:
    return sponsors.verify(db, _company_ref(company), country)


@_handler
def outreach_save_sponsor_evidence(db: Session, company: Any, country: str, kind: str, detail: str,
                                   source_url: str | None, confidence: str) -> dict:
    ref = _company_ref(company)
    target = (records.company_by_id(db, ref) if isinstance(ref, int)
              else records.get_or_create_company(db, ref, countries.require(db, country).code)[0])
    row = sponsors.save_evidence(db, target, kind, detail, source_url, confidence)
    return {"company_id": target.id, "evidence_id": row.id, "confidence": row.confidence}


@_handler
def outreach_get_skip_list(db: Session, country: str | None = None, company: str | None = None) -> dict:
    return records.skip_list(db, country, company)


# ───────────── B. finding recruiters ─────────────

@_handler
def outreach_plan_recruiter_search(db: Session, company: Any, country: str) -> dict:
    return search.plan(db, _company_ref(company), country)


@_handler
def outreach_save_search_results(db: Session, company: Any, country: str, query: str,
                                 results: list[dict[str, Any]]) -> dict:
    ref = _company_ref(company)
    if isinstance(ref, str) and records.find_company(db, ref, country) is None:
        records.get_or_create_company(db, ref, countries.require(db, country).code)
    return search.save_results(db, ref, query, results, country_code=country)


@_handler
def outreach_search_recruiters(db: Session, company: Any, country: str) -> dict:
    return search.apify_search(db, _company_ref(company), country, db.info["user_id"])


@_handler
def outreach_rank_recruiters(db: Session, company: Any, country: str | None = None, target: int = 3) -> dict:
    return selection.rank(db, _company_ref(company), target, country)


@_handler
def outreach_select_recruiters(db: Session, recruiter_ids: list[int], selected: bool,
                               reason: str | None = None) -> dict:
    return selection.select_recruiters(db, recruiter_ids, bool(selected), reason)


# ───────────── C. outreach ─────────────

@_handler
def outreach_create_round(db: Session, name: str, countries_: list[str] | None = None, role_focus: str = "") -> dict:
    round_, created = invites.create_round(db, name, countries_, role_focus)
    return {"round_id": round_.id, "name": round_.name, "created": created}


@_handler
def outreach_draft_invite_note(db: Session, recruiter_id: int) -> dict:
    return notes.draft(db, recruiter_id)


@_handler
def outreach_queue_invites(db: Session, round_id: int, recruiter_ids: list[int], with_notes: bool = False) -> dict:
    return invites.queue(db, round_id, recruiter_ids, bool(with_notes))


@_handler
def outreach_approve_invite_queue(db: Session, round_id: int) -> dict:
    return invites.approve_queue(db, round_id, actor="claude")


@_handler
def outreach_next_invite(db: Session, round_id: int) -> dict:
    return invites.next_invite(db, round_id)


@_handler
def outreach_confirm_invite_target(db: Session, invite_id: int, lease_token: str, observed_name: str,
                                   asks_for_email: bool, already_pending: bool = False) -> dict:
    return invites.confirm_target(db, invite_id, lease_token, observed_name, bool(asks_for_email),
                                  bool(already_pending))


@_handler
def outreach_record_invite_result(db: Session, invite_id: int, lease_token: str, status: str,
                                  detail: str | None = None) -> dict:
    return invites.record_result(db, invite_id, lease_token, status, detail)


@_handler
def outreach_resolve_uncertain_invite(db: Session, invite_id: int, was_sent: bool) -> dict:
    return invites.resolve_uncertain(db, invite_id, bool(was_sent), actor="claude")


@_handler
def outreach_list_acceptance_checks(db: Session) -> dict:
    return invites.acceptance_checks(db)


@_handler
def outreach_record_acceptances(db: Session, slugs: list[str]) -> dict:
    return invites.record_acceptances(db, slugs)


@_handler
def outreach_get_followup_context(db: Session, recruiter_id: int) -> dict:
    return {**messages.context(db, recruiter_id), "prompt_version": MCP_OUTREACH_PROMPT_VERSION,
            "outreach_rules": OUTREACH_RULES}


@_handler
def outreach_save_followup_draft(db: Session, recruiter_id: int, body: str, job_ids: list[int] | None = None) -> dict:
    return messages.save_draft(db, recruiter_id, body, job_ids)


@_handler
def outreach_approve_followups(db: Session, message_ids: list[int]) -> dict:
    return messages.approve(db, message_ids, actor="claude")


@_handler
def outreach_record_message_sent(db: Session, message_id: int, sent_at: str | None = None) -> dict:
    moment = None
    if sent_at:
        try:
            moment = datetime.fromisoformat(sent_at)
        except ValueError as exc:
            raise ValueError("sent_at must be an ISO date-time") from exc
        if moment.tzinfo is not None:
            moment = moment.astimezone(UTC)
    return messages.record_sent(db, message_id, moment)


@_handler
def outreach_record_reply(db: Session, recruiter_id: int, body: str, outcome: str, job_id: int | None = None) -> dict:
    return messages.record_reply(db, recruiter_id, body, outcome, job_id)


# ───────────── D. tracking and reporting ─────────────

@_handler
def outreach_import_tracker(db: Session, path: str, dry_run: bool = True) -> dict:
    return tracker_import.run(db, path, bool(dry_run))


@_handler
def outreach_export_tracker(db: Session, path: str, round_ids: list[int] | None = None) -> dict:
    return tracker_export.run(db, path, records.ids(round_ids or [], "round_id"))


@_handler
def outreach_summary(db: Session, round_id: int | None = None, country: str | None = None) -> dict:
    return summary.summary(db, round_id, country)


@_handler
def outreach_weekly_check(db: Session) -> dict:
    return weekly.run(db, actor="claude")


@_handler
def outreach_get_budgets(db: Session) -> dict:
    return budget.report(db, config.load(db))


OUTREACH_TOOL_NAMES = tuple(name for name in globals() if name.startswith("outreach_"))
__all__ = list(OUTREACH_TOOL_NAMES)
