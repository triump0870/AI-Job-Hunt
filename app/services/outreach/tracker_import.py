# Spreadsheet dates are calendar dates, stored like every timestamp here: naive UTC.
# ruff: noqa: DTZ001, DTZ007
"""Import the existing outreach spreadsheet (Recruiter_Outreach_Tracker.xlsx), so everyone already contacted is in the
skip list from day one.

Columns are found by their header, not their position, so each tab's own layout (and the tabs this module exports,
one per round) reads the same way. People are matched on their LinkedIn slug; rows without a profile link are matched
on name + company and flagged `needs_slug`. A person on two tabs becomes one recruiter with the most advanced status.
Running the import twice changes nothing. A dry run (the default) does all the work and rolls it back.

Evidence text in the sheet has no source URL, so it is kept as a note on the recruiter, never as sponsor evidence: no
URL means no evidence.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import (
    OutreachCompany,
    OutreachInvite,
    OutreachMessage,
    OutreachRecruiter,
    OutreachRound,
    now,
)
from app.services.outreach import countries, events, records
from app.services.outreach.text import multiline, plain, slug_from_url

MAX_FILE_BYTES = 20_000_000
MAX_ROWS_PER_TAB = 5000

HEADERS = {
    "name": ("name", "recruiter"),
    "company": ("company", "company / client"),
    "profile": ("linkedin profile", "profile", "linkedin"),
    "headline": ("headline (evidence)", "headline", "title"),
    "location": ("location",),
    "region": ("region",),
    "country": ("country",),
    "degree": ("degree",),
    "note_sent": ("note sent",),
    "sent_on": ("sent on",),
    "status": ("status", "outreach status"),
    "notes": ("notes", "next step / notes"),
    "followup": ("follow-up message sent",),
    "followup_date": ("follow-up date",),
    "why_skipped": ("why skipped",),
    "evidence": ("visa sponsorship evidence", "visa / relocation evidence"),
    "roles": ("role(s) they are hiring for",),
    "drafted": ("drafted note / message",),
    "confidence": ("confidence %",),
}
# Invitations uses Pending / Accepted / Replied / Interview / Withdrawn / Ignored; the other tabs use the tracker's
# own vocabulary. Value: (stage, outcome).
STATUS_MAP = {
    "pending": ("invited", None), "accepted": ("accepted", None), "replied": ("replied", "replied"),
    "interview": ("replied", "interview"), "withdrawn": ("invited", "withdrawn"), "ignored": ("invited", "ignored"),
    "not contacted": ("not_contacted", None), "invited": ("invited", None), "messaged": ("messaged", None),
    "skip": ("skip", None),
}
# Where a tab gives no country, the region or location says it; "ZZ" is unknown.
PLACES = {"netherlands": "NL", "amsterdam": "NL", "rotterdam": "NL", "eindhoven": "NL", "utrecht": "NL",
          "the hague": "NL", "germany": "DE", "berlin": "DE", "munich": "DE", "münchen": "DE", "hamburg": "DE",
          "frankfurt": "DE", "stuttgart": "DE", "cologne": "DE", "uae": "AE", "dubai": "AE", "abu dhabi": "AE",
          "middle east": "AE", "singapore": "SG", "uk": "GB", "united kingdom": "GB", "london": "GB", "england": "GB",
          "india": "IN", "bengaluru": "IN", "bangalore": "IN", "hyderabad": "IN", "pune": "IN", "mumbai": "IN",
          "japan": "JP", "tokyo": "JP", "thailand": "TH", "bangkok": "TH", "australia": "AU", "sydney": "AU",
          "melbourne": "AU", "ireland": "IE", "dublin": "IE", "us": "US", "usa": "US", "united states": "US",
          "china": "CN", "ukraine": "UA", "serbia": "RS", "belgrade": "RS", "spain": "ES", "france": "FR",
          "paris": "FR", "sweden": "SE", "denmark": "DK", "switzerland": "CH", "poland": "PL", "portugal": "PT"}
TAB_DEFAULTS = {"amsterdam leads": {"country": "NL", "city": "Amsterdam", "with_note": True},
                "nl & de leads": {"with_note": False}, "skipped (<75%)": {"stage": "skip"}}
SENT_IN_NOTES = re.compile(r"sent\s+(?:on\s+)?(\d{1,2})\s+([A-Za-z]{3})[a-z]*(?:\s+(\d{4}))?", re.IGNORECASE)
MONTHS = {m: i for i, m in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov",
                                      "dec"), start=1)}
UPDATED = re.compile(r"^\s*updated\s+(\d{1,2})\s+([A-Za-z]{3})[a-z]*\s+(\d{4})\s*:", re.IGNORECASE)
EXPORTED_ROUND_TAB = re.compile(r"^round \d+", re.IGNORECASE)


@dataclass
class Report:
    tabs: dict[str, int] = field(default_factory=dict)
    created: dict[str, int] = field(default_factory=lambda: {
        "companies": 0, "recruiters": 0, "invites": 0, "messages": 0, "rounds": 0})
    merged_people: int = 0
    needs_slug: int = 0
    evidence_without_url: int = 0
    conflicts: list[dict] = field(default_factory=list)
    skipped_rows: list[dict] = field(default_factory=list)

    @property
    def rows(self) -> int:
        return sum(self.tabs.values())


def _is_person(value: Any) -> bool:
    """A recruiter's name: text with at least one letter (not a count, a total or a formula result)."""
    return isinstance(value, str) and not value.lstrip().startswith("=") and re.search(r"[^\W\d_]", value) is not None


