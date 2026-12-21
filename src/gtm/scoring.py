"""Evidence verification and deterministic scoring (spec FR-06, ARCHITECTURE.md §5).

The LLM proposes matches with quotes; this module decides what counts.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from rapidfuzz import fuzz

from .config import ScoringConfig
from .models import (
    MATCH_VALUE,
    UNKNOWN,
    CriterionMatchOut,
    EnrichmentOut,
    FieldEvidence,
    GateCheckOut,
    QualificationOut,
    Quote,
)


def _norm(s: str) -> str:
    s = s.lower().replace("\u2019", "'").replace("\u201c", '"').replace("\u201d", '"')
    return re.sub(r"\s+", " ", s).strip(" .…\"'")


@dataclass
class EvidenceChecker:
    pages: dict[str, str]  # final_url -> page text (as cached in the run store)
    fuzzy_threshold: int = 95
    checked: int = 0
    failed: int = 0
    failures: list[str] = field(default_factory=list)
    _norm_pages: dict[str, str] = field(default_factory=dict)

    def __post_init__(self):
        self._norm_pages = {u: _norm(t) for u, t in self.pages.items()}

    def verify(self, url: str, snippet: str) -> str | None:
        """Return the URL whose cached text contains the snippet, or None."""
        snip = _norm(snippet)
        if len(snip) < 8:
            return None
        # Prefer the cited page, then any page of the same company (LLMs mis-cite subpages).
        order = sorted(self._norm_pages, key=lambda u: u.rstrip("/") != url.rstrip("/"))
        for u in order:
            text = self._norm_pages[u]
            if snip in text:
                return u
        if len(snip) >= 20:
            for u in order:
                if fuzz.partial_ratio(snip, self._norm_pages[u]) >= self.fuzzy_threshold:
                    return u
        return None

    def check_quote(self, q: Quote, label: str) -> Quote | None:
        self.checked += 1
        hit = self.verify(q.url, q.snippet)
        if hit is None:
            self.failed += 1
            self.failures.append(f"{label}: unverified quote {q.snippet[:60]!r}")
            return None
        return Quote(url=hit, snippet=q.snippet)

    def check_field(self, name: str, f: FieldEvidence) -> FieldEvidence:
        if f.value.strip().lower() in ("", UNKNOWN):
            return FieldEvidence(value=UNKNOWN, snippet="", url="")
        q = self.check_quote(Quote(url=f.url, snippet=f.snippet), f"field {name}")
        if q is None:
            return FieldEvidence(value=UNKNOWN, snippet="", url="")
        return FieldEvidence(value=f.value, snippet=f.snippet, url=q.url)


def verify_enrichment(e: EnrichmentOut, checker: EvidenceChecker) -> EnrichmentOut:
    data = {}
    for name in EnrichmentOut.model_fields:
        if name == "missing_information":
            continue
        data[name] = checker.check_field(name, getattr(e, name))
    missing = list(e.missing_information)
    for name, f in data.items():
        if f.value == UNKNOWN and getattr(e, name).value.strip().lower() not in ("", UNKNOWN):
            missing.append(f"{name} (claim not supported by fetched pages)")
    return EnrichmentOut(**data, missing_information=missing)


def _only_restates_name(snippet: str, company_name: str) -> bool:
    """Spec: a name containing 'Trading' is not evidence of physical commodity trading."""
    s, n = _norm(snippet), _norm(company_name)
    return bool(n) and (s in n or len(s) <= len(n) + 12 and n in s)


@dataclass
class ScoreResult:
    status: str  # qualified | needs_verification | rejected
    tier: str
    score: float
    coverage: float
    rejection_reason: str
    criteria: list[CriterionMatchOut]
    mandatory: list[GateCheckOut]
    exclusions: list[GateCheckOut]
    verification_status: str
    evidence_urls: list[str]


def _verified_quotes(quotes: list[Quote], checker: EvidenceChecker, label: str, company: str) -> list[Quote]:
    out = []
    for q in quotes:
        if _only_restates_name(q.snippet, company):
            checker.failures.append(f"{label}: quote only restates the company name")
            continue
        v = checker.check_quote(q, label)
        if v:
            out.append(v)
    return out


def score(
    qual: QualificationOut,
    company_name: str,
    checker: EvidenceChecker,
    cfg: ScoringConfig,
) -> ScoreResult:
    # 1. Mandatory gate: pass/fail only counts with verified evidence.
    mandatory: list[GateCheckOut] = []
    for g in qual.mandatory:
        ev = _verified_quotes(g.evidence, checker, f"mandatory '{g.criterion}'", company_name)
        result = g.result if ev else "unknown"
        mandatory.append(GateCheckOut(criterion=g.criterion, result=result, rationale=g.rationale, evidence=ev))

    # 2. Exclusions: 'fail' means the exclusion applies.
    exclusions: list[GateCheckOut] = []
    for g in qual.exclusions:
        ev = _verified_quotes(g.evidence, checker, f"exclusion '{g.criterion}'", company_name)
        result = g.result if (ev or g.result == "pass") else "unknown"
        exclusions.append(GateCheckOut(criterion=g.criterion, result=result, rationale=g.rationale, evidence=ev))

    # 3. Weighted criteria; unknown contributes 0 and reduces coverage.
    by_name = {c.criterion: c for c in qual.criteria}
    criteria: list[CriterionMatchOut] = []
    total = 0.0
    known_weight = 0.0
    for name, weight in cfg.weights.items():
        c = by_name.get(name)
        if c is None:
            criteria.append(CriterionMatchOut(criterion=name, match="unknown", rationale="not assessed", evidence=[]))
            continue
        ev = _verified_quotes(c.evidence, checker, f"criterion '{name}'", company_name)
        match = c.match if ev else "unknown"
        m = MATCH_VALUE[match]
        if m is not None:
            total += weight * m
            known_weight += weight
        criteria.append(CriterionMatchOut(criterion=name, match=match, rationale=c.rationale, evidence=ev))

    score_val = round(total, 1)
    coverage = round(known_weight / sum(cfg.weights.values()), 2)

    # 4. Status and tier.
    failed = [g.criterion for g in mandatory if g.result == "fail"]
    excluded = [g.criterion for g in exclusions if g.result == "fail"]
    unknown_mandatory = [g.criterion for g in mandatory if g.result == "unknown"]
    if failed or excluded:
        status, tier = "rejected", "Rejected"
        reason = "; ".join([f"mandatory failed: {c}" for c in failed] + [f"excluded: {c}" for c in excluded])
    elif unknown_mandatory:
        status, tier = "needs_verification", ""
        reason = "mandatory criteria unverified: " + "; ".join(unknown_mandatory)
    else:
        status, reason = "qualified", ""
        tier = "A" if score_val >= cfg.tier_a else "B" if score_val >= cfg.tier_b else "C"

    # 5. Verification status across every quote checked for this company.
    verified_quotes = checker.checked - checker.failed
    if verified_quotes == 0:
        verification = "unverified"
    elif checker.failed == 0 and not checker.failures:
        verification = "verified"
    else:
        verification = "partially_verified"

    urls: list[str] = []
    for block in (*mandatory, *criteria):
        for q in block.evidence:
            if q.url not in urls:
                urls.append(q.url)

    return ScoreResult(
        status, tier, score_val, coverage, reason, criteria, mandatory, exclusions, verification, urls
    )
