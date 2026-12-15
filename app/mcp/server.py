"""The Job Hunt OS MCP server: approved tools only, each run in a session bound to the token's account and audited."""
from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Annotated, Any

from mcp.server.mcpserver import MCPServer
from pydantic import Field
from sqlalchemy.orm import Session

from app.mcp import tools
from app.mcp.outreach_tools import OUTREACH_TOOL_NAMES
from app.models import CONVERSATION_ACTION_STATUSES
from app.prompts.mcp_application import build_mcp_application_prompt
from app.prompts.mcp_followup import build_mcp_followup_prompt
from app.prompts.mcp_outreach import build_mcp_outreach_prompt
from app.prompts.mcp_review import build_mcp_review_prompt
from app.prompts.mcp_tailoring import MCP_SERVER_INSTRUCTIONS, build_mcp_tailoring_prompt
from app.services import conversation_actions

log = logging.getLogger("jobhunt.mcp")

SessionFactory = Callable[[], Session]
# Every tool the server exposes. Anything else (SQL, files, shell, settings, keys) is deliberately absent.
TOOL_NAMES = ("list_jobs_for_tailoring", "get_tailoring_context", "save_tailored_resume", "save_bulk_tailored_resumes",
              "list_jobs_for_review", "get_review_context", "save_review", "save_bulk_reviews",
              "get_bulk_operation_status", "list_jobs_for_application", "get_job_packet",
              "search_application_knowledge", "request_human_answer", "begin_application_submission",
              "release_application_claim", "record_application_result", "find_jobs", "get_job_documents",
              "list_followups_due", "save_followup_draft", "record_followup_sent", "skip_followup",
              "add_job", "add_jobs_bulk", "update_job", "archive_job",
              "list_model_sources", "search_models", "suggest_models", "get_model_details") + OUTREACH_TOOL_NAMES
# Read-only tools about models, not about any job, application or follow-up: audited with no entity.
NO_ENTITY_TOOLS = ("get_bulk_operation_status", "search_application_knowledge", "list_model_sources",
                   "search_models", "suggest_models", "get_model_details")

OUTREACH_ENTITIES = (("invite_id", "outreach_invite"), ("message_id", "outreach_message"),
                     ("recruiter_id", "outreach_recruiter"), ("round_id", "outreach_round"))

Country = Annotated[str, Field(description="Country code from Settings → Outreach, e.g. NL or DE")]
CompanyRef = Annotated[int | str, Field(description="An outreach company_id, or the company's name")]
JobIds = Annotated[list[int], Field(description="Job IDs from list_jobs_for_tailoring or list_jobs_for_review")]
Providers = Annotated[str | list[str] | None, Field(description=(
    "Platforms, e.g. openrouter, groq, ollama (cloud and local), ollama_cloud, ollama_local, openai, anthropic, "
    "gemini, gateway"))]


def run_tool(sessions: SessionFactory, user_id: int, name: str, handler: Callable[..., dict[str, Any]],
             arguments: dict[str, Any]) -> dict[str, Any]:
    """Run one tool for the account, turn failures into safe messages, and record it in the audit trail."""
    with sessions() as db:
        db.info["user_id"] = user_id
        try:
            result = handler(db, **arguments)
        except tools.ToolError as exc:
            db.rollback()
            result = {"ok": False, "error": str(exc)}
        except Exception:
            db.rollback()
            log.exception("MCP tool %s failed", name)
            result = {"ok": False, "error": "Job Hunt OS could not complete this request; see the MCP server log"}
        try:
            items = result.get("results")
            job_id = arguments.get("job_id") or next(
                (a.get("job_id") for a in arguments.values() if isinstance(a, dict)), None)
            entity_type = None if name in NO_ENTITY_TOOLS else "job"
            if name == "add_job" and isinstance(result.get("job_id"), int):
                job_id = result["job_id"]  # the job it added, or the saved job it found
            if not isinstance(job_id, int):
                # Follow-up tools name a follow-up or an application, never a job.
                entity_type, job_id = next(((kind, arguments[key]) for key, kind in
                                            (("followup_id", "followup"), ("application_id", "application"))
                                            if isinstance(arguments.get(key), int)), (entity_type, job_id))
            if name.startswith("outreach_"):
                # Outreach tools act on a recruiter, an invite, a message or a round, never on a job.
                entity_type, job_id = next(((kind, arguments[key]) for key, kind in OUTREACH_ENTITIES
                                            if isinstance(arguments.get(key), int)), ("outreach", None))
            outcome = result.get("status")
            status = ("ERROR" if not result.get("ok") else outcome if outcome in CONVERSATION_ACTION_STATUSES
                      else "OK")
            summary = ({"saved": result.get("saved"), "rejected": result.get("rejected"),
                        "items": [{"job_id": r.get("job_id"), "status": r.get("status"),
                                   "decision": r.get("decision"),
                                   "codes": sorted({e["code"] for e in r.get("errors") or []}),
                                   **({"id": next((r.get(k) for k in ("recruiter_id", "invite_id", "message_id")
                                                   if isinstance(r.get(k), int)), None)}
                                      if name.startswith("outreach_") else {})} for r in items]}
                       if items is not None else {"error": result["error"]} if not result.get("ok")
                       else {"outcome": outcome} if isinstance(outcome, str)
                       else {"count": result.get("count", len(result.get("jobs") or []))})
            conversation_actions.record(
                db, tool_name=name, arguments=arguments, result_status=status,
                entity_type=entity_type,
                entity_id=job_id if isinstance(job_id, int) else None,
                operation_id=result.get("operation_id") if items is not None else None, result_summary=summary)
        except Exception:  # auditing never hides the tool's answer
            db.rollback()
            log.exception("Could not record MCP action %s", name)
    return result


