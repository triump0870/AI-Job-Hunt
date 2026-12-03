"""Plain text, LinkedIn slugs and names: everything read from a page is reduced to bounded plain text first."""
from __future__ import annotations

import html
import re
import unicodedata
from urllib.parse import unquote, urlparse

_TAGS = re.compile(r"<[^>]{0,500}>")
_CONTROL = re.compile("[\\u0000-\\u0008\\u000b-\\u001f\\u007f-\\u009f\\u200b-\\u200f\\u202a-\\u202e\\u2060-\\u2064\\ufeff]")
_SLUG = re.compile(r"/in/([^/?#]+)")
_HONORIFICS = {"dr", "mr", "mrs", "ms", "mx", "prof"}


def plain(value: object, limit: int = 500) -> str:
    """Untrusted page text as one bounded line of plain text: no markup, control or invisible characters."""
    if value is None:
        return ""
    text = html.unescape(_TAGS.sub(" ", str(value)))
    text = _CONTROL.sub("", unicodedata.normalize("NFKC", text))
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit].rstrip()


def multiline(value: object, limit: int = 5000) -> str:
    """Like plain() but keeps line breaks (message bodies)."""
    if value is None:
        return ""
    text = html.unescape(_TAGS.sub(" ", str(value)))
    text = _CONTROL.sub("", unicodedata.normalize("NFKC", text.replace("\r\n", "\n")))
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.split("\n")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()[:limit]


def slug_from_url(url: str | None) -> str | None:
    """'https://www.linkedin.com/in/Jane-Doe-%C3%A9/?x=1' → 'jane-doe-é'. None when it is not a /in/ profile link."""
    if not url:
        return None
    raw = str(url).strip()
    parsed = urlparse(raw if "://" in raw else f"https://{raw}")
    host = (parsed.hostname or "").lower()
    if host and not (host == "linkedin.com" or host.endswith(".linkedin.com")):
        return None
    match = _SLUG.search(parsed.path or "")
    return normalise_slug(match.group(1)) if match else None


def normalise_slug(slug: str | None) -> str | None:
    if not slug:
        return None
    value = unquote(str(slug)).strip().strip("/").lower()
    value = _CONTROL.sub("", value)
    if not value or len(value) > 200 or any(c in value for c in " /?#<>\"'"):
        return None
    return value


def profile_url(slug: str) -> str:
    return f"https://www.linkedin.com/in/{slug}/"


def name_key(name: str | None) -> str:
    """A person's name for matching rows that have no profile link: lower case, accents and punctuation removed."""
    folded = unicodedata.normalize("NFKD", plain(name, 200)).encode("ascii", "ignore").decode().lower()
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", " ", folded)).strip()


def first_name(full_name: str | None) -> str:
    words = [w for w in plain(full_name, 200).replace(",", " ").split() if w]
    while words and words[0].lower().rstrip(".") in _HONORIFICS:
        words.pop(0)
    return words[0] if words else ""


def contains_first_name(observed: str | None, first: str) -> bool:
    """Does the name shown in LinkedIn's dialog contain the expected first name (accents and case ignored)?"""
    expected, words = name_key(first).split(), name_key(observed).split()
    # "Anne-Marie" is the words ["anne", "marie"]: they must appear together, in order.
    return bool(expected) and any(words[i:i + len(expected)] == expected for i in range(len(words)))
