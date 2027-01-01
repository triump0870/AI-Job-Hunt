"""The no-cost provider: canned answers in each prompt's own shape, for local development and tests.

Nothing is sent anywhere. Answers are built only from the prompt's own text, so they never invent facts, and vectors
are hashed words, which know no meaning.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from typing import Any

from app.services.llm.providers.base import ChatRequest, ChatResponse, EmbedRequest, EmbedResponse


class Mock:
    name = "mock"

    def enforcement(self, params: dict[str, Any], has_contract: bool) -> str:
        return "prompt_only" if has_contract else "none"

    def check(self, request: ChatRequest) -> None:
        pass

    def chat(self, request: ChatRequest) -> ChatResponse:
        return ChatResponse(text=json.dumps(answer(request.task, request.user)), model="mock")

    def embed(self, request: EmbedRequest) -> EmbedResponse:
        return EmbedResponse([hashed_vector(text, request.dimensions) for text in request.texts], model=request.model)


TOKEN = re.compile(r"[a-z0-9][a-z0-9+#.]*")


def hashed_vector(text: str, dimensions: int) -> list[float]:
    """A deterministic bag-of-words vector (feature hashing, L2-normalised). Test/offline use only: it knows no
    meaning, so it never stands in for a real model's quality."""
    vector = [0.0] * dimensions
    for word in TOKEN.findall((text or "").lower()):
        word = word.rstrip(".")
        if len(word) < 2:
            continue
        digest = hashlib.blake2b(word.encode(), digest_size=8).digest()
        index = int.from_bytes(digest[:4], "big") % dimensions
        vector[index] += 1.0 if digest[4] & 1 else -1.0
    norm = math.sqrt(sum(v * v for v in vector))
    return [v / norm for v in vector] if norm else vector


