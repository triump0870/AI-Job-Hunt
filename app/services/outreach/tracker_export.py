"""Write the outreach tracker back out in the existing workbook's layout.

The six tabs keep their own columns, header style and status dropdowns; people found by Job Hunt OS (not in the
original sheet) go into one tab per round; the Summary counts everything with COUNTIF formulas. When the file already
exists, only the tabs this export manages are replaced: a tab it did not create is never deleted. Importing the
exported file again changes nothing.
"""
from __future__ import annotations

import re
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import OutreachInvite, OutreachMessage, OutreachRecruiter, OutreachRound
from app.services.outreach.events import STAGE_LABELS

TRACKER_STATUSES = ["Not contacted", "Invited", "Accepted", "Messaged", "Replied", "Skip"]
INVITATION_STATUSES = ["Pending", "Accepted", "Replied", "Interview", "Withdrawn", "Ignored"]
# tab → (columns, status column header, header fill)
LAYOUTS: dict[str, tuple[list[str], str, str]] = {
    "Invitations": (["#", "Name", "Company", "Location", "Region", "Note sent", "Sent on", "Status",
                     "Next step / notes", "Follow-up message sent", "Follow-up date"], "Status", "1F3864"),
    "Visa-sponsor leads": (["#", "Region", "Recruiter", "LinkedIn profile", "Title", "Company / client",
                            "Role(s) they are hiring for", "Visa / relocation evidence", "Confidence %",
                            "Post age (as of 12 Nov)", "Notes", "Outreach status"], "Outreach status", "1F4E78"),
    "Skipped (<75%)": (["Region", "Recruiter", "LinkedIn profile", "Why skipped"], "", "1F4E78"),
    "Company leads": (["#", "Company", "Region", "Recruiter", "LinkedIn profile", "Headline (evidence)", "Location",
                       "Degree", "Planned action", "Drafted note / message", "Outreach status", "Notes"],
                      "Outreach status", "1F4E78"),
    "Amsterdam leads": (["#", "Company", "Recruiter", "LinkedIn profile", "Headline (evidence)", "Note sent",
                         "Outreach status", "Notes"], "Outreach status", "1F4E78"),
    "NL & DE leads": (["#", "Company", "Country", "Recruiter", "LinkedIn profile", "Headline (evidence)",
                       "Visa sponsorship evidence", "Outreach status", "Notes"], "Outreach status", "1F4E78"),
}
ROUND_COLUMNS = ["#", "Company", "Country", "Recruiter", "LinkedIn profile", "Headline (evidence)",
                 "Visa sponsorship evidence", "Outreach status", "Notes"]
MANAGED = re.compile(r"^(round \d+.*|new leads|summary)$", re.IGNORECASE)


def _invitation_status(recruiter: OutreachRecruiter) -> str:
    if recruiter.outcome == "interview":
        return "Interview"
    if recruiter.outcome == "withdrawn":
        return "Withdrawn"
    if recruiter.stage == "replied":
        return "Replied"
    if recruiter.stage in ("accepted", "messaged"):
        return "Accepted"
    if recruiter.outcome == "ignored":
        return "Ignored"
    return "Pending"


def _sheet_name(text: str) -> str:
    return re.sub(r"[\[\]:*?/\\]", " ", text)[:31].strip()


def _row_index(recruiter: OutreachRecruiter, tab: str) -> int | None:
    for key in recruiter.import_keys or []:
        name, _, row = key.rpartition(":")
        if name == tab and row.isdigit():
            return int(row)
    return None