def _noted(notes: str | None, text: str) -> bool:
    """Is this text already in the notes (whitespace and case ignored)? Keeps a re-import from appending twice."""
    def squash(value: str) -> str:
        return " ".join(value.split()).lower()

    return squash(text) in squash(notes or "")


def _cell(row: dict[str, Any], key: str) -> Any:
    value = row.get(key)
    return value.strip() if isinstance(value, str) else value


def _columns(header: list[Any]) -> dict[str, int]:
    found: dict[str, int] = {}
    labels = [str(h or "").strip().lower() for h in header]
    for key, names in HEADERS.items():
        for name in names:
            if name in labels and key not in found:
                found[key] = labels.index(name)
    return found


def _country(row: dict[str, Any], defaults: dict[str, Any]) -> tuple[str, bool]:
    """(code, explicit): explicit when the tab or a Country column says it."""
    if defaults.get("country"):
        return defaults["country"], True
    if _cell(row, "country"):
        return countries.normalise_code(str(_cell(row, "country"))), True
    for key in ("location", "region"):
        text = str(_cell(row, key) or "").lower()
        for place, code in PLACES.items():
            if re.search(r"(?<![a-z])" + re.escape(place) + r"(?![a-z])", text):
                return code, False
    return "ZZ", False


def _date(value: Any, year_hint: int) -> datetime | None:
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day)
    text = str(value or "").strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d", "%d %b %Y", "%d %B %Y", "%d/%m/%Y"):
        try:
            return datetime.strptime(text[:20], fmt)
        except ValueError:
            continue
    match = SENT_IN_NOTES.search(text) or re.match(r"(\d{1,2})\s+([A-Za-z]{3})", text)
    if match:
        month = MONTHS.get(match.group(2).lower()[:3])
        if month:
            year = int(match.group(3)) if match.lastindex and match.lastindex >= 3 and match.group(3) else year_hint
            moment = datetime(year, month, int(match.group(1)))
            if moment > now():
                moment = moment.replace(year=year - 1)
            return moment
    return None


def _status(value: Any) -> tuple[str, str | None] | None:
    return STATUS_MAP.get(str(value or "").strip().lower())


def _read(path: str) -> Any:
    from openpyxl import load_workbook

    file = Path(path).expanduser()
    if file.suffix.lower() != ".xlsx" or not file.is_file():
        raise ValueError("Give the path of an existing .xlsx file")
    if file.stat().st_size > MAX_FILE_BYTES:
        raise ValueError("The workbook is larger than 20 MB")
    return load_workbook(file, read_only=True, data_only=True)


def _company(db: Session, name: str, code: str, explicit: bool, city: str, report: Report) -> OutreachCompany:
    found = records.find_company(db, name, code) if explicit else (
        records.find_company(db, name, code) or records.find_company(db, name, None))
    if found is not None:
        if found.country == "ZZ" and code != "ZZ":
            found.country = code
        return found
    company, created = records.get_or_create_company(db, name, code, city=city)
    report.created["companies"] += int(created)
    return company