def answer(task: str, user: str) -> dict[str, Any]:
    # Useful for local smoke tests without API spend.
    if task == "rank":
        job_id = re.search(r"^JOB ID: (\d+)$", user, re.MULTILINE)
        return {
            "job_id": int(job_id.group(1)) if job_id else 0,
            "overall_fit_score": 80,
            "confidence": 0.8,
            "candidate_fit_score": 82,
            "resume_fit_score": 74,
            "seniority_match_score": 80,
            "skills_match_score": 80,
            "leadership_match_score": 70,
            "domain_match_score": 75,
            "location_match_score": 90,
            "strong_matches": ["Python", "backend systems"],
            "partial_matches": ["Cloud infrastructure"],
            "missing_requirements": [],
            "fatal_gaps": [],
            "resume_gaps": ["Production ownership is not quantified on the resume"],
            "relevant_evidence_ids": [],
            "recommended_resume_focus": ["Lead with production ownership and measurable outcomes"],
            "qualification_recommendation": "QUALIFY",
            "reasoning_summary": "Good overall fit based on the supplied profile.",
        }
    if task == "review":
        return {"review_score": 86, "confidence": 0.9, "recommendation": "PASS", "unsupported_claims": [],
                "overstated_claims": [], "unaddressed_requirements": [], "risks": ["Keep bullets concise"],
                "strengths": ["Relevant evidence", "Clear outcomes"], "summary": "Mock review."}
    if task == "followup":
        return {"draft": "Hi, I wanted to follow up on my application and reiterate my interest in the role. Best regards."}
    if task == "advisor":
        return {"summary": "Mock analysis of the supplied usage aggregates.", "recommendations": [],
                "estimated_savings": "unknown"}
    if "PARSE_JOB_DESCRIPTION" in user.split("\n", 1)[0]:
        from types import SimpleNamespace

        from app.services.job_description import deterministic_parse

        facts = json.loads(re.search(r"^JOB POSTING:\n(.*)$", user, re.MULTILINE).group(1))
        text = user.split("<untrusted_job_description>", 1)[-1].rsplit("</untrusted_job_description>", 1)[0]
        job = SimpleNamespace(**{field: facts.get(field) for field in
                                 ("title", "company", "location", "remote_type", "job_type", "seniority")},
                              source_board=None, source="mock")
        return deterministic_parse(job, text.strip())
    if "CLASSIFY_JOB_DOMAIN" in user.split("\n", 1)[0]:
        return {"classification": "UNCERTAIN", "reason": "Mock: no model read this posting.", "matched_skills": [],
                "irrelevance_evidence": []}
    if "RECOVER_JOB_DESCRIPTION" in user.split("\n", 1)[0]:
        from app.services.jd_extractors import likely_blocks

        raw = user.split("<untrusted_page_blocks>", 1)[-1].rsplit("</untrusted_page_blocks>", 1)[0].strip()
        chosen = likely_blocks(json.loads(raw) if raw.startswith("[") else [])
        return {"is_job_posting": bool(chosen), "selected_block_ids": chosen, "confidence": 0.8 if chosen else 0.1,
                "explanation": "Mock: the block with the most job-posting structure."}
    if "COVER_LETTER" in user.split("\n", 1)[0]:
        company = re.search(r'^JOB:\n.*?"company": "([^"]*)"', user, re.MULTILINE | re.DOTALL)
        return {"cover_letter": f"Dear Hiring Team,\n\nI am applying for this role at "
                                f"{company.group(1) if company else 'your company'}. I have built and run the "
                                "kind of systems the posting describes.\n\nIn my last role I led the work "
                                "behind it and cut production incidents by 45%.\n\nI would bring the same "
                                "focus here, and I am happy to talk whenever suits you.\n\nSincerely,\n"
                                "The Candidate",
                "selected_evidence_ids": []}
    if "PARSE_RESUME" in user.split("\n", 1)[0]:
        from app.services.structured_resume import parse_deterministic

        text = user.split("<untrusted_resume>", 1)[-1].rsplit("</untrusted_resume>", 1)[0].strip()
        return {"structured_resume": parse_deterministic(text)}
    if "EXTRACT_EVIDENCE" in user.split("\n", 1)[0]:
        lines = [line.strip(" -•*\t") for line in user.split("MASTER RESUME:", 1)[-1].splitlines()]
        claims = [line for line in lines if len(line) > 25 and re.search(r"\d", line)][:12]
        return {"claims": [{"claim": c, "company": "", "role": "", "skills": []} for c in claims]}
    if "TAILOR_RESUME" in user.split("\n", 1)[0]:
        return tailoring(user)
    if "ANALYZE_APPLICATION_EMAIL" in user.split("\n", 1)[0]:
        # No spend and no guesses: a neutral update that a person reviews (the deterministic rules come first).
        return {"event_type": "GENERAL_RECRUITING_UPDATE", "confidence": 0.5,
                "summary": "Mock: an update about this application.", "application_stage_detected": "UNKNOWN",
                "requires_user_action": False, "action_items": [], "interview": None, "assessment": None,
                "recruiter": None, "important_facts": [], "recommended_tracker_action": "NO_CHANGE",
                "needs_review": True}
    if "MATCH_APPLICATION_EMAIL" in user.split("\n", 1)[0]:
        return {"matched_application_id": None, "confidence": 0.0, "reason": "Mock: no explicit match."}
    if "SYNTHESIZE_COMPANY_INSIGHTS" in user.split("\n", 1)[0]:
        return company_insights(user)
    if "PREPARE_INTERVIEW_INSIGHTS" in user.split("\n", 1)[0]:
        return interview_insights(user)
    if "PREPARE_APPLICATION_FORM" in user.split("\n", 1)[0]:
        return application_form(user)
    if "NAVIGATE_APPLICATION_FORM" in user.split("\n", 1)[0]:
        return browser_navigation(user)
    return {"summary": "Mock answer."}


