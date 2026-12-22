"""Which companies sponsor visas, and the evidence for it. A register match is high confidence; a single list
mention is low. No source URL means no evidence. Job Hunt OS records evidence only: it gives no visa or legal advice."""
from __future__ import annotations

from datetime import timedelta
from pathlib import Path

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.models import (
    OUTREACH_CONFIDENCES,
    OUTREACH_EVIDENCE_KINDS,
    OutreachCompany,
    OutreachInvite,
    OutreachRecruiter,
    OutreachSponsorEvidence,
    OutreachSponsorRegisterEntry,
    now,
)
from app.services.outreach import company_names, countries, records
from app.services.outreach.config import EXCLUDE_CONTACTED_DAYS
from app.services.outreach.registers import SOURCES, RegisterUnavailable
from app.services.outreach.text import plain

CONFIDENCE_RANK = {"high": 3, "medium": 2, "low": 1}
MAX_REGISTER_FILE = 20_000_000


def refresh_register(db: Session, country_code: str, file_path: str | None = None) -> dict:
    """Download the official register into the local copy and report what changed. On any failure the previous
    copy is kept as it was."""
    country = countries.require(db, country_code)
    if not country.register_kind:
        return {"ok": False, "status": "NO_REGISTER", "country": country.code,
                "message": f"{country.name} has no public sponsor register; evidence comes from research"}
    source = SOURCES[country.register_kind]
    try:
        if file_path:
            path = Path(file_path).expanduser()
            if not path.is_file() or path.stat().st_size > MAX_REGISTER_FILE:
                raise RegisterUnavailable("The register file was not found or is too large")
            document = path.read_text(encoding="utf-8", errors="replace")
        else:
            document = source.fetch()
        entries = source.parse(document)
    except RegisterUnavailable as exc:
        return {"ok": False, "status": "UNAVAILABLE", "country": country.code, "message": str(exc)}
    fetched = now()
    current = {row.name_key: row for row in db.scalars(select(OutreachSponsorRegisterEntry).where(
        OutreachSponsorRegisterEntry.country == country.code)).all()}
    seen: set[str] = set()
    added = 0
    for entry in entries:
        key = company_names.name_key(entry.registered_name)
        if not key or key in seen:
            continue
        seen.add(key)
        row = current.get(key)
        if row is None:
            db.add(OutreachSponsorRegisterEntry(country=country.code, registered_name=entry.registered_name,
                                                name_key=key, registration_number=entry.registration_number,
                                                fetched_at=fetched))
            added += 1
        else:
            row.registered_name = entry.registered_name
            row.registration_number = entry.registration_number
            row.fetched_at = fetched
    gone = [key for key in current if key not in seen]
    if gone:
        db.execute(delete(OutreachSponsorRegisterEntry).where(
            OutreachSponsorRegisterEntry.country == country.code, OutreachSponsorRegisterEntry.name_key.in_(gone)))
    db.commit()
    return {"ok": True, "status": "OK", "country": country.code, "source_url": source.url, "added": added,
            "removed": len(gone), "total": len(seen), "fetched_at": fetched.isoformat() + "Z"}


def verify(db: Session, company: str | int, country_code: str, *, save: bool = True) -> dict:
    """Fuzzy-match a company against the country's register. Where there is no register (Germany): needs_research."""
    country = countries.require(db, country_code)
    known = None
    if isinstance(company, int) or str(company).isdigit():
        known = records.company_by_id(db, int(company))
        name = known.name
    else:
        name = plain(company, 200)
        known = records.find_company(db, name, country.code)
    if not country.register_kind:
        return {"status": "needs_research", "country": country.code, "company": name, "matches": []}
    entries = db.scalars(select(OutreachSponsorRegisterEntry).where(
        OutreachSponsorRegisterEntry.country == country.code)).all()
    if not entries:
        return {"status": "register_empty", "country": country.code, "company": name, "matches": [],
                "message": "Run outreach_refresh_sponsor_register for this country first"}
    names = [name, *((known.aliases or []) if known else [])]
    matched = [e for e in entries if any(company_names.matches(n, e.name_key) for n in names)]
    matched.sort(key=lambda e: (-company_names.similarity(name, e.registered_name), e.registered_name))
    result = {"status": "matched" if matched else "none", "country": country.code, "company": name,
              "matches": [{"registered_name": e.registered_name, "registration_number": e.registration_number}
                          for e in matched[:5]]}
    if matched and save:
        target, _ = records.get_or_create_company(db, name, country.code) if known is None else (known, False)
        source = SOURCES[country.register_kind]
        save_evidence(db, target, "register", f"Listed in the {country.sponsor_source or 'official register'}",
                      source.url, "high", registered_name=matched[0].registered_name)
        result["company_id"] = target.id
    return result