def _values(db: Session, recruiter: OutreachRecruiter, columns: list[str], number: int, tab: str) -> list:
    company = recruiter.company
    invite = db.scalar(select(OutreachInvite).where(OutreachInvite.recruiter_id == recruiter.id)
                       .order_by(OutreachInvite.id.desc()).limit(1))
    followup = db.scalar(select(OutreachMessage).where(
        OutreachMessage.recruiter_id == recruiter.id, OutreachMessage.kind == "followup",
        OutreachMessage.status == "sent").order_by(OutreachMessage.id.desc()).limit(1))
    status = _invitation_status(recruiter) if tab == "Invitations" else STAGE_LABELS.get(recruiter.stage, "")
    values = {
        "#": number, "Name": recruiter.full_name, "Recruiter": recruiter.full_name,
        "Company": company.name if company else "", "Company / client": company.name if company else "",
        "Country": company.country if company else "", "Location": recruiter.location, "Region": recruiter.region,
        "LinkedIn profile": recruiter.profile_url or "", "Title": recruiter.headline,
        "Headline (evidence)": recruiter.headline, "Degree": recruiter.connection_degree or "",
        "Note sent": (invite.note_text or "") if invite else "",
        "Sent on": invite.sent_at.date().isoformat() if invite and invite.sent_at else "",
        "Status": status, "Outreach status": status,
        "Next step / notes": recruiter.notes, "Notes": recruiter.notes,
        "Follow-up message sent": followup.body if followup and followup.body else "",
        "Follow-up date": followup.sent_at.date().isoformat() if followup and followup.sent_at else "",
        "Why skipped": recruiter.skip_reason or "", "Planned action": "Invite",
    }
    return [values.get(column, "") for column in columns]


def _write_tab(workbook, title: str, columns: list[str], status_column: str, fill: str, rows: list[list],
               choices: list[str]) -> None:
    from openpyxl.styles import Font, PatternFill
    from openpyxl.worksheet.datavalidation import DataValidation

    sheet = workbook.create_sheet(_sheet_name(title))
    sheet.append(columns)
    for cell in sheet[1]:
        cell.font = Font(bold=True, color="FFFFFFFF")
        cell.fill = PatternFill("solid", fgColor=f"FF{fill}")
    for row in rows:
        sheet.append(row)
    if status_column and status_column in columns:
        letter = sheet.cell(row=1, column=columns.index(status_column) + 1).column_letter
        validation = DataValidation(type="list", formula1='"' + ",".join(choices) + '"', allow_blank=True)
        validation.add(f"{letter}2:{letter}{max(2, len(rows) + 1)}")
        sheet.add_data_validation(validation)
    sheet.freeze_panes = "A2"


def _ref(sheet: str, column: str, last: int) -> str:
    quoted = "'" + sheet.replace("'", "''") + "'"
    return f"{quoted}!${column}$2:${column}${max(2, last)}"


def _summary(workbook, written: dict[str, tuple[list[str], str, int]], rounds: list[OutreachRound]) -> None:
    from openpyxl.styles import Font

    sheet = workbook.create_sheet("Summary", 0)
    sheet.append(["LinkedIn recruiter outreach — exported by Job Hunt OS"])
    sheet["A1"].font = Font(bold=True, size=13)
    for tab, (columns, status_column, last) in written.items():
        if not status_column:
            continue
        letter = sheet.cell(row=1, column=columns.index(status_column) + 1).column_letter
        choices = INVITATION_STATUSES if tab == "Invitations" else TRACKER_STATUSES
        sheet.append([])
        sheet.append([f"{tab}: status", "Count"])
        sheet.cell(row=sheet.max_row, column=1).font = Font(bold=True)
        for choice in choices:
            row = sheet.max_row + 1
            sheet.append([choice, f"=COUNTIF({_ref(tab, letter, last)},A{row})"])
    for tab, header in (("Invitations", "Region"), ("Company leads", "Region"), ("NL & DE leads", "Company")):
        if tab not in written:
            continue
        columns, _, last = written[tab]
        letter = sheet.cell(row=1, column=columns.index(header) + 1).column_letter
        values = sorted({str(c.value) for c in workbook[tab][letter][1:] if c.value})
        if not values:
            continue
        sheet.append([])
        sheet.append([f"{tab}: by {header.lower()}", "Count"])
        sheet.cell(row=sheet.max_row, column=1).font = Font(bold=True)
        for value in values[:200]:
            row = sheet.max_row + 1
            sheet.append([value, f"=COUNTIF({_ref(tab, letter, last)},A{row})"])
    if rounds:
        sheet.append([])
        sheet.append(["Update log"])
        sheet.cell(row=sheet.max_row, column=1).font = Font(bold=True)
        for round_ in rounds:
            sheet.append([round_.summary or round_.name])
    sheet.column_dimensions["A"].width = 60


