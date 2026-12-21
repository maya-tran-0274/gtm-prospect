"""Pydantic data models shared across pipeline stages (ARCHITECTURE.md §8).

Models suffixed `Out` are LLM output schemas: keep them flat and simple so both
Anthropic structured outputs and Gemini `response_schema` accept them.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

UNKNOWN = "unknown"


# ---------------------------------------------------------------- ICP


class Approval(BaseModel):
    approved_by: str
    approved_at: str
    icp_sha256: str


class ICP(BaseModel):
    client_alias: str = Field(description="Non-identifying alias for the source client, e.g. 'KZ'")
    industry: list[str]
    business_models: list[str] = []
    commodities: list[str] = []
    target_regions: list[str] = []
    company_size: str = UNKNOWN
    mandatory_criteria: list[str]
    preferred_criteria: list[str] = []
    exclusion_criteria: list[str] = []
    unknown_attributes: list[str] = []
    kyb_need_signals: list[str] = []
    target_count: int = 10
    approval: Approval | None = None


# ---------------------------------------------------------------- queries


class QueryOut(BaseModel):
    text: str
    commodity: str
    geography: str
    business_model: str


class QueriesOut(BaseModel):
    queries: list[QueryOut]


# ---------------------------------------------------------------- discovery


class SearchHit(BaseModel):
    url: str
    title: str = ""
    source: str = ""  # provider name


class GroundedSearchResult(BaseModel):
    query: str
    provider: str
    answer_text: str
    hits: list[SearchHit]
    executed_queries: list[str]


class TriagedCompany(BaseModel):
    company_name: str
    website: str = Field(description="Official website URL or domain if stated in the sources, else empty string")
    source_type: Literal["company_site", "directory", "article", "other"]
    reason: str


class TriageOut(BaseModel):
    companies: list[TriagedCompany]


class Candidate(BaseModel):
    domain: str
    url: str
    name_guess: str
    query_id: int
    source_url: str = ""


# ---------------------------------------------------------------- enrichment


class FieldEvidence(BaseModel):
    value: str = Field(description="Extracted value, or 'unknown' if not supported by the pages")
    snippet: str = Field(description="Verbatim quote (<=300 chars) from the page supporting the value; empty if unknown")
    url: str = Field(description="URL of the page the snippet was copied from; empty if unknown")


class EnrichmentOut(BaseModel):
    company_name: FieldEvidence
    headquarters_country: FieldEvidence
    industry: FieldEvidence
    business_model: FieldEvidence
    commodities: FieldEvidence
    operating_regions: FieldEvidence
    company_size: FieldEvidence
    revenue: FieldEvidence
    cross_border_trading: FieldEvidence
    parent_company: FieldEvidence
    missing_information: list[str]


# ---------------------------------------------------------------- qualification


class Quote(BaseModel):
    url: str
    snippet: str


class CriterionMatchOut(BaseModel):
    criterion: str
    match: Literal["full", "partial", "none", "unknown"]
    rationale: str
    evidence: list[Quote]


class GateCheckOut(BaseModel):
    criterion: str
    result: Literal["pass", "fail", "unknown"]
    rationale: str
    evidence: list[Quote]


class QualificationOut(BaseModel):
    mandatory: list[GateCheckOut]
    exclusions: list[GateCheckOut] = Field(description="result 'pass' means the exclusion does NOT apply")
    criteria: list[CriterionMatchOut]
    kyb_service_relevance: str
    matching_rationale: str
    missing_information: list[str]


MATCH_VALUE: dict[str, float | None] = {"full": 1.0, "partial": 0.5, "none": 0.0, "unknown": None}


class ScoredProspect(BaseModel):
    prospect_id: str
    domain: str
    url: str
    company_name: str
    status: Literal["qualified", "needs_verification", "rejected"]
    tier: Literal["A", "B", "C", "Rejected", ""]
    score: float
    coverage: float
    rejection_reason: str = ""
    verification_status: Literal["verified", "partially_verified", "unverified"]
    criteria: list[CriterionMatchOut]
    enrichment: EnrichmentOut
    qualification: QualificationOut
    evidence_urls: list[str]
    research_date: str
