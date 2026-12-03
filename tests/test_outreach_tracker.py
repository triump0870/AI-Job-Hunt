"""Importing the existing outreach spreadsheet and exporting it back in the same layout.

CI uses a synthetic workbook with the real tracker's seven-tab layout. The real file holds other people's details, so
it is never committed: its test runs only when OUTREACH_TRACKER_PATH points at it, and is reported as skipped otherwise.
"""
import os
from pathlib import Path

import pytest
from sqlalchemy import func, select

from app.models import OutreachEvent, OutreachInvite, OutreachMessage, OutreachRecruiter
from tests.outreach_support import account, call, session, write_tracker


def snapshot(user_id):
    with session(user_id) as db:
        people = [(r.id, r.stage, r.outcome, r.linkedin_slug, r.company_id, r.notes, tuple(r.import_keys or []))
                  for r in db.scalars(select(OutreachRecruiter).order_by(OutreachRecruiter.id))]
        counts = tuple(db.scalar(select(func.count(m.id))) for m in (OutreachInvite, OutreachMessage, OutreachEvent))
    return people, counts


def test_import_reads_every_tab_merges_people_and_flags_missing_links(tmp_path):
    path = tmp_path / "tracker.xlsx"
    expected = write_tracker(path)
    user_id = account()
    dry = call(user_id, "outreach_import_tracker", path=str(path))
    assert dry["ok"] and dry["dry_run"] and dry["tabs"] == expected
    assert snapshot(user_id)[0] == []  # a dry run saves nothing

    done = call(user_id, "outreach_import_tracker", path=str(path), dry_run=False)
    assert done["rows"] == sum(expected.values())
    assert done["created"]["rounds"] == 2  # one per dated "Updated …" line
    assert done["merged_people"] >= 2  # Somchai on two tabs; Alan Turing (Invitations, no link) on NL & DE
    with session(user_id) as db:
        slugs = db.scalars(select(OutreachRecruiter.linkedin_slug).where(
            OutreachRecruiter.linkedin_slug.is_not(None))).all()
        assert len(slugs) == len(set(slugs))
        people = {r.full_name: r for r in db.scalars(select(OutreachRecruiter))}
        assert people["Somchai Dee"].stage == "messaged"  # the most advanced of Messaged / Invited
        assert people["Alan Turing"].linkedin_slug == "alan-turing" and people["Alan Turing"].outcome == "interview"
        assert people["Lena Müller"].linkedin_slug == "lena-müller"
        assert people["Ada Lovelace"].needs_slug and people["Ada Lovelace"].stage == "invited"
        assert people["Grace Hopper"].stage == "messaged"
        assert people["Edsger Dijkstra"].stage == "invited" and people["Edsger Dijkstra"].outcome == "ignored"
        assert people["Kenji Sato"].stage == "skip" and people["Sanne Vries"].stage == "skip"
        assert people["Joan Clarke"].stage == "not_contacted"
        nl_de = [people[n] for n in ("Lena Müller", "Pieter Bakker")]
        assert all(r.stage == "invited" for r in nl_de)
        invite = db.scalar(select(OutreachInvite).where(OutreachInvite.recruiter_id == people["Pieter Bakker"].id))
        assert invite.with_note is False and invite.sent_at.day == 30
        femke = db.scalar(select(OutreachInvite).where(OutreachInvite.recruiter_id == people["Femke Jansen"].id))
        assert femke.with_note is True
    skip = call(user_id, "outreach_get_skip_list")
    assert {"alan-turing", "femke-jansen", "kenji-sato", "somchai-dee"} <= set(skip["slugs"])
    assert "joan-clarke" not in skip["slugs"]
    assert "Ada Lovelace" in [p["full_name"] for p in skip["names_without_slug"]]


def test_reimporting_the_tracker_or_its_export_changes_nothing(tmp_path):
    path = tmp_path / "tracker.xlsx"
    write_tracker(path)
    user_id = account()
    call(user_id, "outreach_import_tracker", path=str(path), dry_run=False)
    before = snapshot(user_id)
    again = call(user_id, "outreach_import_tracker", path=str(path), dry_run=False)
    assert set(again["created"].values()) == {0}
    assert snapshot(user_id) == before

    exported = tmp_path / "export.xlsx"
    result = call(user_id, "outreach_export_tracker", path=str(exported))
    assert result["ok"] and result["tabs"]["NL & DE leads"] == 3
    reimport = call(user_id, "outreach_import_tracker", path=str(exported), dry_run=False)
    assert set(reimport["created"].values()) == {0}
    assert snapshot(user_id) == before


