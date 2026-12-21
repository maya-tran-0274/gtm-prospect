"""HTML -> clean text, link selection, and personal-data redaction."""

from __future__ import annotations

import re
from urllib.parse import urljoin, urlparse

import trafilatura

from ..domains import registered_domain

# Pages worth visiting after the home page, in priority order (spec FR-05).
PAGE_KEYWORDS = [
    ("about", ["about", "who-we-are", "company", "overview", "profile", "our-story"]),
    ("products", ["products", "services", "commodities", "what-we-do", "business", "trading", "solutions"]),
    ("markets", ["markets", "global", "presence", "locations", "network", "offices"]),
    ("contact", ["contact"]),
]

_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_PHONE = re.compile(r"(?<!\w)\+?\d[\d\s().-]{7,}\d(?!\w)")


def redact_personal(text: str) -> str:
    """Do not store unnecessary personal information (spec §3 restrictions)."""
    return _PHONE.sub("[phone]", _EMAIL.sub("[email]", text))


def html_to_text(html: str, max_chars: int) -> str:
    text = trafilatura.extract(html, include_links=False, include_tables=True, favor_recall=True) or ""
    return redact_personal(text)[:max_chars]


def pick_subpages(base_url: str, links: list[tuple[str, str]], limit: int) -> list[str]:
    """Choose About / Products / Markets / Contact pages on the same registered domain."""
    domain = registered_domain(base_url)
    seen: set[str] = set()
    picked: list[str] = []
    norm_links = []
    for href, label in links:
        url = urljoin(base_url, href).split("#")[0].rstrip("/")
        if not url.startswith("http") or registered_domain(url) != domain:
            continue
        if re.search(r"\.(pdf|jpg|jpeg|png|zip|docx?)$", url, re.I):
            continue
        norm_links.append((url, (urlparse(url).path + " " + label).lower()))
    for _, keywords in PAGE_KEYWORDS:
        for url, hay in norm_links:
            if url in seen or url.rstrip("/") == base_url.rstrip("/"):
                continue
            if any(k in hay for k in keywords):
                picked.append(url)
                seen.add(url)
                break
        if len(picked) >= limit:
            break
    return picked
