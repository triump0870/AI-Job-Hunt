"""Shared helpers for the recruiter outreach tests: accounts, MCP calls, and a synthetic tracker workbook with the
same seven-tab layout as the real one (no real people)."""
from __future__ import annotations

from app.db import SessionLocal
from app.mcp import tools
from app.mcp.server import run_tool
from app.services.outreach import config
from tests.conftest import make_user

PITCH = {"headline": "AI Engineer (11+ yrs): LLM agents, RAG & MCP on Python/Go, AWS/K8s",
         "roles": "Senior/Staff/Lead backend, data & AI", "home": "India", "sender": "Rohan"}


def session(user_id: int):
    db = SessionLocal()
    db.info["user_id"] = user_id
    return db


def call(user_id: int, name: str, /, **arguments):
    return run_tool(SessionLocal, user_id, name, getattr(tools, name), arguments)


def account(pitch: bool = True) -> int:
    user_id = make_user(SessionLocal)
    if pitch:
        with session(user_id) as db:
            config.save(db, {"note": dict(PITCH)})
    return user_id


def profile(slug: str, name: str, headline: str, current: str = "", location: str = "Amsterdam, Netherlands",
            degree: str = "2nd") -> dict:
    return {"name": name, "profile_url": f"https://www.linkedin.com/in/{slug}/", "headline": headline,
            "current_line": current, "location": location, "degree": degree}


def write_tracker(path) -> dict[str, int]:
    """A workbook shaped like Recruiter_Outreach_Tracker.xlsx. Returns the data rows per tab."""
    from openpyxl import Workbook
    from openpyxl.worksheet.datavalidation import DataValidation

    wb = Workbook()
    wb.remove(wb.active)
    inv = wb.create_sheet("Invitations")
    inv.append(["#", "Name", "Company", "Location", "Region", "Note sent", "Sent on", "Status", "Next step / notes",
                "Follow-up message sent", "Follow-up date"])
    inv.append([1, "Ada Lovelace", "Analytical Engines", "London", "Europe", "Hi Ada, keen on AI roles.",
                "2026-10-30", "Pending", "Wait", None, None])
    inv.append([2, "Grace Hopper", "Cobol Co", "Dubai", "UAE", "Hi Grace, keen on AI roles.", "2026-11-01",
                "Accepted", "Follow up", "Hi Grace, thanks for connecting! Happy to send my CV.", "2026-11-03"])
    inv.append([3, "Alan Turing", "Backbase", "Amsterdam", "Europe", "Hi Alan", "2026-11-01", "Interview",
                "Call booked", None, None])
    inv.append([4, "Edsger Dijkstra", "Shortest Path NV", "Eindhoven", "Europe", "Hi Edsger", "2026-11-01",
                "Ignored", "", None, None])
    dv = DataValidation(type="list", formula1='"Pending,Accepted,Replied,Interview,Withdrawn,Ignored"')
    dv.add("H2:H5")
    inv.add_data_validation(dv)

    summary = wb.create_sheet("Summary")
    summary.append(["LinkedIn recruiter outreach — 30 Oct to 1 Nov 2026"])
    summary.append([])
    summary.append(["Status", "Count"])
    summary.append(["Pending", "=COUNTIF(Invitations!$H$2:$H$5,A4)"])
    summary.append(["Updated 1 Nov 2026: batch 2 sent to Europe"])
    summary.append(["Updated 30 Nov 2026: new NL & DE leads tab"])

    visa = wb.create_sheet("Visa-sponsor leads")
    visa.append(["#", "Region", "Recruiter", "LinkedIn profile", "Title", "Company / client",
                 "Role(s) they are hiring for", "Visa / relocation evidence", "Confidence %",
                 "Post age (as of 12 Nov)", "Notes", "Outreach status"])
    visa.append([1, "Thailand", "Somchai Dee", "https://www.linkedin.com/in/somchai-dee/", "Tech Recruiter",
                 "Agoda", "Backend", "Relocation package in post", 85, "3 days", "", "Messaged"])
    visa.append([None, "Count by region", None, None])
    visa.append([None, "Thailand", "=COUNTIF($B$2:$B$2,B4)", None])
    visa.append([None, "Total", 1, None])

    skipped = wb.create_sheet("Skipped (<75%)")
    skipped.append(["Region", "Recruiter", "LinkedIn profile", "Why skipped"])
    skipped.append(["Japan", "Kenji Sato", "https://www.linkedin.com/in/kenji-sato/", "No visa evidence"])

    company = wb.create_sheet("Company leads")
    company.append(["#", "Company", "Region", "Recruiter", "LinkedIn profile", "Headline (evidence)", "Location",
                    "Degree", "Planned action", "Drafted note / message", "Outreach status", "Notes"])
    company.append([1, "Agoda", "APAC", "Somchai Dee", "https://www.linkedin.com/in/Somchai-Dee", "Tech Recruiter",
                    "Bangkok, Thailand", "2nd", "Invite", "Hi", "Invited", ""])
    company.append([2, "Bletchley BV", "Europe", "Joan Clarke", "https://www.linkedin.com/in/joan-clarke/",
                    "Talent Partner", "Amsterdam", "2nd", "Invite", "", "Not contacted", ""])

    ams = wb.create_sheet("Amsterdam leads")
    ams.append(["#", "Company", "Recruiter", "LinkedIn profile", "Headline (evidence)", "Note sent", "Outreach status",
                "Notes"])
    ams.append([1, "Coolblue", "Femke Jansen", "https://www.linkedin.com/in/femke-jansen/", "Tech Recruiter",
                "Hi Femke, keen on AI roles at Coolblue.", "Invited", "Invite with note sent 18 Nov"])
    ams.append([2, "Coolblue", "Sanne Vries", "https://www.linkedin.com/in/sanne-vries/", "Recruiter", "",
                "Skip", "LinkedIn requires her email address"])

    nlde = wb.create_sheet("NL & DE leads")
    nlde.append(["#", "Company", "Country", "Recruiter", "LinkedIn profile", "Headline (evidence)",
                 "Visa sponsorship evidence", "Outreach status", "Notes"])
    nlde.append([1, "SAP", "Germany", "Lena Müller", "https://www.linkedin.com/in/lena-m%C3%BCller/",
                 "Tech Talent Acquisition", "Blue Card jobs listed", "Invited", "Invite (no note) sent 30 Nov"])
    nlde.append([2, "Backbase", "Netherlands", "Pieter Bakker", "https://www.linkedin.com/in/pieter-bakker/",
                 "Senior Tech Recruiter", "IND register", "Invited", "Invite (no note) sent 30 Nov"])
    nlde.append([3, "Backbase", "Netherlands", "Alan Turing", "https://www.linkedin.com/in/alan-turing/",
                 "Recruiter", "IND register", "Invited", "Invite (no note) sent 30 Nov"])
    wb.save(path)
    return {"Invitations": 4, "Visa-sponsor leads": 1, "Skipped (<75%)": 1, "Company leads": 2,
            "Amsterdam leads": 2, "NL & DE leads": 3}
