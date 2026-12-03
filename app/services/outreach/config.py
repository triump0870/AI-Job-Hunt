"""An account's outreach settings: caps, time zone, invite note, selection rules and the Apify opt-in.

Stored in `AppSetting.preferences["outreach"]` and edited in Settings → Outreach. Anything not set falls back to the
defaults here, which fit a free LinkedIn account.
"""
from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy.orm import Session

from app.services.user_settings import settings_for
from app.settings import get_settings

# LinkedIn's weekly invite limit sits around 100 for a free account; 3 personalised invites a month; a commercial-use
# search limit; follow-ups paced so they do not look like bulk messaging.
DEFAULT_CAPS: dict[str, int] = {"invites_day": 30, "invites_week": 90, "notes_month": 3, "searches_month": 60,
                                "messages_day": 25}
CAP_LIMITS: dict[str, tuple[int, int]] = {"invites_day": (0, 100), "invites_week": (0, 200), "notes_month": (0, 50),
                                          "searches_month": (0, 1000), "messages_day": (0, 100)}
DEFAULT_TIMEZONE = "Asia/Kolkata"
NOTE_LIMIT = 200
# The invite note. {first}, {company} and {visa_short} come from the recruiter and the country; the rest from the
# account's own pitch below. Nothing about the candidate is invented: an empty pitch means no note can be drafted.
DEFAULT_NOTE_TEMPLATE = ("Hi {first}, {headline}. Keen on {roles} roles at {company}. In {home}; need {visa_short}. "
                         "- {sender}")
NOTE_FIELDS = ("headline", "roles", "home", "sender")
DEFAULT_FOLLOWUP_CHARS = 1500
EXCLUDE_CONTACTED_DAYS = 90
ACCEPTANCE_CHECK_DAYS = 3


@dataclass(frozen=True)
class SelectionConfig:
    """Recruiter selection rules (app.services.outreach.selection). Words match whole words, case ignored."""

    excluded_focus: tuple[str, ...] = (
        "campus", "graduate", "graduates", "early careers", "early career", "intern", "interns", "internship",
        "sales", "gtm", "go-to-market", "commercial", "business recruiter", "operations recruiter", "warehouse",
        "logistics", "driver", "drivers", "payroll", "hr operations", "people operations", "office", "events",
        "employer branding")
    tech_words: tuple[str, ...] = ("tech", "technical", "technology", "engineering", "engineer", "engineers",
                                   "software", "it recruiter", "it recruitment", "it talent", "ict", "product & tech", "product and tech", "r&d", "developer",
                                   "developers")
    ai_words: tuple[str, ...] = ("ai", "ml", "machine learning", "data", "platform", "cloud", "genai", "llm")
    recruiter_words: tuple[str, ...] = ("recruiter", "recruiting", "recruitment", "talent acquisition",
                                        "talent partner", "talent acquisition partner", "talent acquisition manager",
                                        "sourcer", "sourcing", "headhunter")
    senior_words: tuple[str, ...] = ("lead", "head of", "principal", "senior", "sr")
    generic_words: tuple[str, ...] = ("hr business partner", "people business partner", "hrbp",
                                      "director of talent", "director talent", "talent acquisition director",
                                      "vp", "vice president", "chief people", "chro")
    defence_companies: tuple[str, ...] = ("helsing",)
    agency_words: tuple[str, ...] = ("agency", "rpo", "staffing", "recruitment agency", "executive search",
                                     "consultancy")
    weights: dict[str, int] = field(default_factory=lambda: {
        "tech": 35, "ai": 20, "recruiter": 20, "location": 10, "senior": 10, "second_degree": 5, "generic": -10})
    pick: int = 55
    fourth: int = 70
    fallback: int = 40


@dataclass(frozen=True)
class OutreachConfig:
    caps: dict[str, int]
    timezone: str
    note_template: str
    note: dict[str, str]
    followup_chars: int
    selection: SelectionConfig
    apify_search: bool

    @property
    def tz(self) -> ZoneInfo:
        try:
            return ZoneInfo(self.timezone)
        except (ZoneInfoNotFoundError, ValueError):
            return ZoneInfo(DEFAULT_TIMEZONE)


