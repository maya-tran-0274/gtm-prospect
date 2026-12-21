"""LLM Gateway: one structured-output interface over Anthropic and Gemini (ARCHITECTURE.md §3.2).

Each pipeline stage names a config entry (provider, model, effort). The gateway
returns a validated Pydantic instance, re-asking with the validation error when
the output does not fit the schema (spec §18.1 "LLM invalid JSON").
"""

from __future__ import annotations

from typing import TypeVar

from pydantic import BaseModel, ValidationError

from ..budget import BudgetManager
from ..config import StageLLM
from .anthropic_client import AnthropicClient
from .base import LLMRefusal, LLMResult
from .gemini_client import GeminiClient

T = TypeVar("T", bound=BaseModel)

MAX_SCHEMA_RETRIES = 2


class LLMGateway:
    def __init__(self, stages: dict[str, StageLLM], budget: BudgetManager):
        self.stages = stages
        self.budget = budget
        self._clients: dict[str, AnthropicClient | GeminiClient] = {}

    def client(self, provider: str):
        if provider not in self._clients:
            self._clients[provider] = AnthropicClient() if provider == "anthropic" else GeminiClient()
        return self._clients[provider]

    def structured(self, stage: str, system: str, user: str, schema: type[T]) -> T:
        cfg = self.stages[stage]
        client = self.client(cfg.provider)
        prompt = user
        last_error: Exception | None = None
        for _ in range(MAX_SCHEMA_RETRIES + 1):
            self.budget.spend("llm_calls")
            result: LLMResult = client.structured(cfg, system, prompt, schema)
            self.budget.add_tokens(cfg.provider, result.input_tokens, result.output_tokens)
            if result.refused:
                raise LLMRefusal(f"{stage}: {result.refusal_detail}")
            try:
                return schema.model_validate_json(result.text)
            except ValidationError as e:
                last_error = e
                prompt = (
                    f"{user}\n\n<previous_attempt_error>\nYour previous output failed schema "
                    f"validation:\n{e}\nReturn output that matches the schema exactly.\n</previous_attempt_error>"
                )
        raise ValueError(f"{stage}: output failed schema validation after retries: {last_error}")
