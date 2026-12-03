"""Which recruiters to contact at a company: hard filters, a 0-100 score and the picking rules.

Deterministic and tunable (app.services.outreach.config.SelectionConfig, Settings → Outreach). Claude confirms the
borderline picks; it never overrides a hard filter."""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import OutreachCompany, OutreachRecruiter
from app.services.outreach import company_names, config, events, records, sponsors

TEAMS = (("data", ("data",)), ("platform", ("platform", "cloud", "infrastructure")),
         ("ai", ("ai", "ml", "machine learning", "genai")), ("product & tech", ("product & tech", "product and tech")),
         ("engineering", ("engineering", "tech", "technical", "software", "r&d")))


@dataclass
class Scored:
    recruiter: OutreachRecruiter
    score: int = 0
    reasons: list[str] = field(default_factory=list)
    rejected: str | None = None
    borderline: str | None = None
    team: str = "general"


def _has(text: str, words: tuple[str, ...]) -> list[str]:
    found = []
    for word in words:
        pattern = r"(?<![\w&])" + re.escape(word.lower()) + r"(?![\w&])"
        if re.search(pattern, text):
            found.append(word)
    return found


def _employer(recruiter: OutreachRecruiter) -> tuple[str | None, bool]:
    """(current employer, read from the "Current:" line or the headline; whether only a past role is shown)."""
    line = recruiter.current_line or ""
    past_only = bool(re.match(r"\s*past\s*:", line, re.IGNORECASE))
    text = line if line and not past_only else ""
    text = re.sub(r"^\s*current\s*:\s*", "", text, flags=re.IGNORECASE)
    for candidate in (text, "" if past_only and not recruiter.headline else recruiter.headline or ""):
        match = re.search(r"(?:\bat\b|@)\s*([^|•·,;()]+?)(?:\s*[|•·,;(]|$)", candidate, re.IGNORECASE)
        if match:
            return match.group(1).strip(), past_only
    return None, past_only


def _works_at(employer: str | None, company: OutreachCompany) -> bool:
    if not employer:
        return False
    key = company_names.name_key(employer)
    keys = {company.name_key, *(company_names.name_key(a) for a in company.aliases or [])}
    return any(key == k or key.startswith(k + " ") or k.startswith(key + " ") for k in keys if k)


def score(recruiter: OutreachRecruiter, company: OutreachCompany, country_name: str, rules: config.SelectionConfig,
          live_invite: bool) -> Scored:
    result = Scored(recruiter)
    text = f"{recruiter.headline} | {recruiter.current_line}".lower()
    if company.name_key in rules.defence_companies:
        result.rejected = "defence_eu_citizenship"
        return result
    if recruiter.stage == "skip":
        result.rejected = "marked_skip"
        return result
    if recruiter.stage != "not_contacted" or live_invite:
        result.rejected = "already_invited"
        return result
    if recruiter.connection_degree == "1st":
        result.rejected = "already_connected"
        return result
    employer, past_only = _employer(recruiter)
    if past_only and not _works_at(employer, company):
        result.rejected = "past_employee"
        return result
    if not _works_at(employer, company):
        if employer and _has(text, rules.agency_words):
            result.rejected = "agency_recruiter"
        elif employer:
            result.rejected = "not_current_employee"
        else:
            result.borderline = "employer_not_shown"
        if result.rejected:
            return result
    excluded = _has(text, rules.excluded_focus)
    tech, ai = _has(text, rules.tech_words), _has(text, rules.ai_words)
    if excluded and not tech and not ai:
        result.rejected = "excluded_focus"
        result.reasons.append("focus: " + ", ".join(excluded[:3]))
        return result
    weights = rules.weights
    if tech:
        result.score += weights["tech"]
        result.reasons.append(f"tech hiring (+{weights['tech']}): {tech[0]}")
    if ai:
        result.score += weights["ai"]
        result.reasons.append(f"AI/data/platform (+{weights['ai']}): {ai[0]}")
    if _has(text, rules.recruiter_words):
        result.score += weights["recruiter"]
        result.reasons.append(f"recruiter title (+{weights['recruiter']})")
    location = (recruiter.location or "").lower()
    if location and (country_name.lower() in location or (company.city and company.city.lower() in location)):
        result.score += weights["location"]
        result.reasons.append(f"in target location (+{weights['location']})")
    if _has(text, rules.senior_words):
        result.score += weights["senior"]
        result.reasons.append(f"senior / lead (+{weights['senior']})")
    if recruiter.connection_degree == "2nd":
        result.score += weights["second_degree"]
        result.reasons.append(f"2nd-degree connection (+{weights['second_degree']})")
    if _has(text, rules.generic_words):
        result.score += weights["generic"]
        result.reasons.append(f"generic HR / senior TA leader ({weights['generic']})")
    result.score = max(0, min(100, result.score))
    for team, words in TEAMS:
        if _has(text, words):
            result.team = team
            break
    return result