def build_server(user_id: int, sessions: SessionFactory | None = None) -> MCPServer:
    if sessions is None:
        from app.db import SessionLocal

        sessions = SessionLocal
    server = MCPServer("job-hunt-os", instructions=MCP_SERVER_INSTRUCTIONS)

    def call(name: str, /, **arguments: Any) -> dict[str, Any]:  # a tool may take its own `name`
        return run_tool(sessions, user_id, name, getattr(tools, name), arguments)

    @server.tool()
    def list_jobs_for_tailoring(
            minimum_fit_score: Annotated[float | None, Field(description="Only jobs with at least this fit score (0-100)")] = None,
            posted_after: Annotated[str | None, Field(description="ISO date, e.g. 2026-09-01")] = None,
            location: Annotated[str | None, Field(description="Substring of the job location")] = None,
            company: Annotated[str | None, Field(description="Substring of the company name")] = None,
            limit: Annotated[int, Field(description="Maximum jobs to return (default 10, capped by MCP_BULK_TAILOR_LIMIT)")] = 10,
    ) -> dict[str, Any]:
        """Jobs waiting for tailoring, highest fit score first, as compact metadata."""
        return call("list_jobs_for_tailoring", minimum_fit_score=minimum_fit_score, posted_after=posted_after,
                    location=location, company=company, limit=limit)

    @server.tool()
    def get_tailoring_context(job_ids: JobIds) -> dict[str, Any]:
        """Compact tailoring context: candidate profile, active resume, and per job the description, fit analysis,
        relevant verified evidence (with IDs), recommended focus and resume gaps."""
        return call("get_tailoring_context", job_ids=job_ids)

    @server.tool()
    def save_tailored_resume(
            result: Annotated[dict[str, Any], Field(description="One tailored result (see save_bulk_tailored_resumes)")],
    ) -> dict[str, Any]:
        """Validate and save one tailored resume as a new version. The master resume is never changed."""
        return call("save_tailored_resume", result=result)

    @server.tool()
    def save_bulk_tailored_resumes(
            results: Annotated[list[dict[str, Any]], Field(description=(
                "Tailored results: {job_id, summary, skills_order, experience_sections: [{role_index, bullets: "
                "[{text, evidence_ids}]}], resume_bullets: [{text, evidence_ids}], cover_letter, "
                "screening_answer_drafts}"))],
    ) -> dict[str, Any]:
        """Validate and save tailored resumes. Each item is saved or rejected with validation errors on its own."""
        return call("save_bulk_tailored_resumes", results=results)

    @server.tool()
    def list_jobs_for_review(
            minimum_fit_score: Annotated[float | None, Field(description="Only jobs with at least this fit score")] = None,
            limit: Annotated[int, Field(description="Maximum jobs (default 20, capped by MCP_BULK_REVIEW_LIMIT)")] = 20,
    ) -> dict[str, Any]:
        """Tailored applications whose latest version has not been reviewed yet."""
        return call("list_jobs_for_review", minimum_fit_score=minimum_fit_score, limit=limit)

    @server.tool()
    def get_review_context(job_ids: JobIds) -> dict[str, Any]:
        """Compact review context: job description, candidate profile and policy, verified evidence, fit analysis
        and the tailored resume."""
        return call("get_review_context", job_ids=job_ids)

    @server.tool()
    def save_review(
            review: Annotated[dict[str, Any], Field(description="One review (see save_bulk_reviews)")],
    ) -> dict[str, Any]:
        """Validate and save one review. Job Hunt OS decides the resulting state."""
        return call("save_review", review=review)

    @server.tool()
    def save_bulk_reviews(
            reviews: Annotated[list[dict[str, Any]], Field(description=(
                "Reviews: {job_id, tailored_resume_version, review_score 0-100, confidence 0-1, unsupported_claims, "
                "missing_requirements, overstated_claims, risks, recommendation: PASS | RETAILOR | SKIP}"))],
    ) -> dict[str, Any]:
        """Validate and save reviews. Job Hunt OS re-runs its evidence checks and decides each job's state."""
        return call("save_bulk_reviews", reviews=reviews)

    @server.tool()
    def get_bulk_operation_status(
            operation_id: Annotated[str | None, Field(description="An operation_id from a bulk save; omit for the latest")] = None,
    ) -> dict[str, Any]:
        """What a bulk save stored or rejected, with each job's current status."""
        return call("get_bulk_operation_status", operation_id=operation_id)

    @server.tool()
    def list_jobs_for_application(
            reviewer_score_above: Annotated[float | None, Field(description=(
                "Only packets whose approved resume the reviewer scored above this (default and minimum 60)"))] = None,
            company: Annotated[str | None, Field(description="Substring of the company name")] = None,
            include_blocked: Annotated[bool, Field(description=(
                "Also list jobs whose last attempt stopped at a blocker that is still open"))] = False,
            offset: Annotated[int, Field(description="Jobs to skip: next_offset from the previous page")] = 0,
            limit: Annotated[int, Field(description="Page size (default 20, capped by MCP_APPLICATION_PAGE_LIMIT)")] = 20,
            who_applies: Annotated[str | None, Field(description=(
                "Only jobs Claude may submit (claude) or only those the candidate submits (person)"))] = None,
    ) -> dict[str, Any]:
        """Approved jobs not applied to yet whose approved resume scored above 60 in review, best reviewed first,
        with each job's application URL and route: its ATS and who applies (claude, or person for LinkedIn, Indeed,
        Ashby and anything Job Hunt OS cannot drive). Jobs already applied to under another posting are left out."""
        return call("list_jobs_for_application", reviewer_score_above=reviewer_score_above, company=company,
                    include_blocked=include_blocked, offset=offset, limit=limit, who_applies=who_applies)

    @server.tool()
    def get_job_packet(
            job_id: Annotated[int, Field(description="A job_id from list_jobs_for_application")],
            formats: Annotated[list[str] | None, Field(description="Files to render: pdf, docx (default both)")] = None,
            include_content: Annotated[bool, Field(description=(
                "Also return each file base64-encoded (default false: use the local path to upload it)"))] = False,
            cover_letter_files: Annotated[bool, Field(description=(
                "Also write the approved cover letter as PDF and DOCX files (default true; none when it is empty)"))] = True,
    ) -> dict[str, Any]:
        """The approved resume version for a job, its cover letter, its route (who applies), and the resume and
        cover letter as uploadable PDF and DOCX files written to a local folder, each tagged with its role. Refused
        for a job that is not ready to apply to."""
        return call("get_job_packet", job_id=job_id, formats=formats, include_content=include_content,
                    cover_letter_files=cover_letter_files)

    @server.tool()
    def find_jobs(
            job_id: Annotated[int | None, Field(description="One job's ID")] = None,
            query: Annotated[str | None, Field(description="Part of the company name or job title (any case)")] = None,
            stage: Annotated[str | None, Field(description=(
                "Only jobs with this status (e.g. tailored, approved, applied) or workflow state (e.g. REVIEWED)"))] = None,
            limit: Annotated[int, Field(description="Maximum jobs (default 10, capped by MCP_APPLICATION_PAGE_LIMIT)")] = 10,
    ) -> dict[str, Any]:
        """Find jobs by ID or by company/title at any stage, newest first: status, fit score, tailored versions,
        the latest version's reviewer score, whether it is approved or applied, and its application URL. Needs a
        job_id or a query. Returns no descriptions or resume text."""
        return call("find_jobs", job_id=job_id, query=query, stage=stage, limit=limit)

    @server.tool()
    def get_job_documents(
            job_id: Annotated[int, Field(description="A job_id from find_jobs")],
            formats: Annotated[list[str] | None, Field(description="Files to render: pdf, docx (default both)")] = None,
            include_content: Annotated[bool, Field(description=(
                "Also return each file base64-encoded (default false)"))] = False,
    ) -> dict[str, Any]:
        """A job's resume and cover letter at any stage after tailoring: the approved packet when there is one, else
        the latest tailored version (status TAILORED or REVIEWED). Unapproved files are drafts, written to a drafts
        folder; may_submit is true only for a packet ready to apply to. Never upload a draft to an application."""
        return call("get_job_documents", job_id=job_id, formats=formats, include_content=include_content)

    @server.tool()
    def search_application_knowledge(
            question: Annotated[str, Field(description="The application form question, as the form words it")],
            limit: Annotated[int, Field(description="Most sources of each kind to return (default 5, max 20)")] = 5,
    ) -> dict[str, Any]:
        """Search saved answers, the verified Evidence Bank and the profile for an ATS question. Returns sourced
        candidates and a status: ANSWERED, NEEDS_CONFIRMATION, PENDING_HUMAN, SUPPORTED or UNKNOWN."""
        return call("search_application_knowledge", question=question, limit=limit)

    @server.tool()
    def request_human_answer(
            job_id: Annotated[int, Field(description="The job whose application form asked the question")],
            question: Annotated[str, Field(description="The question exactly as the form words it")],
            answer_options: Annotated[list[str] | None, Field(description=(
                "The choices the form offers, in its order (omit for free text)"))] = None,
            answer_type: Annotated[str | None, Field(description="text, boolean, choice or number")] = None,
            category: Annotated[str, Field(description=(
                "general, work_authorization, compensation, notice_period, relocation or demographic"))] = "general",
            sensitive: Annotated[bool, Field(description="True for demographic, identity or legal questions")] = False,
            required: Annotated[bool | None, Field(description="Whether the form requires an answer")] = None,
            field_label: Annotated[str | None, Field(description="The form field's label, if it differs")] = None,
            note: Annotated[str | None, Field(description="Anything the candidate should know to answer it")] = None,
    ) -> dict[str, Any]:
        """Save a question nobody has answered yet for the candidate to answer in the Knowledge bank, with the job
        and the form's options. Returns the question_id to pass to record_application_result."""
        return call("request_human_answer", job_id=job_id, question=question, answer_options=answer_options,
                    answer_type=answer_type, category=category, sensitive=sensitive, required=required,
                    field_label=field_label, note=note)

    @server.tool()
    def begin_application_submission(
            job_id: Annotated[int, Field(description="The job you are about to submit")],
    ) -> dict[str, Any]:
        """Call immediately before pressing the form's final submit button. Reserves the posting (and every other
        saved posting of the same job) for this one submission and returns a claim_token; press submit only when
        status is CLAIMED. Any other status (CLAIM_CONFLICT, UNCERTAIN, DUPLICATE, NOT_READY) means do not submit."""
        return call("begin_application_submission", job_id=job_id)

    @server.tool()
    def release_application_claim(
            job_id: Annotated[int, Field(description="The job you claimed")],
            claim_token: Annotated[str, Field(description="The claim_token begin_application_submission returned")],
            reason: Annotated[str, Field(description="Why nothing was submitted, in a sentence")],
    ) -> dict[str, Any]:
        """Free a claimed job when nothing was submitted. Never call it when the submission may have gone through:
        leave that for the candidate to resolve."""
        return call("release_application_claim", job_id=job_id, claim_token=claim_token, reason=reason)

    @server.tool()
    def record_application_result(
            job_id: Annotated[int, Field(description="The job applied to")],
            outcome: Annotated[str, Field(description="submitted (the portal confirmed it) or blocked")],
            confirmation_id: Annotated[str | None, Field(description="The reference the portal showed, if any")] = None,
            blocker_reason: Annotated[str | None, Field(description=(
                "For blocked: captcha, login_required, account_required, needs_human_answer, missing_document, "
                "posting_closed, form_error or other"))] = None,
            detail: Annotated[str | None, Field(description="What happened, in a sentence")] = None,
            question_ids: Annotated[list[int] | None, Field(description=(
                "For needs_human_answer: the question_ids from request_human_answer"))] = None,
            claim_token: Annotated[str | None, Field(description=(
                "The claim_token begin_application_submission returned for this job"))] = None,
    ) -> dict[str, Any]:
        """Record a confirmed submission (once: a job already applied to is never recorded again) or the blocker
        that stopped it. Pass the claim_token from begin_application_submission."""
        return call("record_application_result", job_id=job_id, outcome=outcome, confirmation_id=confirmation_id,
                    blocker_reason=blocker_reason, detail=detail, question_ids=question_ids,
                    claim_token=claim_token)

    @server.tool()
    def list_followups_due(
            within_days: Annotated[int, Field(description="Due within this many days (default 3; 0 = due now or overdue)")] = 3,
            limit: Annotated[int, Field(description="Maximum follow-ups (default 20, at most 50)")] = 20,
    ) -> dict[str, Any]:
        """Follow-ups due on submitted applications, soonest first: the saved draft (or needs_draft when none was
        written yet), the job, the recruiters, the follow-ups already sent, and employer_replied (when true, do not
        follow up). Never sends anything."""
        return call("list_followups_due", within_days=within_days, limit=limit)

    @server.tool()
    def save_followup_draft(
            application_id: Annotated[int, Field(description="The application_id from list_followups_due")],
            text: Annotated[str, Field(description="The full message, 1-5000 characters")],
            channel: Annotated[str, Field(description="email, linkedin or other")] = "email",
    ) -> dict[str, Any]:
        """Save (or replace) the application's follow-up draft. Saving sends nothing: show the candidate the draft
        and send it only after they explicitly say yes."""
        return call("save_followup_draft", application_id=application_id, text=text, channel=channel)

    @server.tool()
    def record_followup_sent(
            followup_id: Annotated[int, Field(description="The followup_id of the draft that was sent")],
            sent_text: Annotated[str | None, Field(description="The text really sent (default: the saved draft)")] = None,
            channel: Annotated[str | None, Field(description="email, linkedin or other (default: the draft's)")] = None,
            sent_at: Annotated[str | None, Field(description="When it was sent, ISO date and time (default now)")] = None,
            recipient: Annotated[str | None, Field(description="Who it was sent to (name or address)")] = None,
    ) -> dict[str, Any]:
        """Record that the candidate's follow-up was sent (only after it really was). Recording twice changes
        nothing (ALREADY_SENT). Schedules at most one more follow-up for the application."""
        return call("record_followup_sent", followup_id=followup_id, sent_text=sent_text, channel=channel,
                    sent_at=sent_at, recipient=recipient)

    @server.tool()
    def skip_followup(
            followup_id: Annotated[int | None, Field(description="The followup_id to skip")] = None,
            application_id: Annotated[int | None, Field(description=(
                "Or the application, for a follow-up with no draft yet"))] = None,
            reason: Annotated[str | None, Field(description="Why the candidate is not following up")] = None,
    ) -> dict[str, Any]:
        """The candidate decided not to follow up: cancels the draft and clears the follow-up date."""
        return call("skip_followup", followup_id=followup_id, application_id=application_id, reason=reason)

    # ───────────── adding and correcting jobs ─────────────

    @server.tool()
    def add_job(
            apply_url: Annotated[str, Field(description=(
                "The posting or application URL (http or https). Tracking parameters (utm_*, trackingId, refId) and "
                "the #fragment are removed"))],
            title: Annotated[str, Field(description="The job title as the posting states it (at most 300 characters)")],
            company: Annotated[str, Field(description="The hiring company (at most 200 characters)")],
            location: Annotated[str | None, Field(description="Where the job is, e.g. Bengaluru, India or Remote")] = None,
            workplace_type: Annotated[str | None, Field(description="onsite, hybrid or remote")] = None,
            description: Annotated[str | None, Field(description=(
                "The posting text, plain or HTML (HTML is reduced to text); at most 50,000 characters. Copy it from "
                "the posting: never write or summarise one"))] = None,
            source: Annotated[str | None, Field(description=(
                "Where it was found, e.g. builtin, workable, greenhouse, company_site (default: from the URL)"))] = None,
            posted_at: Annotated[str | None, Field(description="When it was posted, ISO date, e.g. 2026-11-01")] = None,
            salary: Annotated[str | None, Field(description="The salary as the posting states it, free text")] = None,
            notes: Annotated[str | None, Field(description=(
                "Why it was added, e.g. Matches FDE target; found on Built In"))] = None,
            fetch_description: Annotated[bool, Field(description=(
                "When no description is passed, read it from apply_url now (default true)"))] = True,
    ) -> dict[str, Any]:
        """Add a job found outside Job Hunt OS's own searches (Built In, a company careers page, Workable, Greenhouse,
        Lever, Ashby...) to the pipeline, exactly where a job the candidate adds in Discovery goes: status discovered,
        state DISCOVERED, kept by the domain filter, then description recovery, parsing and ranking in the
        background. Never adds the same posting twice: the same URL, or the same company + title + city, returns
        duplicate true with the saved job's job_id, status and state, and changes nothing. Without a description it
        reads the posting over plain HTTP (the page's JobPosting data first, then its main content); when that fails
        the job is still saved and a warning says the description is missing. fit_score is null until the ranker
        scores it. ats and who_applies come from the URL (person: the candidate submits). Never applies."""
        return call("add_job", apply_url=apply_url, title=title, company=company, location=location,
                    workplace_type=workplace_type, description=description, source=source, posted_at=posted_at,
                    salary=salary, notes=notes, fetch_description=fetch_description)

    @server.tool()
    def add_jobs_bulk(
            jobs: Annotated[list[dict[str, Any]], Field(description=(
                "Jobs, each with add_job's fields: {apply_url, title, company, location, workplace_type, description, "
                "source, posted_at, salary, notes, fetch_description}. At most MCP_BULK_ADD_LIMIT (default 25)"))],
    ) -> dict[str, Any]:
        """Add several jobs as add_job does, each on its own: an invalid item is rejected with its error and the rest
        are saved. Per item: index, ok, job_id, duplicate, status (the job's status, or REJECTED / ERROR) and error.
        Returns an operation_id that get_bulk_operation_status reports. Never applies."""
        return call("add_jobs_bulk", jobs=jobs)

    @server.tool()
    def update_job(
            job_id: Annotated[int, Field(description="The job to correct, e.g. one add_job returned")],
            title: Annotated[str | None, Field(description="Corrected title")] = None,
            company: Annotated[str | None, Field(description="Corrected company")] = None,
            location: Annotated[str | None, Field(description="Corrected location")] = None,
            workplace_type: Annotated[str | None, Field(description="onsite, hybrid or remote")] = None,
            description: Annotated[str | None, Field(description=(
                "The full posting text, plain or HTML, copied from the posting (at most 50,000 characters)"))] = None,
            apply_url: Annotated[str | None, Field(description="Corrected posting or application URL")] = None,
            notes: Annotated[str | None, Field(description="Notes about the job (replaces the saved notes)")] = None,
            posted_at: Annotated[str | None, Field(description="ISO date it was posted")] = None,
            salary: Annotated[str | None, Field(description="The salary as the posting states it")] = None,
    ) -> dict[str, Any]:
        """Correct or enrich a saved job; only the fields passed change. A new description is parsed and the job is
        ranked again (rescoring: queued, or not_queued with rescoring_reason). A job already applied to only takes
        notes. A URL another saved job already has is refused. Never deletes, applies or changes a tailored packet."""
        return call("update_job", job_id=job_id, title=title, company=company, location=location,
                    workplace_type=workplace_type, description=description, apply_url=apply_url, notes=notes,
                    posted_at=posted_at, salary=salary)

    @server.tool()
    def archive_job(
            job_id: Annotated[int, Field(description="The job to put away")],
            reason: Annotated[str, Field(description="Why, in a sentence (at most 500 characters)")],
    ) -> dict[str, Any]:
        """Archive a job as Discovery's Archive does: status archived, out of the queue and of ranking, kept for the
        record and never deleted (the candidate can restore it in Discovery). Refused for a job with a tailored
        packet or an application. Archiving twice changes nothing (already_archived true)."""
        return call("archive_job", job_id=job_id, reason=reason)

    # ───────────── model market: read-only suggestions ─────────────

    @server.tool()
    def list_model_sources(
            refresh: Annotated[bool, Field(description="Fetch every catalog again now instead of using the cache")] = False,
    ) -> dict[str, Any]:
        """The model catalogs the suggestions draw on (OpenRouter, LiteLLM price list, Artificial Analysis, Groq,
        Ollama Cloud, local Ollama): configured or not, how many models each listed, when, and any error."""
        return call("list_model_sources", refresh=refresh)

    @server.tool()
    def search_models(
            query: Annotated[str | None, Field(description="Substring of the model id or name, e.g. gpt-oss")] = None,
            provider: Providers = None,
            free_only: Annotated[bool, Field(description="Only models that cost nothing per token")] = False,
            min_context: Annotated[int | None, Field(description="Smallest context window, in tokens")] = None,
            needs_structured_output: Annotated[bool, Field(description="Exclude models known not to support JSON "
                                                                       "schema output")] = False,
            needs_tools: Annotated[bool, Field(description="Exclude models known not to support tool calls")] = False,
            needs_reasoning: Annotated[bool, Field(description="Exclude models known not to reason")] = False,
            max_input_cost_per_million: Annotated[float | None, Field(description="USD per 1M input tokens")] = None,
            in_gateway_only: Annotated[bool, Field(description="Only models your LiteLLM gateway already serves")] = False,
            limit: Annotated[int, Field(description="Maximum models (default 20, at most 50)")] = 20,
    ) -> dict[str, Any]:
        """Models on offer across platforms with price per 1M tokens, context window, capabilities, benchmark speed
        and quality where known, and — for your gateway's models — health, which workers use them and what your own
        requests measured. Your gateway's models first, then cheapest. Unknown figures are null."""
        return call("search_models", query=query, provider=provider, free_only=free_only, min_context=min_context,
                    needs_structured_output=needs_structured_output, needs_tools=needs_tools,
                    needs_reasoning=needs_reasoning, max_input_cost_per_million=max_input_cost_per_million,
                    in_gateway_only=in_gateway_only, limit=limit)

    @server.tool()
    def suggest_models(
            worker_type: Annotated[str | None, Field(description=(
                "A Job Hunt OS worker, e.g. RANKER, REVIEWER, TAILOR, JD_PARSER: its needs and typical request size "
                "come from its configuration and your own requests, and the answer compares with its current model"))] = None,
            use_case: Annotated[str | None, Field(description="A label for what the model is for (not interpreted)")] = None,
            objective: Annotated[str, Field(description="balanced, cheapest, fastest, quality or reliable")] = "balanced",
            provider: Providers = None,
            exclude_provider: Providers = None,
            free_only: Annotated[bool, Field(description="Only models that cost nothing per token")] = False,
            min_context: Annotated[int | None, Field(description="Smallest context window, in tokens")] = None,
            needs_structured_output: Annotated[bool, Field(description="Require JSON schema output support")] = False,
            needs_tools: Annotated[bool, Field(description="Require tool calling")] = False,
            needs_reasoning: Annotated[bool, Field(description="Require a reasoning model")] = False,
            max_cost_per_request: Annotated[float | None, Field(description="USD per request, at the typical size")] = None,
            in_gateway_only: Annotated[bool, Field(description="Only models your LiteLLM gateway already serves")] = False,
            limit: Annotated[int, Field(description="How many suggestions (default 5, at most 10)")] = 5,
    ) -> dict[str, Any]:
        """The top models for a worker or use case, ranked deterministically by the objective over cost per request,
        latency, benchmark quality, reliability and schema validity. Each comes with its figures and their sources,
        how many metrics were known, reasons, and the difference from the worker's current model. Read-only."""
        return call("suggest_models", worker_type=worker_type, use_case=use_case, objective=objective,
                    provider=provider, exclude_provider=exclude_provider, free_only=free_only,
                    min_context=min_context, needs_structured_output=needs_structured_output,
                    needs_tools=needs_tools, needs_reasoning=needs_reasoning,
                    max_cost_per_request=max_cost_per_request, in_gateway_only=in_gateway_only, limit=limit)

    @server.tool()
    def get_model_details(
            model_id: Annotated[str, Field(description=(
                "An id from search_models or suggest_models (platform/model, e.g. openrouter/openai/gpt-oss-120b), "
                "or one of your gateway model names"))],
    ) -> dict[str, Any]:
        """Everything known about one model on every platform that serves it, including OpenRouter's live
        per-provider price, uptime and latency, and your gateway's health and measurements for it."""
        return call("get_model_details", model_id=model_id)

    # ───────────── recruiter outreach (app.mcp.outreach_tools) ─────────────

    @server.tool()
    def outreach_find_sponsor_companies(
            country: Country,
            city: Annotated[str | None, Field(description="Only companies in this city")] = None,
            min_confidence: Annotated[str | None, Field(description="low, medium or high")] = None,
            exclude_contacted: Annotated[bool, Field(description=(
                "Leave out companies whose recruiters were all contacted in the last 90 days"))] = True,
            limit: Annotated[int, Field(description="At most this many companies (1-100)")] = 30,
    ) -> dict[str, Any]:
        """Read-only. Companies in a country with visa-sponsor evidence and its confidence, newest evidence first."""
        return call("outreach_find_sponsor_companies", country=country, city=city, min_confidence=min_confidence,
                    exclude_contacted=exclude_contacted, limit=limit)

    @server.tool()
    def outreach_refresh_sponsor_register(
            country: Country,
            file_path: Annotated[str | None, Field(description=(
                "Optional: a saved copy of the register page (HTML) or a name,number CSV on this Mac"))] = None,
    ) -> dict[str, Any]:
        """Changes data. Downloads the country's official sponsor register (NL: the IND public register, work
        section) into the local copy and returns how many names were added and removed. Runs on this Mac; needs no
        browser. A failed download keeps the previous copy."""
        return call("outreach_refresh_sponsor_register", country=country, file_path=file_path)

    @server.tool()
    def outreach_verify_sponsor(company: CompanyRef, country: Country) -> dict[str, Any]:
        """Changes data (saves register evidence on a match). Fuzzy-matches a company against the country's sponsor
        register ("B.V.", "N.V.", case, "Exact B.V." vs "Exact Group") and returns the registered names it matched,
        none, or needs_research where the country has no register (Germany)."""
        return call("outreach_verify_sponsor", company=company, country=country)

    @server.tool()
    def outreach_save_sponsor_evidence(
            company: CompanyRef, country: Country,
            kind: Annotated[str, Field(description="register, job_listing, curated_list, careers_page or other")],
            detail: Annotated[str, Field(description="What the source says, in a sentence")],
            source_url: Annotated[str, Field(description="The page the evidence comes from (required)")],
            confidence: Annotated[str, Field(description="high, medium or low")],
    ) -> dict[str, Any]:
        """Changes data. Records why a company is believed to sponsor visas, after you researched it. Creates the
        company if it is new. Refused without a source URL: no URL means no evidence."""
        return call("outreach_save_sponsor_evidence", company=company, country=country, kind=kind, detail=detail,
                    source_url=source_url, confidence=confidence)

    @server.tool()
    def outreach_get_skip_list(country: Annotated[str | None, Field(description="Country code")] = None,
                               company: Annotated[str | None, Field(description="Company name")] = None
                               ) -> dict[str, Any]:
        """Read-only. LinkedIn slugs and companies already contacted or marked Skip: never propose or contact them."""
        return call("outreach_get_skip_list", country=country, company=company)

    @server.tool()
    def outreach_plan_recruiter_search(company: CompanyRef, country: Country) -> dict[str, Any]:
        """Read-only. 1-3 LinkedIn people-search queries to try in order, each with its search URL and the country's
        geo filter, the searches left this month, and the slugs to skip at this company."""
        return call("outreach_plan_recruiter_search", company=company, country=country)

    @server.tool()
    def outreach_save_search_results(
            company: CompanyRef, country: Country,
            query: Annotated[str, Field(description="The query you searched")],
            results: Annotated[list[dict[str, Any]], Field(description=(
                "The results page as shown: [{name, profile_url (or slug), headline, current_line, location, "
                "degree}], at most 50"))],
    ) -> dict[str, Any]:
        """Changes data. Saves one LinkedIn people-search results page: each person is added or updated by their
        slug (never twice), the page counts as one search, and the answer says which people are new and which were
        already known."""
        return call("outreach_save_search_results", company=company, country=country, query=query, results=results)

    @server.tool()
    def outreach_search_recruiters(company: CompanyRef, country: Country) -> dict[str, Any]:
        """Changes data. Only when the Apify people search is enabled in Settings → Outreach (off by default): runs
        it and saves the results like outreach_save_search_results. Otherwise returns DISABLED: search in the
        browser instead."""
        return call("outreach_search_recruiters", company=company, country=country)

    @server.tool()
    def outreach_rank_recruiters(
            company: CompanyRef,
            country: Annotated[str | None, Field(description="Country code, when the company name is ambiguous")] = None,
            target: Annotated[int, Field(description="How many to pick (default 3, 1-4)")] = 3,
    ) -> dict[str, Any]:
        """Changes data (stores scores). Scores the company's recruiters by the selection rules and returns the picks
        with reasons, the borderline ones for you to confirm, and who was rejected and why."""
        return call("outreach_rank_recruiters", company=company, country=country, target=target)

    @server.tool()
    def outreach_select_recruiters(
            recruiter_ids: Annotated[list[int], Field(description="recruiter_id values")],
            selected: Annotated[bool, Field(description="true to confirm, false to reject")],
            reason: Annotated[str | None, Field(description="Why, in a few words")] = None,
    ) -> dict[str, Any]:
        """Changes data. Confirms or rejects recruiter picks."""
        return call("outreach_select_recruiters", recruiter_ids=recruiter_ids, selected=selected, reason=reason)

    @server.tool()
    def outreach_create_round(
            name: Annotated[str, Field(description='e.g. "NL & DE — 30 Nov"')],
            countries: Annotated[list[str] | None, Field(description="Country codes")] = None,
            role_focus: Annotated[str, Field(description="The roles this round targets")] = "",
    ) -> dict[str, Any]:
        """Changes data. Creates an outreach round (or returns the one with this name)."""
        return call("outreach_create_round", name=name, countries_=countries, role_focus=role_focus)

    @server.tool()
    def outreach_draft_invite_note(recruiter_id: Annotated[int, Field(description="A recruiter_id")]
                                   ) -> dict[str, Any]:
        """Read-only. An invite note of 200 characters or fewer in the country's visa wording, or note null with the
        reason (no notes left this month, or the pitch is not set in Settings → Outreach)."""
        return call("outreach_draft_invite_note", recruiter_id=recruiter_id)

    @server.tool()
    def outreach_queue_invites(
            round_id: Annotated[int, Field(description="A round_id")],
            recruiter_ids: Annotated[list[int], Field(description="Selected recruiter_id values")],
            with_notes: Annotated[bool, Field(description="Add notes while the monthly allowance lasts")] = False,
    ) -> dict[str, Any]:
        """Changes data. Queues invites (most relevant first, spread across companies), refusing anyone already
        contacted, and returns what fits under today's and this week's caps and what waits. Nothing is sent: the
        person must approve the queue first."""
        return call("outreach_queue_invites", round_id=round_id, recruiter_ids=recruiter_ids, with_notes=with_notes)

    @server.tool()
    def outreach_approve_invite_queue(round_id: Annotated[int, Field(description="A round_id")]) -> dict[str, Any]:
        """Changes data. Records the person's approval of a round's queue. Call only after the person said yes to
        that queue in this conversation; only approved invites are ever handed out."""
        return call("outreach_approve_invite_queue", round_id=round_id)

    @server.tool()
    def outreach_next_invite(round_id: Annotated[int, Field(description="A round_id")]) -> dict[str, Any]:
        """Changes data (leases one invite to you). The next approved invite: profile, expected name, note or none,
        and a lease_token. Returns stop with the reason once a cap or a pause is reached: then send nothing more."""
        return call("outreach_next_invite", round_id=round_id)

    @server.tool()
    def outreach_confirm_invite_target(
            invite_id: Annotated[int, Field(description="From outreach_next_invite")],
            lease_token: Annotated[str, Field(description="From outreach_next_invite")],
            observed_name: Annotated[str, Field(description="The name LinkedIn's invite dialog shows")],
            asks_for_email: Annotated[bool, Field(description="Does the dialog ask for the recipient's email?")],
            already_pending: Annotated[bool, Field(description="Does LinkedIn show the invite as already pending?")] = False,
    ) -> dict[str, Any]:
        """Changes data. Call with the Connect dialog open, before clicking Send. Answers decision go, or skip (and
        records why: wrong name, email required or already pending). Click Send only on go."""
        return call("outreach_confirm_invite_target", invite_id=invite_id, lease_token=lease_token,
                    observed_name=observed_name, asks_for_email=asks_for_email, already_pending=already_pending)

    @server.tool()
    def outreach_record_invite_result(
            invite_id: Annotated[int, Field(description="From outreach_next_invite")],
            lease_token: Annotated[str, Field(description="From outreach_next_invite")],
            status: Annotated[str, Field(description=(
                "sent, failed, limit_hit, skipped_email_required, skipped_already_pending or skipped_name_mismatch"))],
            detail: Annotated[str | None, Field(description="What happened, briefly")] = None,
    ) -> dict[str, Any]:
        """Changes data. Records what happened to one invite. limit_hit pauses every queue until the next weekly
        reset: tell the person. Recording the same result twice changes nothing."""
        return call("outreach_record_invite_result", invite_id=invite_id, lease_token=lease_token, status=status,
                    detail=detail)

    @server.tool()
    def outreach_resolve_uncertain_invite(
            invite_id: Annotated[int, Field(description="An invite whose status is uncertain")],
            was_sent: Annotated[bool, Field(description="Does LinkedIn's Sent invitations list show it?")],
    ) -> dict[str, Any]:
        """Changes data. Settles an invite whose lease ran out with no result, after checking LinkedIn's sent
        invitations. Never send it again to find out."""
        return call("outreach_resolve_uncertain_invite", invite_id=invite_id, was_sent=was_sent)

    @server.tool()
    def outreach_list_acceptance_checks() -> dict[str, Any]:
        """Read-only. Invited recruiters not yet accepted, oldest first, invited 3 or more days ago."""
        return call("outreach_list_acceptance_checks")

    @server.tool()
    def outreach_record_acceptances(
            slugs: Annotated[list[str], Field(description="Slugs now showing as 1st-degree connections")],
    ) -> dict[str, Any]:
        """Changes data. Marks these recruiters Accepted and queues a follow-up draft for each."""
        return call("outreach_record_acceptances", slugs=slugs)

    @server.tool()
    def outreach_get_followup_context(recruiter_id: Annotated[int, Field(description="A recruiter_id")]
                                      ) -> dict[str, Any]:
        """Read-only. What a follow-up may say: up to 2 open jobs at the recruiter's company from the job pipeline,
        the visa line, a template draft, the rules and any saved draft."""
        return call("outreach_get_followup_context", recruiter_id=recruiter_id)

    @server.tool()
    def outreach_save_followup_draft(
            recruiter_id: Annotated[int, Field(description="A recruiter_id")],
            body: Annotated[str, Field(description="The message text")],
            job_ids: Annotated[list[int] | None, Field(description="The job_ids it names (from the context)")] = None,
    ) -> dict[str, Any]:
        """Changes data. Validates and saves a follow-up draft (one open draft per recruiter). Sends nothing."""
        return call("outreach_save_followup_draft", recruiter_id=recruiter_id, body=body, job_ids=job_ids)

    @server.tool()
    def outreach_approve_followups(message_ids: Annotated[list[int], Field(description="message_id values")]
                                   ) -> dict[str, Any]:
        """Changes data. Records the person's approval of these drafts. Call only after the person said yes to the
        exact text in this conversation."""
        return call("outreach_approve_followups", message_ids=message_ids)

    @server.tool()
    def outreach_record_message_sent(
            message_id: Annotated[int, Field(description="An approved message_id")],
            sent_at: Annotated[str | None, Field(description="ISO date-time; default now")] = None,
    ) -> dict[str, Any]:
        """Changes data. Records that an approved follow-up was sent on LinkedIn. Refused for a draft that was not
        approved, and past the daily cap."""
        return call("outreach_record_message_sent", message_id=message_id, sent_at=sent_at)

    @server.tool()
    def outreach_record_reply(
            recruiter_id: Annotated[int, Field(description="A recruiter_id")],
            body: Annotated[str, Field(description="The recruiter's reply, as received")],
            outcome: Annotated[str, Field(description="replied, interview, not_hiring, no_sponsorship or other")],
            job_id: Annotated[int | None, Field(description="For an interview: the job in the pipeline")] = None,
    ) -> dict[str, Any]:
        """Changes data. Stores a reply seen in LinkedIn messages and sets the recruiter to Replied. For an
        interview it links the job, or says to add the real posting with add_job first."""
        return call("outreach_record_reply", recruiter_id=recruiter_id, body=body, outcome=outcome, job_id=job_id)

    @server.tool()
    def outreach_import_tracker(
            path: Annotated[str, Field(description="Path of the .xlsx tracker on this Mac")],
            dry_run: Annotated[bool, Field(description="Show what would change without saving (default)")] = True,
    ) -> dict[str, Any]:
        """Changes data unless dry_run (the default). Imports the existing outreach spreadsheet so everyone already
        contacted is in the skip list. Running it twice changes nothing."""
        return call("outreach_import_tracker", path=path, dry_run=dry_run)

    @server.tool()
    def outreach_export_tracker(
            path: Annotated[str, Field(description="Where to write the .xlsx on this Mac")],
            round_ids: Annotated[list[int] | None, Field(description="Only these rounds' tabs")] = None,
    ) -> dict[str, Any]:
        """Writes a file; changes no outreach data. Exports the tracker in its existing layout (tabs, dropdowns,
        Summary formulas), plus a tab per round. A tab it did not create is never deleted."""
        return call("outreach_export_tracker", path=path, round_ids=round_ids)

    @server.tool()
    def outreach_summary(round_id: Annotated[int | None, Field(description="Only this round")] = None,
                         country: Annotated[str | None, Field(description="Only this country")] = None
                         ) -> dict[str, Any]:
        """Read-only. Counts per company and country by status, acceptance and reply rates, and what is left of each
        budget (invites this week, notes and searches this month)."""
        return call("outreach_summary", round_id=round_id, country=country)

    @server.tool()
    def outreach_get_budgets() -> dict[str, Any]:
        """Read-only. Every outreach cap with what is used, what is left and when it resets, and any pause."""
        return call("outreach_get_budgets")

    @server.tool()
    def outreach_weekly_check() -> dict[str, Any]:
        """Changes data (drafts only). Lists acceptance checks due, drafts follow-ups for new acceptances and returns
        a short report for the person to approve. Sends nothing."""
        return call("outreach_weekly_check")

    @server.prompt()
    def outreach_round(country: str = "NL", companies: int = 5) -> str:
        """Run one LinkedIn recruiter outreach round; nothing is sent until I approve the queue."""
        return build_mcp_outreach_prompt(country, companies)

    @server.prompt()
    def tailor_jobs(minimum_fit_score: float | None = None, limit: int = 5) -> str:
        """Tailor the resume for the best jobs waiting for tailoring."""
        return build_mcp_tailoring_prompt(minimum_fit_score, limit)

    @server.prompt()
    def review_applications(minimum_fit_score: float | None = None, limit: int = 10) -> str:
        """Review tailored applications waiting for review."""
        return build_mcp_review_prompt(minimum_fit_score, limit)

    @server.prompt()
    def apply_to_jobs(limit: int = 5) -> str:
        """Apply to approved jobs with their approved packets, asking me what the Knowledge bank cannot answer."""
        return build_mcp_application_prompt(limit)

    @server.prompt()
    def follow_up(within_days: int = 3, limit: int = 5) -> str:
        """Follow up on submitted applications one at a time; nothing is sent until I say yes."""
        return build_mcp_followup_prompt(within_days, limit)

    return server