def run(db: Session, path: str, round_ids: list[int] | None = None) -> dict:
    from openpyxl import Workbook, load_workbook

    target = Path(path).expanduser()
    if target.suffix.lower() != ".xlsx":
        raise ValueError("The export path must end in .xlsx")
    if not target.parent.is_dir():
        raise ValueError("The folder for the export does not exist")
    recruiters = list(db.scalars(select(OutreachRecruiter).order_by(OutreachRecruiter.id)).all())
    rounds = list(db.scalars(select(OutreachRound).order_by(OutreachRound.id)).all())
    if round_ids:
        wanted = set(round_ids)
        rounds = [r for r in rounds if r.id in wanted]
    workbook = load_workbook(target) if target.exists() else Workbook()
    created_new = not target.exists()
    for name in list(workbook.sheetnames):
        if name in LAYOUTS or MANAGED.match(name) or (created_new and name == "Sheet"):
            del workbook[name]
    written: dict[str, tuple[list[str], str, int]] = {}
    for tab, (columns, status_column, fill) in LAYOUTS.items():
        members = sorted(((idx, r) for r in recruiters if (idx := _row_index(r, tab)) is not None),
                         key=lambda pair: pair[0])
        rows = [_values(db, r, columns, n, tab) for n, (_, r) in enumerate(members, start=1)]
        choices = INVITATION_STATUSES if tab == "Invitations" else TRACKER_STATUSES
        _write_tab(workbook, tab, columns, status_column, fill, rows, choices)
        written[tab] = (columns, status_column, len(rows) + 1)
    # Everyone not on one of the tracker's own tabs, including people re-imported from an earlier round tab.
    found = [r for r in recruiters if all(_row_index(r, tab) is None for tab in LAYOUTS)]
    by_round: dict[int | None, list[OutreachRecruiter]] = {}
    for recruiter in found:
        invite = db.scalar(select(OutreachInvite).where(OutreachInvite.recruiter_id == recruiter.id)
                           .order_by(OutreachInvite.id.desc()).limit(1))
        by_round.setdefault(invite.round_id if invite else None, []).append(recruiter)
    for round_ in rounds:
        people = by_round.get(round_.id, [])
        if not people:
            continue
        title = _sheet_name(f"Round {round_.id} — {round_.name}")
        rows = [_values(db, r, ROUND_COLUMNS, n, title) for n, r in enumerate(people, start=1)]
        _write_tab(workbook, title, ROUND_COLUMNS, "Outreach status", "1F4E78", rows, TRACKER_STATUSES)
        written[title] = (ROUND_COLUMNS, "Outreach status", len(rows) + 1)
    loose = by_round.get(None, []) + [r for rid, people in by_round.items() if rid is not None
                                      and rid not in {x.id for x in rounds} for r in people]
    if loose and not round_ids:
        rows = [_values(db, r, ROUND_COLUMNS, n, "New leads") for n, r in enumerate(loose, start=1)]
        _write_tab(workbook, "New leads", ROUND_COLUMNS, "Outreach status", "1F4E78", rows, TRACKER_STATUSES)
        written["New leads"] = (ROUND_COLUMNS, "Outreach status", len(rows) + 1)
    _summary(workbook, written, [r for r in rounds if r.summary])
    workbook.save(target)
    return {"path": str(target), "tabs": {name: last - 1 for name, (_, _, last) in written.items()},
            "recruiters": len(recruiters)}
