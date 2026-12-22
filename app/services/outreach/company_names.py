"""Company names: one key per company, and fuzzy matching against official sponsor registers.

"Coolblue B.V." and "Coolblue" share the key "coolblue"; "Exact B.V." and "Exact Group" both match "exact".
"""
from __future__ import annotations

import re
import unicodedata
from difflib import SequenceMatcher

from app.services.job_insights.matching import LEGAL_SUFFIXES

# Suffixes a register or a LinkedIn page adds that do not tell two companies apart.
SUFFIXES = LEGAL_SUFFIXES | {"bv", "nv", "gmbh", "ag", "se", "kg", "ohg", "ug", "mbh", "co", "kgaa", "vof", "cv",
                             "holding", "holdings", "group", "international", "netherlands", "nederland", "germany",
                             "deutschland", "europe", "emea", "the"}


def name_key(name: str | None) -> str:
    """'NXP Semiconductors Netherlands B.V.' → 'nxp semiconductors'. Lower case, accents, punctuation and trailing
    legal or regional suffixes removed; a one-word name keeps its word."""
    folded = unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode().lower()
    folded = re.sub(r"\b([a-z])\.(?=[a-z]\.)", r"\1", folded)  # "b.v." → "bv."
    folded = re.sub(r"\b([a-z])\.([a-z])\.?", r"\1\2", folded)
    words = [w for w in re.sub(r"[^a-z0-9&]+", " ", folded).split() if w]
    if words and words[0] == "the" and len(words) > 1:
        words.pop(0)
    while len(words) > 1 and words[-1] in SUFFIXES:
        words.pop()
    return " ".join(words)[:200]


def common_name(name: str) -> str:
    """The shortest everyday form: the original name with its legal suffixes removed, keeping its own capitals."""
    words = (name or "").replace(",", " ").split()
    while len(words) > 1 and name_key(words[-1]) in SUFFIXES | {""}:
        words.pop()
    return " ".join(words) or name


def similarity(a: str, b: str) -> float:
    return SequenceMatcher(None, name_key(a), name_key(b)).ratio()


def matches(query: str, registered_key: str, threshold: float = 0.88) -> bool:
    """Does a register entry (by its key) name this company? Exact key, a whole-word prefix ("exact" in
    "exact software"), or a close spelling."""
    key = name_key(query)
    if not key or not registered_key:
        return False
    if key == registered_key:
        return True
    if registered_key.startswith(key + " ") or key.startswith(registered_key + " "):
        return True
    return SequenceMatcher(None, key, registered_key).ratio() >= threshold
