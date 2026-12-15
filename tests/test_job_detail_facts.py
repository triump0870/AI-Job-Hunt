"""The job screen's decision facts (workspace.job_facts), rank (workspace.fit_rank) and stepper wording."""
import uuid
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.db import SessionLocal
from app.main import app
from app.mcp import tools as mcp_tools
from app.models import Job
from app.services import domain_classifier as dc
from app.settings import get_settings

client = TestClient(app)

POSTING = ("Lead Python platform teams building services on Kubernetes and AWS. You will own the roadmap for "
           "our data platform, mentor five engineers, and work with product to ship reliably. We look for "
           "experience with FastAPI, distributed systems and a track record of leading delivery.")


@pytest.fixture(autouse=True)
def mock_llm(monkeypatch):
    monkeypatch.setattr(get_settings(), "llm_provider", "mock")


def make_job(url=None, location="Melbourne, Victoria, Australia"):
    tag = uuid.uuid4().hex[:8]
    response = client.post("/api/jobs/from-url", json={
        "url": url or f"https://example.com/jobs/{tag}", "title": "Tech Lead", "company": f"Acme {tag}",
        "location": location, "description": POSTING})
    assert response.status_code == 200, response.text
    return response.json()["job"]["id"]


def set_job(job_id, **values):
    with SessionLocal() as db:
        job = db.get(Job, job_id)
        for key, value in values.items():
            setattr(job, key, value)
        db.commit()


def detail(job_id):
    return client.get(f"/api/jobs/{job_id}").json()


def test_facts_say_what_the_posting_states_and_unknown_stays_unknown():
    job_id = make_job(url=f"https://www.linkedin.com/jobs/view/{uuid.uuid4().int % 10**9}")
    set_job(job_id, remote_type="hybrid", salary_min=None, salary_max=None, compensation=None,
            structured_description={"location_requirements": {"visa_sponsorship": False}})
    facts = detail(job_id)["facts"]
    assert facts["work_mode"] == "hybrid"
    assert facts["salary"] is None, "no salary is ever estimated"
    assert facts["visa_sponsorship"] is False
    assert facts["route"]["who_applies"] == "person" and "LinkedIn" in facts["route"]["label"]

    set_job(job_id, remote_type=None, structured_description={"location_requirements": {"visa_sponsorship": None}})
    facts = detail(job_id)["facts"]
    assert facts["work_mode"] is None and facts["visa_sponsorship"] is None


def test_route_on_the_job_screen_matches_the_mcp_route():
    job_id = make_job(url=f"https://boards.greenhouse.io/acme/jobs/{uuid.uuid4().int % 10**9}")
    facts = detail(job_id)["facts"]
    with SessionLocal() as db:
        mcp = mcp_tools.route(db.get(Job, job_id))
    assert facts["route"]["who_applies"] == mcp["who_applies"]
    assert facts["route"]["label"] == mcp["label"]


def test_rank_reads_as_a_position_and_leaves_out_dismissed_jobs():
    high, low, other = make_job(), make_job(), make_job()
    set_job(high, fit_score=99.5)
    set_job(low, fit_score=0.5)
    set_job(other, fit_score=50.0)
    top, bottom = detail(high)["rank"], detail(low)["rank"]
    assert top["position"] < bottom["position"] and top["of"] == bottom["of"]
    assert top["better_than_pct"] > bottom["better_than_pct"]

    set_job(other, status="dismissed")
    assert detail(low)["rank"]["of"] == bottom["of"] - 1, "a dismissed job does not count"
    set_job(high, fit_score=None)
    assert detail(high)["rank"] is None


def test_stepper_never_hides_a_tailored_version_and_names_no_action_for_later_steps():
    job_id = make_job()
    steps = {s["label"]: s for s in detail(job_id)["wizard"]}
    assert steps["Applied"]["meta"] == "not yet"
    assert "rank_pct" not in detail(job_id)


def test_domain_reason_is_shortened_at_a_word_and_keeps_its_skills():
    decision = SimpleNamespace(reason="word " * 120, matched_skills=["python", "aws", "kubernetes", "terraform"],
                               classification=dc.MATCH, evidence=[])
    text = dc.kept_reason(decision)
    assert len(text) <= dc.REASON_LIMIT
    assert text.endswith("Skills: python, aws, kubernetes, terraform."), text[-60:]
    assert "…" in text
    short = SimpleNamespace(reason="Fits the target roles.", matched_skills=[], classification=dc.MATCH, evidence=[])
    assert dc.kept_reason(short) == "AI check (matches): Fits the target roles."