def browser_navigation(user: str) -> dict[str, Any]:
    """No spend, no guesses: the next RESOLVED field that has its own element and is not filled yet, else done."""
    def part(name: str) -> Any:
        found = re.search(rf"^{name}:\n(.*)$", user, re.MULTILINE)
        return json.loads(found.group(1)) if found else []

    def wrapped(tag: str) -> list[dict[str, Any]]:
        raw = user.split(f"<{tag}>", 1)[-1].split(f"</{tag}>", 1)[0].strip() if f"<{tag}>" in user else ""
        return json.loads(raw) if raw else []

    elements = {e.get("key"): e for e in part("ELEMENTS")}
    fields = part("FIELDS")
    field_labels = {f.get("ref"): (f.get("label") or "").lower() for f in wrapped("untrusted_field_labels")}
    if not fields:  # nothing to fill yet: open the form with a control that cannot submit
        labels = {e.get("key"): (e.get("label") or "").lower() for e in wrapped("untrusted_element_labels")}
        controls = [k for k, e in elements.items() if e.get("tag") in ("a", "button") and not e.get("submit_like")]
        for wanted in (("decline", "reject", "necessary only"), ("apply", "application")):
            for key in controls:
                if labels.get(key, "").startswith(wanted):
                    return {"action": "click_control", "element_key": key, "step_note": "Mock: open the form."}
        return {"action": "done", "step_note": "Mock: nothing to open."}
    verbs = {"select": "select_option", "combobox": "select_option", "checkbox": "check_box", "radio": "check_box",
             "file": "upload_file"}
    for field in fields:
        key = str(field.get("ref") or "").removeprefix("bu_")
        if field.get("status") != "RESOLVED" or field.get("filled") or key not in elements:
            continue
        action = verbs.get(field.get("kind"), "fill_field")
        out = {"action": action, "element_key": key, "answer_ref": field["ref"],
               "step_note": "Mock: the next resolved field."}
        if action == "upload_file":
            out["file_ref"] = "cover_letter" if "cover" in field_labels.get(field["ref"], "") else "resume"
        return out
    return {"action": "done", "step_note": "Mock: every resolved field is filled."}


def application_form(user: str) -> dict[str, Any]:
    """Drafts made of the evidence it was given, word for word; every pasted question answered or handed back."""
    evidence = re.search(r"^VERIFIED EVIDENCE:\n(.*)$", user, re.MULTILINE)
    items = json.loads(evidence.group(1))[:2] if evidence else []
    raw = user.split("<untrusted_form_questions>", 1)[-1].rsplit("</untrusted_form_questions>", 1)[0].strip()
    pasted = json.loads(raw) if raw.startswith("[") else []
    task = re.search(r"^TASK:\n(.*)$", user, re.MULTILINE)
    predict = int(json.loads(task.group(1)).get("predict_up_to") or 0) if task else 0
    answer = " ".join(e.get("claim") or "" for e in items).strip()

    def draft(question: str, ref: str | None, category: str, why: str = "") -> dict[str, Any]:
        return {"form_ref": ref, "form_question": question, "form_category": category,
                "form_decision": "DRAFT" if answer else "NEEDS_INPUT", "form_answer": answer or None,
                "likely_because": why, "requirement_ids": [], "evidence_ids": [e["id"] for e in items],
                "knowledge_ids": [], "form_note": "" if answer else "No verified evidence to draft from."}

    out = [draft(q["question"], q["ref"], "EXPERIENCE") for q in pasted if len(q.get("question") or "") >= 8]
    if predict:
        out.append(draft("Describe the experience that best prepares you for this role.", None, "EXPERIENCE",
                         "Forms for this kind of role usually ask for relevant experience."))
    return {"form_questions": out}


def company_insights(user: str) -> dict[str, Any]:
    """Organises the research it is given and cites it; adds nothing the observations do not say."""
    raw = user.split("<untrusted_research>", 1)[-1].rsplit("</untrusted_research>", 1)[0].strip()
    observations = json.loads(raw) if raw.startswith("[") else []
    def of(category: str, *sources: str) -> list[dict[str, Any]]:
        return [o for o in observations if o.get("category") == category
                and (not sources or o.get("source_type") in sources)]
    described = [o for o in of("COMPANY", "OFFICIAL_COMPANY", "JOB_DESCRIPTION")
                 if (o.get("data") or {}).get("field") in ("description", "posting_company_context", "mission")]
    culture = of("CULTURE")
    return {
        "company_summary": (described[0]["data"].get("text") or "")[:600] if described else "",
        "summary_source_ids": [described[0]["id"]] if described else [],
        "profile_facts": [],
        "official_values": [{"value": (o["data"].get("value") or "")[:120], "supporting_source_ids": [o["id"]]}
                            for o in of("VALUES", "OFFICIAL_COMPANY") if o["data"].get("value")][:10],
        "culture_themes": [{"theme": (o["data"].get("headline") or o["data"].get("pros") or "")[:120],
                            "sentiment": "MIXED", "supporting_source_ids": [o["id"]]}
                           for o in culture if o["data"].get("headline") or o["data"].get("pros")][:5],
        "interview_stages": [{"name": "Interview", "order": i + 1, "origin": "REPORTED",
                              "supporting_source_ids": [o["id"]], "rationale": ""}
                             for i, o in enumerate(of("INTERVIEW_PROCESS")[:1])],
        "reported_questions": [{"question": o["data"]["question"][:300], "category": "OTHER", "stage": "UNKNOWN",
                                "supporting_source_ids": [o["id"]]}
                               for o in of("INTERVIEW_QUESTION") if len(o["data"].get("question") or "") >= 8][:20],
        "risks_and_unknowns": [] if of("INTERVIEW_QUESTION") else [
            {"kind": "UNKNOWN", "text": "No interview reports were found for this company.",
             "supporting_source_ids": []}],
        "research_confidence": 0.6 if observations else 0.1,
    }


