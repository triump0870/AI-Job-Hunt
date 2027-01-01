"""AI Orchestration API: the system topology, live packets and one job's path, as a read-only projection.

Every endpoint is observational. Nothing here changes a job, a model assignment or a route: editing a worker's model
stays in AI Orchestration → Models (draft → preview → apply → version). The browser never talks to OpenRouter; these
endpoints read the Job Hunt OS database (business tables and Monitoring telemetry) and return metadata only.

Accounts: every view covers the signed-in account only.
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app.auth import CurrentUser, current_user, get_user_db
from app.services import monitoring, orchestration

router = APIRouter(prefix="/api/orchestration")


def orchestration_scope(user: CurrentUser = Depends(current_user),
                        range: str = Query("7d", pattern="^(today|7d|30d|90d)$")) -> orchestration.Scope:
    begin, finish = monitoring.time_range(range, None, None)
    return orchestration.Scope(user_id=user.id, start=begin, end=finish, range_name=range)


ScopeDep = Depends(orchestration_scope)


@router.get("/graph")
def graph(scope: orchestration.Scope = ScopeDep, db: Session = Depends(get_user_db)) -> dict[str, Any]:
    """Topology, current model assignments, node status and summary metrics, edge throughput for the range."""
    return orchestration.graph(db, scope)


@router.get("/live")
def live(scope: orchestration.Scope = ScopeDep, db: Session = Depends(get_user_db)) -> dict[str, Any]:
    """What is in flight now: node queue counts and active packets. The lightweight poll."""
    return orchestration.live(db, scope)


@router.get("/jobs")
def jobs(q: str = Query("", max_length=120), limit: int = Query(20, ge=1, le=50),
         user: CurrentUser = Depends(current_user), db: Session = Depends(get_user_db)) -> dict[str, Any]:
    """The live-job selector: your own jobs by id, title or company."""
    return {"items": orchestration.search_jobs(db, user.id, q, limit)}


@router.get("/jobs/{job_id}")
def job(job_id: int, user: CurrentUser = Depends(current_user), db: Session = Depends(get_user_db)) -> dict[str, Any]:
    """Where one job is now and the path it took: each stage completed, current, waiting, failed or skipped."""
    found = orchestration.job_state(db, job_id, user.id)
    if found is None:
        raise HTTPException(404, "Job not found")
    return found


@router.get("/jobs/{job_id}/trace")
def job_trace(job_id: int, user: CurrentUser = Depends(current_user),
              db: Session = Depends(get_user_db)) -> dict[str, Any]:
    """Workflow, task, LLM, external-call and log events for one job, in timestamp order. Metadata only."""
    found = orchestration.job_trace(db, job_id, user.id)
    if found is None:
        raise HTTPException(404, "Job not found")
    return found


@router.get("/nodes/{node_id}")
def node(node_id: str, scope: orchestration.Scope = ScopeDep, db: Session = Depends(get_user_db)) -> dict[str, Any]:
    """One stage in depth: its assignment, its numbers in the range and recent activity."""
    found = orchestration.node_detail(db, scope, node_id)
    if found is None:
        raise HTTPException(404, "Unknown stage")
    return found


@router.get("/edges/{source}/{target}")
def edge(source: str, target: str, scope: orchestration.Scope = ScopeDep,
         db: Session = Depends(get_user_db)) -> dict[str, Any]:
    """One transition: how many items took it in the range, the split with its siblings, and timing where stored."""
    found = orchestration.edge_detail(db, scope, source, target)
    if found is None:
        raise HTTPException(404, "Unknown transition")
    return found
