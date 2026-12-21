"""Run configuration loading and hashing (reproducibility, spec §4)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel

ROOT = Path(__file__).resolve().parents[2]
PROMPTS_DIR = ROOT / "prompts"


class StageLLM(BaseModel):
    provider: Literal["anthropic", "gemini"]
    model: str
    effort: Literal["low", "medium", "high", "xhigh", "max"] | None = None
    max_tokens: int = 16000


class Budgets(BaseModel):
    max_search_calls: int = 15
    max_llm_calls: int = 120
    max_pages: int = 80
    max_candidates: int = 20


class CrawlConfig(BaseModel):
    user_agent: str = "GTMResearchBot/0.1 (public company research; respects robots.txt)"
    max_pages_per_company: int = 5
    page_timeout_ms: int = 20000
    max_chars_per_page: int = 12000
    per_domain_delay_s: float = 1.0


class ScoringConfig(BaseModel):
    weights: dict[str, float]
    tier_a: float = 80
    tier_b: float = 60
    snippet_fuzzy_threshold: int = 95


class ExportConfig(BaseModel):
    sheets_enabled: bool = True
    oauth_token_file_env: str = "GOOGLE_OAUTH_TOKEN_FILE"
    drive_folder_id_env: str = "GOOGLE_DRIVE_FOLDER_ID"
    title_prefix: str = "GTM Prospects"


class RunConfig(BaseModel):
    target_assessed: int = 10
    num_queries: int = 10
    discovery_provider: Literal["gemini_grounded_search"] = "gemini_grounded_search"
    gemini_search_model: str
    llm: dict[str, StageLLM]
    budgets: Budgets = Budgets()
    crawl: CrawlConfig = CrawlConfig()
    scoring: ScoringConfig
    export: ExportConfig = ExportConfig()
    confidential_terms_file: str = "config/confidential_terms.txt"
    blocked_domains: list[str] = []

    def sha256(self) -> str:
        return hashlib.sha256(json.dumps(self.model_dump(), sort_keys=True).encode()).hexdigest()


def load_config(path: str | Path) -> RunConfig:
    data = yaml.safe_load(Path(path).read_text())
    cfg = RunConfig.model_validate(data)
    total = sum(cfg.scoring.weights.values())
    if abs(total - 100) > 1e-6:
        raise ValueError(f"scoring.weights must sum to 100, got {total}")
    return cfg


def load_prompt(name: str) -> str:
    return (PROMPTS_DIR / f"{name}.md").read_text()


def prompts_sha256() -> str:
    h = hashlib.sha256()
    for p in sorted(PROMPTS_DIR.glob("*.md")):
        h.update(p.name.encode())
        h.update(p.read_bytes())
    return h.hexdigest()
