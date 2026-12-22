"""Companies and recruiters: finding, creating and merging them without ever making a second row for the same
company (name key + country) or the same person (LinkedIn slug)."""
from __future__ import annotations

from collections.abc import Iterable

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.models import (
    LIVE_OUTREACH_INVITE_STATUSES,
    OutreachCompany,
    OutreachInvite,
    OutreachRecruiter,
)
from app.services.outreach import company_names, countries
from app.services.outreach.text import (
    first_name,
    name_key,
    normalise_slug,
    plain,
    profile_url,
    slug_from_url,
)


class NotFound(LookupError):
    pass


def company_by_id(db: Session, company_id: int) -> OutreachCompany:
    company = db.get(OutreachCompany, int(company_id))
    if company is None:
        raise NotFound(f"Outreach company {company_id} was not found")
    return company


def find_company(db: Session, name: str, country: str | None = None) -> OutreachCompany | None:
    """By name key or alias; within a country when one is given."""
    key = company_names.name_key(name)
    if not key:
        return None
    statement = select(OutreachCompany).where(OutreachCompany.name_key == key)
    if country:
        statement = statement.where(OutreachCompany.country == countries.normalise_code(country))
    found = db.scalars(statement.order_by(OutreachCompany.id)).first()
    if found is not None:
        return found
    candidates = select(OutreachCompany)
    if country:
        candidates = candidates.where(OutreachCompany.country == countries.normalise_code(country))
    for company in db.scalars(candidates).all():
        if key in {company_names.name_key(alias) for alias in company.aliases or []}:
            return company
    return None


def resolve_company(db: Session, company: int | str, country: str | None = None) -> OutreachCompany:
    if isinstance(company, int) or (isinstance(company, str) and company.isdigit()):
        return company_by_id(db, int(company))
    found = find_company(db, str(company), country)
    if found is None:
        raise NotFound(f"No outreach company called {company!r}" + (f" in {country}" if country else ""))
    return found


def get_or_create_company(db: Session, name: str, country: str, *, city: str = "", alias: str | None = None,
                          **fields) -> tuple[OutreachCompany, bool]:
    clean = plain(name, 200)
    code = countries.normalise_code(country)
    if not clean or not code:
        raise ValueError("A company needs a name and a country")
    company = find_company(db, clean, code)
    created = company is None
    if company is None:
        company = OutreachCompany(name=clean, name_key=company_names.name_key(clean), country=code,
                                  city=plain(city, 120), aliases=[])
        db.add(company)
    elif city and not company.city:
        company.city = plain(city, 120)
    for extra in (alias, clean if clean != company.name else None):
        if extra and company_names.name_key(extra) != company.name_key and extra not in (company.aliases or []):
            company.aliases = [*(company.aliases or []), plain(extra, 200)][:20]
    for field_name in ("linkedin_company_url", "careers_url"):
        value = fields.get(field_name)
        if value and not getattr(company, field_name):
            setattr(company, field_name, plain(value, 500))
    if fields.get("large") is not None:
        company.large = bool(fields["large"])
    db.flush()
    return company, created


def recruiter_by_id(db: Session, recruiter_id: int) -> OutreachRecruiter:
    recruiter = db.get(OutreachRecruiter, int(recruiter_id))
    if recruiter is None:
        raise NotFound(f"Outreach recruiter {recruiter_id} was not found")
    return recruiter


def by_slug(db: Session, slug: str | None) -> OutreachRecruiter | None:
    value = normalise_slug(slug)
    if not value:
        return None
    return db.scalar(select(OutreachRecruiter).where(OutreachRecruiter.linkedin_slug == value))


def by_name(db: Session, full_name: str, company: OutreachCompany | None) -> list[OutreachRecruiter]:
    key = name_key(full_name)
    if not key:
        return []
    statement = select(OutreachRecruiter).where(OutreachRecruiter.name_key == key)
    if company is not None:
        statement = statement.where(or_(OutreachRecruiter.company_id == company.id,
                                        OutreachRecruiter.company_id.is_(None)))
    return list(db.scalars(statement).all())


def upsert_recruiter(db: Session, *, full_name: str, company: OutreachCompany | None, slug: str | None = None,
                     url: str | None = None, source: str = "claude_browser", **fields) -> tuple[OutreachRecruiter, bool]:
    """Find this person by slug (or, with no slug, by name + company) and fill in what is new; never a second row
    for the same slug. Text fields are plain text read from a page."""
    slug = normalise_slug(slug) or slug_from_url(url)
    recruiter = by_slug(db, slug) if slug else None
    if recruiter is None:
        same_name = by_name(db, full_name, company)
        unslugged = [r for r in same_name if not r.linkedin_slug]
        if not slug and same_name:
            recruiter = same_name[0]
        elif slug and unslugged:
            recruiter = unslugged[0]  # a tracker row without a link, now found on LinkedIn
    created = recruiter is None
    if recruiter is None:
        recruiter = OutreachRecruiter(full_name=plain(full_name, 200), first_name=first_name(full_name),
                                      name_key=name_key(full_name), source=source, relevance_reasons=[],
                                      import_keys=[], stage="not_contacted")
        db.add(recruiter)
    if slug and not recruiter.linkedin_slug:
        recruiter.linkedin_slug = slug
        recruiter.profile_url = profile_url(slug)
    recruiter.needs_slug = not recruiter.linkedin_slug
    if company is not None and recruiter.company_id is None:
        recruiter.company_id = company.id
        recruiter.company = company
    for field_name, limit in (("headline", 500), ("current_line", 500), ("location", 200), ("region", 80)):
        value = plain(fields.get(field_name), limit)
        if value:
            setattr(recruiter, field_name, value)
    degree = normalise_degree(fields.get("degree") or fields.get("connection_degree"))
    if degree:
        recruiter.connection_degree = degree
    db.flush()
    return recruiter, created