def _rounds(db: Session, sheet: Any, report: Report) -> dict[date, OutreachRound]:
    """One round per dated "Updated …" line of the Summary tab."""
    by_date: dict[date, OutreachRound] = {}
    for row in sheet.iter_rows(values_only=True):
        text = plain(row[0] if row else "", 2000)
        match = UPDATED.match(text)
        if not match or not MONTHS.get(match.group(2).lower()[:3]):
            continue
        day = date(int(match.group(3)), MONTHS[match.group(2).lower()[:3]], int(match.group(1)))
        name = plain(text.split(":", 1)[0], 60) + (f" — {plain(text.split(':', 1)[1], 90)}" if ":" in text else "")
        round_ = db.scalar(select(OutreachRound).where(OutreachRound.name == name[:160]))
        if round_ is None:
            round_ = OutreachRound(name=name[:160], countries=[], role_focus="", summary=text)
            db.add(round_)
            db.flush()
            events.record(db, "round", round_.id, None, "created", "import")
            report.created["rounds"] += 1
        by_date.setdefault(day, round_)
    return by_date


def _apply_row(db: Session, tab: str, index: int, row: dict[str, Any], defaults: dict[str, Any], year: int,
               rounds: dict[date, OutreachRound], seen: dict[int, str], report: Report) -> None:
    name = plain(_cell(row, "name"), 200)
    company_name = plain(_cell(row, "company"), 200)
    if not name:
        return
    key = f"{tab}:{index}"
    profile = _cell(row, "profile")
    slug = slug_from_url(str(profile)) if profile else None
    code, explicit = _country(row, defaults)
    company = _company(db, company_name, code, explicit, defaults.get("city", ""), report) if company_name else None
    existing = records.by_slug(db, slug) if slug else None
    recruiter, created = records.upsert_recruiter(
        db, full_name=name, company=company, slug=slug, source="import",
        headline=_cell(row, "headline"), location=_cell(row, "location"), region=_cell(row, "region"),
        degree=_cell(row, "degree"))
    report.created["recruiters"] += int(created and existing is None)
    if recruiter.id in seen and seen[recruiter.id] != tab:
        report.merged_people += 1
    seen.setdefault(recruiter.id, tab)
    if not any(k.rpartition(":")[0] == tab for k in recruiter.import_keys or []):
        recruiter.import_keys = [*(recruiter.import_keys or []), key]
    if not slug and not recruiter.linkedin_slug:
        report.needs_slug += 1
    evidence = plain(_cell(row, "evidence"), 1000)
    if evidence and not _noted(recruiter.notes, evidence):
        report.evidence_without_url += 1 if not re.search(r"https?://", evidence) else 0
        recruiter.notes = ((recruiter.notes + "\n") if recruiter.notes else "") + f"Visa evidence (tracker): {evidence}"
    for extra_key, label in (("notes", "Tracker note"), ("why_skipped", "Why skipped"), ("roles", "Hiring for")):
        text = plain(_cell(row, extra_key), 1000)
        if text and not _noted(recruiter.notes, text):
            recruiter.notes = ((recruiter.notes + "\n") if recruiter.notes else "") + f"{label}: {text}"

    status = _status(_cell(row, "status"))
    if status is None and _cell(row, "status"):
        report.conflicts.append({"row": key, "code": "UNKNOWN_STATUS", "value": plain(_cell(row, "status"), 40)})
    stage, outcome = status or (defaults.get("stage", "not_contacted"), None)
    if defaults.get("stage") == "skip":
        stage = "skip"
    followup_text = multiline(_cell(row, "followup"), 5000)
    if followup_text and stage in ("invited", "accepted"):
        stage = "messaged"
    notes_text = str(_cell(row, "notes") or "")
    if "requires" in notes_text.lower() and "email" in notes_text.lower() and stage in ("skip", "not_contacted"):
        stage = "skip"
        recruiter.skip_reason = recruiter.skip_reason or "LinkedIn asked for the recipient's email"

    if stage == "skip":
        if recruiter.stage == "not_contacted":
            events.skip(db, recruiter, plain(_cell(row, "why_skipped") or notes_text, 300) or "Skip (tracker)",
                        "import")
    else:
        if outcome and not recruiter.outcome:
            recruiter.outcome = outcome
        if recruiter.stage == "skip" and stage != "not_contacted":
            recruiter.stage = "not_contacted"  # someone actually contacted is not a skip; history records the move
            events.record(db, "recruiter", recruiter.id, "skip", "not_contacted", "import", {"code": "contacted"})
        if stage == "replied":
            recruiter.replied_at = recruiter.replied_at or now()
        if stage in ("accepted", "messaged", "replied"):
            recruiter.connection_degree = "1st"
            recruiter.accepted_at = recruiter.accepted_at or now()
        events.advance(db, recruiter, stage, "import", {"row": key})

    if stage in ("invited", "accepted", "messaged", "replied"):
        _invite(db, recruiter, row, defaults, year, rounds, report)
    if stage in ("messaged", "replied") or followup_text:
        _followup(db, recruiter, followup_text, _date(_cell(row, "followup_date"), year), report)


