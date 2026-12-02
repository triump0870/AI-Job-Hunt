"""Counts per company and country by status, acceptance and reply rates, and what is left of each budget."""
from __future__ import annotations

from collections import Counter, defaultdict

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import OutreachCompany, OutreachInvite, OutreachRecruiter
from app.services.outreach import budget, config, countries
from app.services.outreach.events import STAGE_LABELS

CONTACTED = ("invited", "accepted", "messaged", "replied")
ACCEPTED = ("accepted", "messaged", "replied")


def _rates(counts: Counter) -> dict:
    contacted = sum(counts[s] for s in CONTACTED)
    accepted = sum(counts[s] for s in ACCEPTED)
    return {"acceptance_rate": round(accepted / contacted, 3) if contacted else None,
            "reply_rate": round(counts["replied"] / accepted, 3) if accepted else None}


def summary(db: Session, round_id: int | None = None, country: str | None = None) -> dict:
    statement = select(OutreachRecruiter, OutreachCompany).outerjoin(
        OutreachCompany, OutreachCompany.id == OutreachRecruiter.company_id)
    if country:
        statement = statement.where(OutreachCompany.country == countries.normalise_code(country))
    if round_id is not None:
        statement = statement.where(OutreachRecruiter.id.in_(
            select(OutreachInvite.recruiter_id).where(OutreachInvite.round_id == int(round_id))))
    rows = db.execute(statement).all()
    totals: Counter = Counter()
    by_country: dict[str, Counter] = defaultdict(Counter)
    by_company: dict[tuple[int | None, str], Counter] = defaultdict(Counter)
    for recruiter, company in rows:
        totals[recruiter.stage] += 1
        by_country[company.country if company else "—"][recruiter.stage] += 1
        by_company[(company.id if company else None, company.name if company else "—")][recruiter.stage] += 1

    def labelled(counts: Counter) -> dict:
        return {STAGE_LABELS[s]: counts[s] for s in STAGE_LABELS if counts[s]}

    settings = config.load(db)
    left = budget.report(db, settings)
    return {
        "round_id": round_id, "country": country, "recruiters": sum(totals.values()),
        "by_status": labelled(totals), **_rates(totals),
        "by_country": [{"country": code, "by_status": labelled(c), **_rates(c)}
                       for code, c in sorted(by_country.items())],
        "by_company": [{"company_id": cid, "company": name, "by_status": labelled(c), **_rates(c)}
                       for (cid, name), c in sorted(by_company.items(), key=lambda x: (-sum(x[1].values()),
                                                                                      x[0][1]))][:200],
        "invites_left_this_week": left["budgets"]["invites_week"]["left"],
        "invites_left_today": left["budgets"]["invites_day"]["left"],
        "notes_left_this_month": left["budgets"]["notes_month"]["left"],
        "searches_left_this_month": left["budgets"]["searches_month"]["left"],
        "followups_left_today": left["budgets"]["messages_day"]["left"],
        "paused": left["paused"],
    }