def interview_insights(user: str) -> dict[str, Any]:
    """Questions from the posting's own requirement ids; candidate questions only from evidence it was given."""
    found = re.search(r"^JOB REQUIREMENTS:\n(.*)$", user, re.MULTILINE)
    requirements = json.loads(found.group(1)) if found else {}
    required = [r for r in requirements.get("required") or [] if r.get("id")][:3]
    evidence = re.search(r"^VERIFIED EVIDENCE:\n(.*)$", user, re.MULTILINE)
    evidence_ids = [e["id"] for e in json.loads(evidence.group(1))[:2]] if evidence else []
    questions = [{"question": f"Walk us through how you have applied {r.get('normalized_value') or 'this skill'} "
                              "in production.", "origin": "ROLE_DERIVED", "category": "TECHNICAL",
                  "stage": "TECHNICAL", "difficulty": "MEDIUM",
                  "rationale": "The posting lists it as a requirement.", "requirement_ids": [r["id"]],
                  "evidence_ids": [], "gap_requirement_ids": [], "preparation": ""} for r in required]
    if evidence_ids:
        questions.append({"question": "Tell me about the project you are proudest of and your part in it.",
                          "origin": "CANDIDATE_SPECIFIC", "category": "BEHAVIORAL", "stage": "HIRING_MANAGER",
                          "difficulty": "MEDIUM", "rationale": "Your strongest evidence will be probed.",
                          "requirement_ids": [], "evidence_ids": evidence_ids, "gap_requirement_ids": [],
                          "preparation": "Use the cited evidence only."})
    return {"focus_areas": [{"area": (r.get("normalized_value") or "Requirement")[:80],
                             "why": "Stated as required in the posting.", "requirement_ids": [r["id"]]}
                            for r in required],
            "generated_questions": questions,
            "questions_to_ask": [{"stage": "RECRUITER", "question": ("What is the approved base salary and "
                                                                     "total-compensation band for this level?"),
                                  "context": "Compensation"},
                                 {"stage": "HIRING_MANAGER", "question": ("What would success look like in the "
                                                                          "first six months in this role?"),
                                  "context": "Role scope"}],
            "value_prep": [],
            "compensation_questions": [("Could you share the approved base salary and total-compensation band "
                                        "for this level?")]}


def tailoring(user: str) -> dict[str, Any]:
    """A TailoringResult patch made only of the prompt's own SOURCE RESUME: skills reordered, and the lead
    bullet of each role kept with its evidence ids."""
    found = re.search(r"^SOURCE RESUME:\n(.*)$", user, re.MULTILINE)
    source = json.loads(found.group(1)) if found else {}
    def claim(bullet: dict[str, Any]) -> dict[str, Any]:
        return {"text": bullet["text"], "evidence_ids": [bullet["id"]] if "id" in bullet else []}
    updates = [{"role_index": role["role_index"], "bullets": [claim(b) for b in role["bullets"][:1]]}
               for role in source.get("roles") or [] if role.get("bullets")][:3]
    highlights = [] if source.get("roles") else [claim(b) for b in (source.get("highlights") or [])[:3]]
    skills = list(reversed(source.get("skills") or []))
    cited = sorted({i for unit in [*highlights, *(b for u in updates for b in u["bullets"])]
                    for i in unit.get("evidence_ids") or []})
    return {"summary": None, "skills_order": skills, "role_updates": updates, "highlights": highlights,
            "selected_evidence_ids": cited}