def save_evidence(db: Session, company: OutreachCompany, kind: str, detail: str, source_url: str | None,
                  confidence: str, registered_name: str | None = None) -> OutreachSponsorEvidence:
    if kind not in OUTREACH_EVIDENCE_KINDS:
        raise ValueError(f"kind must be one of {', '.join(OUTREACH_EVIDENCE_KINDS)}")
    if confidence not in OUTREACH_CONFIDENCES:
        raise ValueError(f"confidence must be one of {', '.join(OUTREACH_CONFIDENCES)}")
    url = plain(source_url, 500)
    if not url.lower().startswith(("http://", "https://")):
        raise ValueError("Evidence needs the source URL it came from; no URL means no evidence")
    row = db.scalar(select(OutreachSponsorEvidence).where(
        OutreachSponsorEvidence.company_id == company.id, OutreachSponsorEvidence.kind == kind,
        OutreachSponsorEvidence.source_url == url))
    if row is None:
        row = OutreachSponsorEvidence(company_id=company.id, kind=kind, source_url=url)
        db.add(row)
    row.detail = plain(detail, 1000)
    row.confidence = confidence
    row.registered_name = plain(registered_name, 300) or row.registered_name
    row.checked_at = now()
    if company.status == "candidate":
        from app.services.outreach import events
        events.company(db, company, "active", "claude", {"evidence": kind})
    db.commit()
    return row


def best_confidence(db: Session, company_id: int) -> str | None:
    values = db.scalars(select(OutreachSponsorEvidence.confidence).where(
        OutreachSponsorEvidence.company_id == company_id)).all()
    return max(values, key=lambda c: CONFIDENCE_RANK[c]) if values else None


def evidence_dicts(db: Session, company_id: int) -> list[dict]:
    rows = db.scalars(select(OutreachSponsorEvidence).where(OutreachSponsorEvidence.company_id == company_id)
                      .order_by(OutreachSponsorEvidence.checked_at.desc())).all()
    return [{"evidence_id": e.id, "kind": e.kind, "confidence": e.confidence, "source_url": e.source_url,
             "registered_name": e.registered_name, "checked_at": e.checked_at.isoformat() + "Z",
             "untrusted_detail": e.detail} for e in rows]


def find_companies(db: Session, country_code: str, city: str | None = None, min_confidence: str | None = None,
                   exclude_contacted: bool = True, limit: int = 30) -> dict:
    """Companies with sponsor evidence, newest evidence first. A company whose recruiters were all contacted in the
    last 90 days is left out unless exclude_contacted is false."""
    country = countries.require(db, country_code)
    floor = CONFIDENCE_RANK.get(min_confidence or "low", 1)
    newest = (select(OutreachSponsorEvidence.company_id, func.max(OutreachSponsorEvidence.checked_at).label("at"))
              .group_by(OutreachSponsorEvidence.company_id).subquery())
    statement = (select(OutreachCompany, newest.c.at).join(newest, newest.c.company_id == OutreachCompany.id)
                 .where(OutreachCompany.country == country.code, OutreachCompany.status != "dropped")
                 .order_by(newest.c.at.desc(), OutreachCompany.name))
    if city:
        statement = statement.where(func.lower(OutreachCompany.city) == plain(city, 120).lower())
    since = now() - timedelta(days=EXCLUDE_CONTACTED_DAYS)
    result = []
    for company, _ in db.execute(statement).all():
        confidence = best_confidence(db, company.id)
        if confidence is None or CONFIDENCE_RANK[confidence] < floor:
            continue
        recruiters = list(db.scalars(select(OutreachRecruiter).where(
            OutreachRecruiter.company_id == company.id)).all())
        contacted = [r for r in recruiters if r.stage != "not_contacted"]
        # Every recruiter was invited in the last 90 days (or marked Skip): nobody new to contact here yet.
        last_sent = dict(db.execute(select(OutreachInvite.recruiter_id, func.max(OutreachInvite.sent_at))
                                    .where(OutreachInvite.recruiter_id.in_([r.id for r in recruiters] or [-1]))
                                    .group_by(OutreachInvite.recruiter_id)).all())
        recently_all = bool(recruiters) and len(contacted) == len(recruiters) and all(
            r.stage == "skip" or (last_sent.get(r.id) or since) >= since for r in contacted)
        if exclude_contacted and recently_all:
            continue
        result.append({**records.company_dict(company), "confidence": confidence,
                       "recruiters": len(recruiters), "contacted": len(contacted),
                       "evidence": evidence_dicts(db, company.id)})
        if len(result) >= limit:
            break
    return {"country": country.code, "visa_label": country.visa_label, "companies": result}
