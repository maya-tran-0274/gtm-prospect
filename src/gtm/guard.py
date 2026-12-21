"""QueryGuard: blocks outbound search queries containing confidential client terms (spec §18.2)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from rapidfuzz import fuzz


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", text.lower())).strip()


@dataclass
class GuardDecision:
    allowed: bool
    query: str
    matched_term: str = ""


class QueryGuard:
    """Denylist check with exact-token and fuzzy matching.

    Terms come from a local, git-ignored file (one per line): the client's legal
    name, counterparties, account numbers, figures from financial statements, etc.
    """

    def __init__(self, terms: list[str], fuzzy_threshold: int = 90):
        self.terms = [t for t in (_norm(t) for t in terms) if t]
        self.fuzzy_threshold = fuzzy_threshold

    @classmethod
    def from_file(cls, path: str | Path) -> "QueryGuard":
        p = Path(path)
        if not p.exists():
            return cls([])
        lines = [ln.strip() for ln in p.read_text().splitlines()]
        return cls([ln for ln in lines if ln and not ln.startswith("#")])

    def check(self, query: str) -> GuardDecision:
        q = _norm(query)
        padded = f" {q} "
        for term in self.terms:
            if f" {term} " in padded:
                return GuardDecision(False, query, term)
            # Fuzzy only for multi-character terms, to catch near-spellings of names.
            if len(term) >= 5 and fuzz.partial_ratio(term, q) >= self.fuzzy_threshold:
                return GuardDecision(False, query, term)
        return GuardDecision(True, query)
