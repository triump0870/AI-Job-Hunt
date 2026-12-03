"""Recruiter search. Claude runs the LinkedIn people search in the person's browser and submits the raw results
page; Job Hunt OS plans the queries, upserts by slug and counts the search against the monthly budget.

The optional Apify path runs a people-search actor instead, only when the server enables it, an actor is named and
the account opts in; it is off by default."""
from __future__ import annotations

import hashlib
from typing import Any
from urllib.parse import quote, urlencode

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import OutreachRecruiter, OutreachSearch, now
from app.services.outreach import budget, config, countries, records
from app.services.outreach.company_names import common_name
from app.services.outreach.text import plain

MAX_RESULTS = 50
QUERY_TEMPLATES = ("tech recruiter {company}", "talent acquisition {company} engineering", "recruiter {company}")


def plan(db: Session, company: int | str, country_code: str) -> dict:
    country = countries.require(db, country_code)
    target = records.resolve_company(db, company, country.code)
    name = common_name(target.name)
    left = budget.remaining(db, config.load(db))["searches_month"]
    queries = []
    for template in QUERY_TEMPLATES:
        keywords = template.format(company=name)
        params = {"keywords": keywords, "origin": "FACETED_SEARCH"}
        if country.linkedin_geo_urn:
            params["geoUrn"] = f'["{country.linkedin_geo_urn}"]'
        queries.append({"query": keywords, "url": "https://www.linkedin.com/search/results/people/?"
                        + urlencode(params, quote_via=quote)})
    skip = records.skip_list(db, company=target.name, country=country.code)
    return {"company_id": target.id, "company": target.name, "country": country.code, "queries": queries,
            "searches_left_this_month": left, "stop": left <= 0,
            "skip_slugs": skip["slugs"],
            "instructions": "Try the queries in order and stop once 3-4 suitable in-house recruiters are found. "
                            "Submit each results page with outreach_save_search_results; every page counts as one "
                            "search. Do not search when searches_left_this_month is 0."}


def _result(item: dict[str, Any]) -> dict[str, Any] | None:
    name = plain(item.get("name") or item.get("full_name"), 200)
    if not name:
        return None
    return {"full_name": name, "slug": item.get("slug"), "url": item.get("profile_url") or item.get("url"),
            "headline": plain(item.get("headline"), 500), "current_line": plain(item.get("current_line"), 500),
            "location": plain(item.get("location"), 200), "degree": item.get("degree")}


def save_results(db: Session, company: int | str, query: str, results: list[dict[str, Any]], *,
                 country_code: str | None = None, source: str = "claude_browser") -> dict:
    """Upsert every result by slug and count this page as one search (the same page twice counts once)."""
    target = records.resolve_company(db, company, country_code)
    if not isinstance(results, list):
        raise ValueError("results must be a list")  # noqa: TRY004 - reported to Claude as INVALID
    if len(results) > MAX_RESULTS:
        raise ValueError(f"At most {MAX_RESULTS} results per page")
    query_text = plain(query, 300)
    if not query_text:
        raise ValueError("query is required")
    cleaned = [r for r in (_result(item) for item in results if isinstance(item, dict)) if r]
    from app.services.outreach.text import normalise_slug, slug_from_url

    for r in cleaned:
        r["slug"] = normalise_slug(r["slug"]) or slug_from_url(r["url"])
    fingerprint = hashlib.sha256("\n".join([str(target.id), query_text.lower(),
                                            *sorted(r["slug"] or r["full_name"] for r in cleaned)])
                                 .encode()).hexdigest()
    counted = db.scalar(select(OutreachSearch.id).where(OutreachSearch.page_hash == fingerprint)) is None
    if counted:
        db.add(OutreachSearch(company_id=target.id, query=query_text, page_hash=fingerprint,
                              result_count=len(cleaned), source=source, searched_at=now()))
    items, rejected = [], []
    for index, r in enumerate(cleaned):
        if not r["slug"]:
            rejected.append({"index": index, "code": "NO_SLUG",
                             "message": "Each result needs its LinkedIn profile link (/in/<slug>/)"})
            continue
        existing = records.by_slug(db, r["slug"])
        recruiter, created = records.upsert_recruiter(
            db, full_name=r["full_name"], company=target, slug=r["slug"], source=source,
            headline=r["headline"], current_line=r["current_line"], location=r["location"], degree=r["degree"])
        items.append({"recruiter_id": recruiter.id, "slug": recruiter.linkedin_slug,
                      "status": "new" if created and existing is None else "known", "stage": recruiter.stage})
    db.commit()
    left = budget.remaining(db, config.load(db))["searches_month"]
    return {"company_id": target.id, "counted": counted, "searches_left_this_month": left,
            "new": sum(1 for i in items if i["status"] == "new"), "known": sum(1 for i in items if i["status"] == "known"),
            "results": items, "rejected": rejected}


def apify_search(db: Session, company: int | str, country_code: str, user_id: int) -> dict:
    """Run the configured Apify people-search actor for each planned query, then the same upsert as above."""
    settings = config.load(db)
    if not settings.apify_search:
        return {"ok": False, "status": "DISABLED",
                "message": "The Apify people search is off; Claude runs the LinkedIn search in the browser instead"}
    from app.services.sources import APIFY_API, _apify_actor_api_id, apify_client
    from app.services.user_settings import apify_token
    from app.settings import get_settings

    token = apify_token(db, user_id)
    if not token:
        return {"ok": False, "status": "NO_TOKEN", "message": "Add an Apify token in Settings first"}
    planned = plan(db, company, country_code)
    if planned["stop"]:
        return {"ok": False, "status": "BUDGET", "message": "No people searches are left this month"}
    actor = get_settings().outreach_apify_people_actor
    query = planned["queries"][0]
    with apify_client(token, operation="outreach_people_search", user_id=user_id, json_body=True, timeout=120,
                      service="outreach", metadata={"actor_id": actor, "workflow": "outreach"}) as client:
        response = client.post(f"{APIFY_API}/acts/{_apify_actor_api_id(actor)}/run-sync-get-dataset-items",
                               params={"timeout": 110, "limit": MAX_RESULTS},
                               json={"searchUrl": query["url"], "keywords": query["query"], "maxItems": MAX_RESULTS})
        response.raise_for_status()
        data = response.json()
    items = []
    for item in data if isinstance(data, list) else []:
        if isinstance(item, dict):
            items.append({"name": item.get("fullName") or item.get("name"),
                          "profile_url": item.get("profileUrl") or item.get("url") or item.get("linkedinUrl"),
                          "headline": item.get("headline") or item.get("title"),
                          "current_line": item.get("currentPosition") or item.get("current") or "",
                          "location": item.get("location") or "", "degree": item.get("connectionDegree")})
    return {"ok": True, **save_results(db, planned["company_id"], query["query"], items, source="apify")}


def unselected(db: Session, company_id: int) -> list[OutreachRecruiter]:
    return list(db.scalars(select(OutreachRecruiter).where(OutreachRecruiter.company_id == company_id)
                           .order_by(OutreachRecruiter.id)).all())
