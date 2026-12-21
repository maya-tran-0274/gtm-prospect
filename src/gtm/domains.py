"""Domain normalization for deduplication (spec FR-07, domain layer)."""

from __future__ import annotations

import hashlib
from urllib.parse import urlparse

import tldextract

# Bundled public-suffix snapshot: deterministic, no network fetch.
_extract = tldextract.TLDExtract(suffix_list_urls=())

# Never final company records (spec FR-04): directories, social, news, data vendors.
DEFAULT_BLOCKED = {
    "linkedin.com", "facebook.com", "instagram.com", "twitter.com", "x.com", "youtube.com",
    "wikipedia.org", "bloomberg.com", "reuters.com", "ft.com", "wsj.com", "forbes.com",
    "crunchbase.com", "zoominfo.com", "dnb.com", "opencorporates.com", "kompass.com",
    "glassdoor.com", "indeed.com", "yellowpages.com", "alibaba.com", "made-in-china.com",
    "tradeindia.com", "indiamart.com", "europages.com", "rocketreach.co", "owler.com",
    "google.com", "vertexaisearch.cloud.google.com", "medium.com", "scribd.com",
}


def ensure_url(url_or_domain: str) -> str:
    s = url_or_domain.strip()
    if not s:
        return ""
    if "://" not in s:
        s = "https://" + s
    return s


def registered_domain(url_or_domain: str) -> str:
    """'https://www.Foo-Trading.com.sg/about' -> 'foo-trading.com.sg'."""
    url = ensure_url(url_or_domain)
    if not url:
        return ""
    host = (urlparse(url).hostname or "").lower()
    ext = _extract(host)
    if not ext.domain or not ext.suffix:
        return ""
    return f"{ext.domain}.{ext.suffix}"


def is_blocked(domain: str, extra: list[str] | None = None) -> bool:
    blocked = DEFAULT_BLOCKED | set(extra or [])
    return any(domain == b or domain.endswith("." + b) for b in blocked)


def prospect_id(domain: str) -> str:
    return "P-" + hashlib.sha256(domain.encode()).hexdigest()[:10].upper()
