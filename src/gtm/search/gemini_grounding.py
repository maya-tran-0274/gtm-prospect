"""Default discovery provider: Gemini with Google Search grounding (ARCHITECTURE.md §3.3).

Two-step pattern: (a) a grounded call that searches and lists companies, then
(b) a separate tool-free structured call (triage) turns the answer into records.
"""

from __future__ import annotations

import httpx

from ..config import load_prompt
from ..llm.gemini_client import GeminiClient
from ..models import GroundedSearchResult, SearchHit

PROVIDER = "gemini_grounded_search"


def resolve_redirect(url: str, user_agent: str, timeout: float = 15.0) -> str:
    """Grounding chunk URIs are Google redirect links; follow them to the real page URL."""
    if "grounding-api-redirect" not in url:
        return url
    headers = {"User-Agent": user_agent}
    try:
        with httpx.Client(follow_redirects=True, timeout=timeout, headers=headers) as c:
            r = c.head(url)
            if r.status_code >= 400 or "grounding-api-redirect" in str(r.url):
                r = c.get(url)
            return str(r.url)
    except httpx.HTTPError:
        return ""


class GeminiGroundedSearch:
    def __init__(self, client: GeminiClient, model: str, user_agent: str):
        self.client = client
        self.model = model
        self.user_agent = user_agent
        self.system = load_prompt("discovery_grounded")

    def search(self, query: str) -> tuple[GroundedSearchResult, int, int]:
        user = (
            f"<search_query>{query}</search_query>\n"
            "Search for exactly this query and list the companies you find."
        )
        resp, result = self.client.grounded_search(self.model, self.system, user)
        if result.refused:
            raise RuntimeError(f"grounded search blocked: {result.refusal_detail}")

        hits: list[SearchHit] = []
        executed: list[str] = []
        cand = resp.candidates[0] if resp.candidates else None
        gm = cand.grounding_metadata if cand else None
        if gm:
            executed = list(gm.web_search_queries or [])
            for chunk in gm.grounding_chunks or []:
                if chunk.web and chunk.web.uri:
                    real = resolve_redirect(chunk.web.uri, self.user_agent)
                    if real:
                        hits.append(SearchHit(url=real, title=chunk.web.title or "", source=PROVIDER))
        return (
            GroundedSearchResult(
                query=query, provider=PROVIDER, answer_text=result.text, hits=hits, executed_queries=executed
            ),
            result.input_tokens,
            result.output_tokens,
        )