def stored(db: Session, user_id: int | None = None) -> dict[str, Any]:
    return copy.deepcopy((settings_for(db, user_id).preferences or {}).get("outreach") or {})


def load(db: Session, user_id: int | None = None) -> OutreachConfig:
    saved = stored(db, user_id)
    caps = dict(DEFAULT_CAPS)
    for name, value in (saved.get("caps") or {}).items():
        if name in caps and isinstance(value, int) and not isinstance(value, bool):
            low, high = CAP_LIMITS[name]
            caps[name] = max(low, min(high, value))
    selection = SelectionConfig()
    overrides = saved.get("selection") or {}
    if overrides:
        values: dict[str, Any] = {}
        for name in ("excluded_focus", "tech_words", "ai_words", "recruiter_words", "senior_words", "generic_words",
                     "defence_companies", "agency_words"):
            words = overrides.get(name)
            if isinstance(words, list) and all(isinstance(w, str) for w in words):
                values[name] = tuple(w.strip().lower() for w in words if w.strip())
        if isinstance(overrides.get("weights"), dict):
            weights = dict(selection.weights)
            weights.update({k: int(v) for k, v in overrides["weights"].items()
                            if k in weights and isinstance(v, int) and -100 <= v <= 100})
            values["weights"] = weights
        for name in ("pick", "fourth", "fallback"):
            if isinstance(overrides.get(name), int) and 0 <= overrides[name] <= 100:
                values[name] = overrides[name]
        selection = SelectionConfig(**{**selection.__dict__, **values})
    note = {name: str((saved.get("note") or {}).get(name) or "").strip()[:160] for name in NOTE_FIELDS}
    template = str(saved.get("note_template") or DEFAULT_NOTE_TEMPLATE)[:400]
    chars = saved.get("followup_chars")
    return OutreachConfig(
        caps=caps, timezone=str(saved.get("timezone") or DEFAULT_TIMEZONE), note_template=template, note=note,
        followup_chars=chars if isinstance(chars, int) and 200 <= chars <= 5000 else DEFAULT_FOLLOWUP_CHARS,
        selection=selection,
        apify_search=bool(saved.get("apify_search")) and apify_available())


def apify_available() -> bool:
    settings = get_settings()
    return bool(settings.outreach_apify_search_enabled and settings.outreach_apify_people_actor)


EDITABLE = ("caps", "timezone", "note_template", "note", "followup_chars", "selection", "apify_search")


def save(db: Session, changes: dict[str, Any], user_id: int | None = None) -> OutreachConfig:
    """Merge the person's changes into their outreach settings, after validating them."""
    from app.services.user_settings import lock_settings_row

    unknown = sorted(set(changes) - set(EDITABLE))
    if unknown:
        raise ValueError(f"Unknown outreach settings: {', '.join(unknown)}")
    if "timezone" in changes:
        try:
            ZoneInfo(str(changes["timezone"]))
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError("Unknown time zone") from exc
    if "caps" in changes:
        for name, value in (changes["caps"] or {}).items():
            if name not in DEFAULT_CAPS or not isinstance(value, int) or isinstance(value, bool):
                raise ValueError(f"Invalid cap {name}")
            low, high = CAP_LIMITS[name]
            if not low <= value <= high:
                raise ValueError(f"{name} must be between {low} and {high}")
    if "note_template" in changes:
        template = str(changes["note_template"] or "")
        if template and "{first}" not in template:
            raise ValueError("The note template must include {first}")
    row = lock_settings_row(db, settings_for(db, user_id))
    preferences = dict(row.preferences or {})
    current = dict(preferences.get("outreach") or {})
    current.update(changes)
    preferences["outreach"] = current
    row.preferences = preferences
    db.commit()
    return load(db, user_id)