def normalise_degree(value: object) -> str | None:
    text = str(value or "").strip().lower()
    for digit, label in (("1", "1st"), ("2", "2nd"), ("3", "3rd")):
        if text.startswith(digit) or text in {label, f"{digit}°"}:
            return label
    return None


def has_live_invite(db: Session, recruiter_id: int) -> bool:
    return db.scalar(select(OutreachInvite.id).where(
        OutreachInvite.recruiter_id == recruiter_id,
        OutreachInvite.status.in_(LIVE_OUTREACH_INVITE_STATUSES)).limit(1)) is not None


def contacted(recruiter: OutreachRecruiter) -> bool:
    return recruiter.stage not in ("not_contacted",)


def skip_list(db: Session, country: str | None = None, company: str | None = None) -> dict:
    """Everyone already contacted or marked Skip, and companies whose recruiters were all contacted: neither Claude
    nor a search proposes them again."""
    statement = select(OutreachRecruiter).where(OutreachRecruiter.stage != "not_contacted")
    if country or company:
        statement = statement.join(OutreachCompany, OutreachCompany.id == OutreachRecruiter.company_id)
        if country:
            statement = statement.where(OutreachCompany.country == countries.normalise_code(country))
        if company:
            found = find_company(db, company, country)
            statement = statement.where(OutreachCompany.id == (found.id if found else -1))
    rows = list(db.scalars(statement).all())
    names = [{"full_name": r.full_name, "company": r.company.name if r.company else None, "stage": r.stage}
             for r in rows if not r.linkedin_slug]
    return {"slugs": sorted({r.linkedin_slug for r in rows if r.linkedin_slug}),
            "names_without_slug": names, "companies_fully_contacted": fully_contacted_companies(db, country)}


def fully_contacted_companies(db: Session, country: str | None = None) -> list[str]:
    statement = select(OutreachCompany)
    if country:
        statement = statement.where(OutreachCompany.country == countries.normalise_code(country))
    result = []
    for company in db.scalars(statement).all():
        stages = list(db.scalars(select(OutreachRecruiter.stage).where(
            OutreachRecruiter.company_id == company.id)).all())
        if stages and all(stage != "not_contacted" for stage in stages):
            result.append(company.name)
    return sorted(result)


def recruiter_dict(recruiter: OutreachRecruiter, *, untrusted: bool = True) -> dict:
    from app.services.outreach.events import STAGE_LABELS

    data = {"recruiter_id": recruiter.id, "full_name": recruiter.full_name, "first_name": recruiter.first_name,
            "linkedin_slug": recruiter.linkedin_slug, "profile_url": recruiter.profile_url,
            "needs_slug": recruiter.needs_slug, "company_id": recruiter.company_id,
            "company": recruiter.company.name if recruiter.company else None,
            "location": recruiter.location, "connection_degree": recruiter.connection_degree,
            "status": STAGE_LABELS.get(recruiter.stage, recruiter.stage), "stage": recruiter.stage,
            "selected": recruiter.selected, "relevance_score": recruiter.relevance_score,
            "relevance_reasons": list(recruiter.relevance_reasons or []), "outcome": recruiter.outcome,
            "skip_reason": recruiter.skip_reason}
    page_text = {"headline": recruiter.headline, "current_line": recruiter.current_line}
    if untrusted:
        data["untrusted_page_text"] = page_text
    else:
        data.update(page_text)
    return data


def company_dict(company: OutreachCompany) -> dict:
    return {"company_id": company.id, "name": company.name, "aliases": list(company.aliases or []),
            "country": company.country, "city": company.city, "status": company.status, "large": company.large,
            "linkedin_company_url": company.linkedin_company_url, "careers_url": company.careers_url,
            "drop_reason": company.drop_reason}


def ids(values: Iterable[object], label: str = "id", limit: int = 200) -> list[int]:
    result: list[int] = []
    for value in values or []:
        try:
            number = int(value)  # type: ignore[arg-type]
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{label} must be whole numbers") from exc
        if number not in result:
            result.append(number)
    if len(result) > limit:
        raise ValueError(f"At most {limit} {label}s at a time")
    return result