def _invite(db: Session, recruiter: OutreachRecruiter, row: dict[str, Any], defaults: dict[str, Any], year: int,
            rounds: dict[date, OutreachRound], report: Report) -> None:
    if db.scalar(select(OutreachInvite.id).where(OutreachInvite.recruiter_id == recruiter.id).limit(1)):
        return
    note = plain(_cell(row, "note_sent"), 300)
    notes_text = str(_cell(row, "notes") or "")
    with_note = bool(note) or bool(defaults.get("with_note") and "no note" not in notes_text.lower())
    if "no note" in notes_text.lower():
        with_note = False
    sent = _date(_cell(row, "sent_on"), year) or _date(notes_text, year)
    round_ = rounds.get(sent.date()) if sent else None
    invite = OutreachInvite(recruiter_id=recruiter.id, round_id=round_.id if round_ else None, position=0,
                            note_text=note or None, with_note=with_note, approved=True, status="sent", sent_at=sent)
    db.add(invite)
    db.flush()
    events.record(db, "invite", invite.id, None, "sent", "import", {"imported": True})
    report.created["invites"] += 1


def _followup(db: Session, recruiter: OutreachRecruiter, body: str, sent_at: datetime | None, report: Report) -> None:
    if db.scalar(select(OutreachMessage.id).where(OutreachMessage.recruiter_id == recruiter.id,
                                                  OutreachMessage.kind == "followup",
                                                  OutreachMessage.status == "sent").limit(1)):
        return
    message = OutreachMessage(recruiter_id=recruiter.id, kind="followup", body=body, job_ids=[], status="sent",
                              sent_at=sent_at)
    db.add(message)
    db.flush()
    events.record(db, "message", message.id, None, "sent", "import", {"imported": True})
    report.created["messages"] += 1


def run(db: Session, path: str, dry_run: bool = True) -> dict:
    workbook = _read(path)
    report = Report()
    year = now().year
    try:
        title = next(workbook["Summary"].iter_rows(values_only=True), (None,))[0] if "Summary" in workbook.sheetnames \
            else None
        if title and (found := re.search(r"(20\d\d)", str(title))):
            year = int(found.group(1))
        rounds = _rounds(db, workbook["Summary"], report) if "Summary" in workbook.sheetnames else {}
        seen: dict[int, str] = {}
        # Tabs with profile links first, so the link-less Invitations rows merge into the people they name.
        names = [n for n in workbook.sheetnames if n != "Summary"]
        names.sort(key=lambda n: n.lower() == "invitations")
        for tab in names:
            sheet = workbook[tab]
            rows = sheet.iter_rows(values_only=True)
            header = list(next(rows, []) or [])
            columns = _columns(header)
            if "name" not in columns:
                report.skipped_rows.append({"tab": tab, "code": "NO_NAME_COLUMN"})
                continue
            defaults = TAB_DEFAULTS.get(tab.lower(), {})
            count = 0
            for index, values in enumerate(rows, start=2):
                if index > MAX_ROWS_PER_TAB:
                    report.conflicts.append({"tab": tab, "code": "TOO_MANY_ROWS"})
                    break
                row = {key: values[col] if col < len(values) else None for key, col in columns.items()}
                if not _is_person(row.get("name")):
                    continue  # blank, or a count/total row under the table
                count += 1
                _apply_row(db, tab, index, row, defaults, year, rounds, seen, report)
            report.tabs[tab] = count
        duplicates = db.execute(select(OutreachRecruiter.linkedin_slug).where(
            OutreachRecruiter.linkedin_slug.is_not(None)).group_by(OutreachRecruiter.linkedin_slug)
            .having(func.count() > 1)).all()
        if duplicates:
            report.conflicts.append({"code": "DUPLICATE_SLUGS", "count": len(duplicates)})
        if dry_run:
            db.rollback()
        else:
            db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        workbook.close()
    return {"dry_run": dry_run, "rows": report.rows, "tabs": report.tabs,
            ("would_create" if dry_run else "created"): report.created, "merged_people": report.merged_people,
            "needs_slug": report.needs_slug, "evidence_without_url": report.evidence_without_url,
            "conflicts": report.conflicts[:50], "skipped": report.skipped_rows,
            "note": "Dry run: nothing was saved. Run again with dry_run=false to import." if dry_run else
            "Imported. Everyone in the sheet is now in the skip list."}
