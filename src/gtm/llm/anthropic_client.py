"""Anthropic backend: structured outputs via `beta.messages.parse`.

- Credentials resolve from the environment (ANTHROPIC_API_KEY or an `ant auth login` profile).
- Server-side refusal fallbacks are enabled (`fallbacks="default"`), so a policy decline is
  re-run on Anthropic's recommended fallback model inside the same call.
- The system prompt is stable per stage, so top-level prompt caching is on.
"""

from __future__ import annotations

import anthropic
from pydantic import BaseModel

from ..config import StageLLM
from .base import LLMResult

FALLBACK_BETA = "server-side-fallback-2026-07-01"


class AnthropicClient:
    def __init__(self):
        self.client = anthropic.Anthropic(max_retries=4)  # SDK retries 429/5xx with backoff

    def structured(self, cfg: StageLLM, system: str, user: str, schema: type[BaseModel]) -> LLMResult:
        kwargs = {}
        if cfg.effort:
            kwargs["output_config"] = {"effort": cfg.effort}
        response = self.client.beta.messages.parse(
            model=cfg.model,
            max_tokens=cfg.max_tokens,
            system=system,
            messages=[{"role": "user", "content": user}],
            output_format=schema,
            cache_control={"type": "ephemeral"},
            betas=[FALLBACK_BETA],
            fallbacks="default",
            **kwargs,
        )
        usage = response.usage
        # input_tokens excludes cached prefix tokens; count them too so budgets reflect real usage.
        usage_in = (usage.input_tokens or 0) + (usage.cache_creation_input_tokens or 0) + (
            usage.cache_read_input_tokens or 0
        )
        if response.stop_reason == "refusal":
            detail = ""
            if response.stop_details:
                detail = f"{response.stop_details.category}: {response.stop_details.explanation}"
            return LLMResult("", usage_in, usage.output_tokens, refused=True, refusal_detail=detail)
        if response.stop_reason == "max_tokens":
            # Truncated JSON; let the gateway's schema retry surface it.
            return LLMResult("", usage_in, usage.output_tokens)
        text = next((b.text for b in response.content if b.type == "text"), "")
        return LLMResult(text, usage_in, usage.output_tokens)
