"""Invite notes: 200 characters or fewer, in the country's visa wording, and only while the month's note allowance
lasts. Built from the account's own pitch (Settings → Outreach); nothing about the candidate is invented."""
from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import OutreachInvite
from app.services.outreach import budget, config, countries, records
from app.services.outreach.company_names import common_name
from app.services.outreach.config import NOTE_FIELDS, NOTE_LIMIT


class _Missing(dict):
    def __missing__(self, key: str) -> str:
        raise KeyError(key)


def notes_left(db: Session, settings: config.OutreachConfig) -> int:
    """Notes left this month, less notes already promised to invites waiting in a queue."""
    left = budget.remaining(db, settings)["notes_month"]
    promised = db.scalar(select(func.count(OutreachInvite.id)).where(
        OutreachInvite.status.in_(("queued", "in_progress")), OutreachInvite.with_note.is_(True))) or 0
    return max(0, left - promised)


def _company_forms(name: str, aliases: list[str]) -> list[str]:
    """The company's name, then shorter everyday forms: its common name, shorter aliases, then fewer words."""
    forms = [name, common_name(name)]
    forms += sorted((a for a in aliases if a and len(a) < len(name)), key=len)
    words = common_name(name).split()
    forms += [" ".join(words[:n]) for n in range(len(words) - 1, 0, -1)]
    seen: list[str] = []
    for form in forms:
        if form and form not in seen:
            seen.append(form)
    return seen


def render(template: str, *, first: str, company: str, aliases: list[str], visa_short: str,
           pitch: dict[str, str]) -> tuple[str | None, str | None]:
    """(note, None) or (None, reason). Shortening ladder: drop "data & ", then shorten the company to its common
    name (and shorter forms), then use only the first part of a double first name. A note over 200 characters is
    never returned."""
    missing = [name for name in NOTE_FIELDS if "{" + name + "}" in template and not pitch.get(name)]
    if missing:
        return None, "NOTE_NOT_CONFIGURED: set " + ", ".join(missing) + " in Settings → Outreach"
    firsts = [first] + ([part] if (part := (first.replace("-", " ").split() or [first])[0]) != first else [])
    forms = _company_forms(company, aliases)
    ladder = [(firsts[0], forms[0], False)] + [(name, form, True) for name in firsts for form in forms]
    for name, form, drop_data in ladder:
        values = _Missing({**pitch, "first": name, "company": form, "visa_short": visa_short})
        try:
            note = template.format_map(values)
        except (KeyError, ValueError, IndexError):
            return None, "NOTE_TEMPLATE_INVALID"
        if drop_data:
            note = note.replace("data & ", "")
        note = " ".join(note.split())
        if len(note) <= NOTE_LIMIT:
            return note, None
    return None, "NOTE_TOO_LONG"


def draft(db: Session, recruiter_id: int) -> dict:
    recruiter = records.recruiter_by_id(db, recruiter_id)
    settings = config.load(db)
    left = notes_left(db, settings)
    if left <= 0:
        return {"recruiter_id": recruiter.id, "note": None, "reason": "NO_NOTES_LEFT_THIS_MONTH", "notes_left": 0}
    company = recruiter.company
    if company is None:
        return {"recruiter_id": recruiter.id, "note": None, "reason": "NO_COMPANY", "notes_left": left}
    country = countries.get(db, company.country)
    note, reason = render(settings.note_template, first=recruiter.first_name or "there", company=company.name,
                          aliases=list(company.aliases or []),
                          visa_short=(country.visa_short if country else "") or "visa sponsorship", pitch=settings.note)
    return {"recruiter_id": recruiter.id, "note": note, "reason": reason, "length": len(note) if note else None,
            "notes_left": left}
