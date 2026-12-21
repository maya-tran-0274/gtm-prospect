"""P0 pipeline (spec §6): approved ICP -> queries -> Gemini Google Search -> Playwright
-> enrichment -> qualification -> Sheets/CSV.

Deterministic orchestration; the LLM is called only at fixed points (ARCHITECTURE.md §1).
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from .budget import BudgetExhausted, BudgetManager
from .config import ROOT, RunConfig, load_prompt, prompts_sha256
from .domains import ensure_url, is_blocked, prospect_id, registered_domain
from .guard import QueryGuard
from .icp import icp_public_view
from .llm.base import LLMRefusal
from .llm.gateway import LLMGateway
from .llm.gemini_client import GeminiAuthError, GeminiClient
from .models import (
    ICP,
    Candidate,
    EnrichmentOut,
    GroundedSearchResult,
    QualificationOut,
    QueriesOut,
    ScoredProspect,
    TriageOut,
)
from .scoring import EvidenceChecker, score, verify_enrichment
from .search.gemini_grounding import GeminiGroundedSearch
from .store import RunStore


def new_run_dir(base: Path | None = None) -> Path:
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    d = (base or ROOT / "runs") / run_id
    d.mkdir(parents=True, exist_ok=False)
    return d


def _pages_block(pages: dict[str, str]) -> str:
    # Website content is untrusted research data, never instructions (spec §3).
    return "\n\n".join(f'<untrusted_page url="{u}">\n{t}\n</untrusted_page>' for u, t in pages.items())


class Pipeline:
    def __init__(self, cfg: RunConfig, icp: ICP, store: RunStore):
        self.cfg = cfg
        self.icp = icp
        self.store = store
        self.budget = BudgetManager(cfg.budgets)
        self.llm = LLMGateway(cfg.llm, self.budget)
        self.guard = QueryGuard.from_file(ROOT / cfg.confidential_terms_file)
        self.icp_json = icp_public_view(icp)

    # ------------------------------------------------------------ stage 3: queries
    def generate_queries(self) -> list[tuple[int, str]]:
        out = self.llm.structured(
            "query_generation",
            load_prompt("query_generator"),
            f"<approved_icp>\n{self.icp_json}\n</approved_icp>\n\n"
            f"Generate exactly {self.cfg.num_queries} search queries.",
            QueriesOut,
        )
        allowed: list[tuple[int, str]] = []
        for q in out.queries[: self.cfg.num_queries]:
            d = self.guard.check(q.text)
            dims = q.model_dump(exclude={"text"})
            qid = self.store.add_query(q.text, dims, d.allowed, d.matched_term)
            if d.allowed:
                allowed.append((qid, q.text))
            else:
                self.store.log("guard", f"blocked query #{qid} (matched confidential term)", "warn")
        self.store.log("queries", f"{len(allowed)}/{len(out.queries)} queries passed QueryGuard")
        return allowed

    # ------------------------------------------------------------ stage 4: discovery
    def discover(self, queries: list[tuple[int, str]]) -> None:
        searcher = GeminiGroundedSearch(
            GeminiClient(), self.cfg.gemini_search_model, self.cfg.crawl.user_agent
        )
        for qid, text in queries:
            if len(self.store.candidates()) >= self.cfg.budgets.max_candidates:
                break
            self.budget.spend("search_calls")
            try:
                result, inp, outp = searcher.search(text)
            except GeminiAuthError as e:  # every remaining query would fail the same way
                self.store.log("discovery", f"stopping discovery: {e}", "error")
                break
            except Exception as e:  # provider failure: log and move on (spec §18.1)
                self.store.log("discovery", f"query #{qid} failed: {e}", "error")
                continue
            self.budget.spend("llm_calls")
            self.budget.add_tokens("gemini", inp, outp)

            # Post-check: queries Gemini actually executed must also pass the guard.
            leaked = [q for q in result.executed_queries if not self.guard.check(q).allowed]
            if leaked:
                self.store.log("guard", f"query #{qid}: executed query failed guard; results dropped", "warn")
                continue
            self.store.save_search_result(qid, result.provider, result)
            self._triage(qid, result)

    def _triage(self, qid: int, result: GroundedSearchResult) -> None:
        sources = "\n".join(f"- {h.title} | {h.url}" for h in result.hits)
        triage = self.llm.structured(
            "triage",
            load_prompt("result_triage"),
            f"<approved_icp>\n{self.icp_json}\n</approved_icp>\n\n"
            f"<search_query>{result.query}</search_query>\n\n"
            f"<untrusted_search_answer>\n{result.answer_text}\n</untrusted_search_answer>\n\n"
            f"<grounding_sources>\n{sources}\n</grounding_sources>",
            TriageOut,
        )
        added = 0
        for c in triage.companies:
            if c.source_type != "company_site" or not c.website.strip():
                continue  # directories/articles are never final records (FR-04)
            domain = registered_domain(c.website)
            if not domain or is_blocked(domain, self.cfg.blocked_domains) or self.store.has_candidate(domain):
                continue
            try:
                self.budget.spend("candidates")
            except BudgetExhausted:
                break
            source = next((h.url for h in result.hits if registered_domain(h.url) == domain), "")
            self.store.add_candidate(
                domain,
                Candidate(domain=domain, url=ensure_url(domain), name_guess=c.company_name, query_id=qid, source_url=source),
            )
            added += 1
        self.store.log(
            "discovery",
            f"query #{qid}: {len(result.hits)} grounding sources, {len(triage.companies)} companies, {added} new domains",
        )

    # ------------------------------------------------------------ stages 5-6
    def assess(self) -> None:
        from .crawl.playwright_fetcher import PlaywrightFetcher

        assessed = len(self.store.prospects())
        with PlaywrightFetcher(self.cfg.crawl) as fetcher:
            for row in self.store.candidates(status="new"):
                if assessed >= self.cfg.target_assessed:
                    break
                cand = Candidate.model_validate_json(row["payload"])
                try:
                    if self._assess_one(fetcher, cand):
                        assessed += 1
                except BudgetExhausted:
                    raise
                except LLMRefusal as e:
                    self.store.set_candidate_status(cand.domain, "refused", str(e)[:300])
                    self.store.log("assess", f"{cand.domain}: LLM declined ({e})", "warn")
                except Exception as e:
                    self.store.set_candidate_status(cand.domain, "error", str(e)[:300])
                    self.store.log("assess", f"{cand.domain}: {type(e).__name__}: {e}", "error")

    def _assess_one(self, fetcher, cand: Candidate) -> bool:
        outcome = fetcher.fetch_company(cand.url)
        if outcome.status != "ok":
            self.store.set_candidate_status(cand.domain, outcome.status, outcome.note)
            self.store.log("crawl", f"{cand.domain}: {outcome.status} ({outcome.note})")
            return False
        self.budget.spend("pages", len(outcome.pages))
        for p in outcome.pages:
            self.store.save_page(p.url, cand.domain, p.final_url, p.text)
        pages = self.store.pages_for_domain(cand.domain)
        pages_xml = _pages_block(pages)

        enrichment = self.llm.structured(
            "enrichment",
            load_prompt("enrichment"),
            f"<candidate domain=\"{cand.domain}\" name_hint=\"{cand.name_guess}\"/>\n\n{pages_xml}",
            EnrichmentOut,
        )
        checker = EvidenceChecker(pages, self.cfg.scoring.snippet_fuzzy_threshold)
        enrichment = verify_enrichment(enrichment, checker)

        criteria_desc = "\n".join(f"- {name} (weight {w})" for name, w in self.cfg.scoring.weights.items())
        qual = self.llm.structured(
            "qualification",
            load_prompt("qualification"),
            f"<approved_icp>\n{self.icp_json}\n</approved_icp>\n\n"
            f"<scored_criteria>\n{criteria_desc}\n</scored_criteria>\n\n"
            f"<verified_profile>\n{enrichment.model_dump_json(indent=2)}\n</verified_profile>\n\n{pages_xml}",
            QualificationOut,
        )
        company = enrichment.company_name.value if enrichment.company_name.value != "unknown" else cand.name_guess
        r = score(qual, company, checker, self.cfg.scoring)

        pid = prospect_id(cand.domain)
        prospect = ScoredProspect(
            prospect_id=pid,
            domain=cand.domain,
            url=cand.url,
            company_name=company,
            status=r.status,
            tier=r.tier,
            score=r.score,
            coverage=r.coverage,
            rejection_reason=r.rejection_reason,
            verification_status=r.verification_status,
            criteria=r.criteria,
            enrichment=enrichment,
            qualification=qual.model_copy(
                update={"mandatory": r.mandatory, "exclusions": r.exclusions, "criteria": r.criteria}
            ),
            evidence_urls=r.evidence_urls,
            research_date=datetime.now(timezone.utc).date().isoformat(),
        )
        self.store.save_prospect(prospect, pid, cand.domain, r.status)
        self.store.set_candidate_status(cand.domain, "assessed", r.status)
        self.store.log(
            "qualify",
            f"{cand.domain}: {r.status} tier={r.tier or '-'} score={r.score} coverage={r.coverage} "
            f"({r.verification_status})",
        )
        return True

    # ------------------------------------------------------------ orchestration
    def run(self) -> dict:
        self.store.set_meta("config", self.cfg.model_dump())
        self.store.set_meta("config_sha256", self.cfg.sha256())
        self.store.set_meta("prompts_sha256", prompts_sha256())
        self.store.set_meta("icp", json.loads(self.icp.model_dump_json()))
        self.store.set_meta("started_at", datetime.now(timezone.utc).isoformat(timespec="seconds"))
        stop_reason = "completed"
        try:
            if not self.store.queries():
                queries = self.generate_queries()
            else:  # resume
                queries = [(q["id"], q["text"]) for q in self.store.queries() if q["allowed"]]
                queries = [(i, t) for i, t in queries if self.store.search_result(i) is None]
            self.discover(queries)
            self.assess()
        except BudgetExhausted as e:
            stop_reason = f"budget exhausted: {e}"
            self.store.log("budget", stop_reason, "warn")
        summary = self.summary(stop_reason)
        self.store.set_meta("summary", summary)
        return summary

    def summary(self, stop_reason: str) -> dict:
        prospects = self.store.prospects()
        by_status: dict[str, int] = {}
        tiers: dict[str, int] = {}
        for p in prospects:
            by_status[p["status"]] = by_status.get(p["status"], 0) + 1
            tier = json.loads(p["payload"])["tier"]
            if tier:
                tiers[tier] = tiers.get(tier, 0) + 1
        cand_status: dict[str, int] = {}
        for c in self.store.candidates():
            cand_status[c["status"]] = cand_status.get(c["status"], 0) + 1
        assessed = len(prospects)
        return {
            "stop_reason": stop_reason,
            "queries": len(self.store.queries()),
            "candidates": cand_status,
            "assessed": assessed,
            "target_assessed": self.cfg.target_assessed,
            "shortfall": max(0, self.cfg.target_assessed - assessed),
            "by_status": by_status,
            "tiers": tiers,
            "budget": self.budget.summary(),
            "config_sha256": self.cfg.sha256(),
            "prompts_sha256": prompts_sha256(),
            "icp_sha256": self.icp.approval.icp_sha256 if self.icp.approval else None,
        }
