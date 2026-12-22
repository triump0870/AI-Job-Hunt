"""Target markets and their visa wording. NL and DE are seeded for every account; more are added in Settings."""
from __future__ import annotations

import re

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import OutreachCountry
from app.services.outreach.text import plain

SEEDS = (
    {"code": "NL", "name": "Netherlands", "visa_label": "highly skilled migrant visa",
     "visa_short": "HSM visa sponsorship", "linkedin_geo_urn": "102890719", "register_kind": "ind_nl",
     "sponsor_source": "IND public register of recognised sponsors (labour and highly skilled migrants)"},
    {"code": "DE", "name": "Germany", "visa_label": "EU Blue Card", "visa_short": "Blue Card sponsorship",
     "linkedin_geo_urn": "101282230", "register_kind": None,
     "sponsor_source": "No public sponsor register: evidence comes from research"},
)


def ensure_seeded(db: Session) -> None:
    existing = set(db.scalars(select(OutreachCountry.code)).all())
    added = False
    for seed in SEEDS:
        if seed["code"] not in existing:
            db.add(OutreachCountry(**seed))
            added = True
    if added:
        try:
            db.commit()
        except IntegrityError:
            db.rollback()


def all_countries(db: Session) -> list[OutreachCountry]:
    ensure_seeded(db)
    return list(db.scalars(select(OutreachCountry).order_by(OutreachCountry.code)).all())


def get(db: Session, code: str | None) -> OutreachCountry | None:
    if not code:
        return None
    ensure_seeded(db)
    return db.scalar(select(OutreachCountry).where(OutreachCountry.code == normalise_code(code)))


def require(db: Session, code: str | None) -> OutreachCountry:
    country = get(db, code)
    if country is None:
        raise ValueError(f"Unknown outreach country {code!r}; add it in Settings → Outreach first")
    return country


def normalise_code(code: str) -> str:
    value = re.sub(r"[^A-Za-z]", "", str(code or "")).upper()
    return {"NETHERLANDS": "NL", "GERMANY": "DE", "HOLLAND": "NL", "UAE": "AE"}.get(value, value)[:8]


def upsert(db: Session, data: dict) -> OutreachCountry:
    code = normalise_code(data.get("code", ""))
    if not code:
        raise ValueError("A country needs a code")
    row = get(db, code) or OutreachCountry(code=code)
    row.name = plain(data.get("name") or row.name or code, 80)
    row.visa_label = plain(data.get("visa_label") or row.visa_label or "", 120)
    row.visa_short = plain(data.get("visa_short") or row.visa_short or "visa sponsorship", 60)
    geo = re.sub(r"\D", "", str(data.get("linkedin_geo_urn") or row.linkedin_geo_urn or ""))
    row.linkedin_geo_urn = geo or None
    row.sponsor_source = plain(data.get("sponsor_source") or row.sponsor_source or "", 300)
    if "register_kind" in data:
        from app.services.outreach.registers import SOURCES

        kind = data.get("register_kind") or None
        if kind is not None and kind not in SOURCES:
            raise ValueError(f"Unknown register {kind}")
        row.register_kind = kind
    db.add(row)
    db.commit()
    return row


def as_dict(country: OutreachCountry) -> dict:
    return {"code": country.code, "name": country.name, "visa_label": country.visa_label,
            "visa_short": country.visa_short, "linkedin_geo_urn": country.linkedin_geo_urn,
            "register": country.register_kind, "sponsor_source": country.sponsor_source}