def _spread(candidates: list[Scored], count: int) -> list[Scored]:
    """Highest scores first, but prefer recruiters from different teams before taking a second from one team."""
    chosen: list[Scored] = []
    teams: set[str] = set()
    for item in candidates:
        if len(chosen) >= count:
            break
        if item.team not in teams:
            chosen.append(item)
            teams.add(item.team)
    for item in candidates:
        if len(chosen) >= count:
            break
        if item not in chosen:
            chosen.append(item)
    return sorted(chosen, key=lambda s: -s.score)


def rank(db: Session, company: int | str, target: int = 3, country_code: str | None = None) -> dict:
    if not 1 <= int(target) <= 4:
        raise ValueError("target must be between 1 and 4")
    target = int(target)
    company_row = records.resolve_company(db, company, country_code)
    from app.services.outreach import countries

    country = countries.get(db, company_row.country)
    rules = config.load(db).selection
    recruiters = list(db.scalars(select(OutreachRecruiter).where(
        OutreachRecruiter.company_id == company_row.id)).all())
    scored = [score(r, company_row, country.name if country else company_row.country, rules,
                    records.has_live_invite(db, r.id)) for r in recruiters]
    for item in scored:
        item.recruiter.relevance_score = None if item.rejected else item.score
        item.recruiter.relevance_reasons = ([f"rejected: {item.rejected}"] if item.rejected else []) + item.reasons
    eligible = sorted([s for s in scored if not s.rejected and not s.borderline and not s.recruiter.selected],
                      key=lambda s: (-s.score, s.recruiter.id))
    already = [s for s in scored if s.recruiter.selected and not s.rejected]
    wanted = max(0, min(target, 3) - len(already))
    picks = _spread([s for s in eligible if s.score >= rules.pick], wanted)
    rest = [s for s in eligible if s not in picks]
    if target >= 4 and company_row.large and len(picks) + len(already) == 3:
        fourth = next((s for s in rest if s.score >= rules.fourth), None)
        if fourth:
            picks.append(fourth)
    borderline: list[Scored] = [s for s in scored if s.borderline and not s.recruiter.selected]
    confidence = sponsors.best_confidence(db, company_row.id)
    if len(picks) + len(already) < 3 and confidence == "high":
        for item in [s for s in rest if rules.fallback <= s.score < rules.pick][:2]:
            item.borderline = "below_threshold_high_sponsor_confidence"
            borderline.append(item)
    db.commit()

    def view(item: Scored) -> dict:
        data = records.recruiter_dict(item.recruiter)
        data.update({"score": item.score, "reasons": item.reasons, "team": item.team})
        if item.borderline:
            data["confirm_because"] = item.borderline
        return data

    return {"company_id": company_row.id, "company": company_row.name, "sponsor_confidence": confidence,
            "already_selected": [view(s) for s in already], "picks": [view(s) for s in picks],
            "borderline": [view(s) for s in borderline],
            "rejected": [{"recruiter_id": s.recruiter.id, "full_name": s.recruiter.full_name, "reason": s.rejected}
                         for s in scored if s.rejected],
            "next": "Confirm picks (and any borderline ones you agree with) with outreach_select_recruiters."}


def select_recruiters(db: Session, recruiter_ids: list[int], selected: bool, reason: str | None = None,
                      actor: str = "claude") -> dict:
    results = []
    for recruiter_id in records.ids(recruiter_ids, "recruiter_id", 50):
        try:
            recruiter = records.recruiter_by_id(db, recruiter_id)
        except records.NotFound:
            results.append({"recruiter_id": recruiter_id, "status": "NOT_FOUND"})
            continue
        if selected and recruiter.stage == "skip":
            results.append({"recruiter_id": recruiter_id, "status": "SKIPPED_RECRUITER"})
            continue
        if selected and recruiter.connection_degree == "1st":
            results.append({"recruiter_id": recruiter_id, "status": "ALREADY_CONNECTED"})
            continue
        if recruiter.selected != bool(selected):
            recruiter.selected = bool(selected)
            events.record(db, "recruiter", recruiter.id, "unselected" if selected else "selected",
                          "selected" if selected else "unselected", actor,
                          {"reason_length": len(reason or "")})
        results.append({"recruiter_id": recruiter_id, "status": "OK", "selected": recruiter.selected})
    db.commit()
    return {"results": results}