def test_export_keeps_the_layout_dropdowns_and_formulas_and_other_tabs(tmp_path):
    from openpyxl import load_workbook

    path = tmp_path / "tracker.xlsx"
    write_tracker(path)
    user_id = account()
    call(user_id, "outreach_import_tracker", path=str(path), dry_run=False)
    target = tmp_path / "out.xlsx"
    from openpyxl import Workbook

    keep = Workbook()
    keep.active.title = "My own notes"
    keep.active["A1"] = "do not delete"
    keep.save(target)
    call(user_id, "outreach_export_tracker", path=str(target))

    wb = load_workbook(target)
    assert {"Invitations", "Visa-sponsor leads", "Skipped (<75%)", "Company leads", "Amsterdam leads",
            "NL & DE leads", "Summary", "My own notes"} <= set(wb.sheetnames)
    assert wb["My own notes"]["A1"].value == "do not delete"
    invitations = wb["Invitations"]
    assert [c.value for c in invitations[1]][:8] == ["#", "Name", "Company", "Location", "Region", "Note sent",
                                                    "Sent on", "Status"]
    header = invitations["A1"]
    assert header.font.b and header.fill.fgColor.rgb == "FF1F3864"
    lists = [dv.formula1 for dv in invitations.data_validations.dataValidation]
    assert '"Pending,Accepted,Replied,Interview,Withdrawn,Ignored"' in lists
    nl = wb["NL & DE leads"]
    assert '"Not contacted,Invited,Accepted,Messaged,Replied,Skip"' in [
        dv.formula1 for dv in nl.data_validations.dataValidation]
    formulas = [c.value for row in wb["Summary"].iter_rows() for c in row if isinstance(c.value, str)
                and c.value.startswith("=")]
    assert formulas and all(f.startswith("=COUNTIF(") and "#" not in f for f in formulas)
    assert any("'NL & DE leads'!$H$2:$H$4" in f for f in formulas)


def test_a_new_round_gets_its_own_tab(tmp_path):
    from openpyxl import load_workbook

    from tests.outreach_support import profile

    user_id = account()
    saved = call(user_id, "outreach_save_search_results", company="Adyen", country="NL", query="tech recruiter Adyen",
                 results=[profile("adyen-tr", "Noor Adyen", "Tech Recruiter at Adyen")])
    round_ = call(user_id, "outreach_create_round", name="NL & DE — 30 Nov")
    call(user_id, "outreach_queue_invites", round_id=round_["round_id"],
         recruiter_ids=[saved["results"][0]["recruiter_id"]])
    target = tmp_path / "out.xlsx"
    call(user_id, "outreach_export_tracker", path=str(target))
    wb = load_workbook(target)
    tab = next(n for n in wb.sheetnames if n.startswith(f"Round {round_['round_id']}"))
    assert wb[tab]["D2"].value == "Noor Adyen"


@pytest.mark.skipif(not os.environ.get("OUTREACH_TRACKER_PATH"), reason="OUTREACH_TRACKER_PATH is not set")
def test_real_tracker_imports_every_person_without_duplicate_slugs():
    path = Path(os.environ["OUTREACH_TRACKER_PATH"]).expanduser()
    user_id = account()
    result = call(user_id, "outreach_import_tracker", path=str(path), dry_run=False)
    assert result["ok"], result
    assert result["tabs"]["Invitations"] == 125 and result["tabs"]["NL & DE leads"] == 89
    assert not [c for c in result["conflicts"] if c["code"] == "DUPLICATE_SLUGS"]
    with session(user_id) as db:
        stages = dict(db.execute(select(OutreachRecruiter.stage, func.count()).group_by(OutreachRecruiter.stage)).all())
        nl_de = db.scalars(select(OutreachRecruiter).where(
            OutreachRecruiter.import_keys.contains("NL & DE leads"))).all()
    assert all(r.stage in ("invited", "accepted", "messaged", "replied") for r in nl_de)
    assert stages.get("not_contacted", 0) < 20
    rerun = call(user_id, "outreach_import_tracker", path=str(path), dry_run=False)
    assert set(rerun["created"].values()) == {0}


def test_people_reimported_from_a_round_tab_stay_in_the_next_export(tmp_path):
    from openpyxl import load_workbook

    from tests.outreach_support import profile

    user_id = account()
    saved = call(user_id, "outreach_save_search_results", company="Adyen", country="NL", query="tech recruiter Adyen",
                 results=[profile("adyen-tr2", "Noor Adyen", "Tech Recruiter at Adyen")])
    round_ = call(user_id, "outreach_create_round", name="Round trip")
    call(user_id, "outreach_queue_invites", round_id=round_["round_id"],
         recruiter_ids=[saved["results"][0]["recruiter_id"]])
    target = tmp_path / "out.xlsx"
    call(user_id, "outreach_export_tracker", path=str(target))
    call(user_id, "outreach_import_tracker", path=str(target), dry_run=False)  # adds the round tab's import key
    call(user_id, "outreach_export_tracker", path=str(target))
    wb = load_workbook(target)
    tab = next(n for n in wb.sheetnames if n.startswith(f"Round {round_['round_id']}"))
    assert wb[tab]["D2"].value == "Noor Adyen"
