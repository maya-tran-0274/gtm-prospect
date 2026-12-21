"""Hard per-run spending caps (spec §4 cost control)."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field

from .config import Budgets


class BudgetExhausted(RuntimeError):
    pass


@dataclass
class BudgetManager:
    limits: Budgets
    used: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    tokens: dict[str, dict[str, int]] = field(default_factory=lambda: defaultdict(lambda: defaultdict(int)))

    _caps = {
        "search_calls": "max_search_calls",
        "llm_calls": "max_llm_calls",
        "pages": "max_pages",
        "candidates": "max_candidates",
    }

    def remaining(self, kind: str) -> int:
        return getattr(self.limits, self._caps[kind]) - self.used[kind]

    def spend(self, kind: str, n: int = 1) -> None:
        if self.remaining(kind) < n:
            raise BudgetExhausted(f"{kind} budget exhausted ({self.used[kind]} used)")
        self.used[kind] += n

    def add_tokens(self, provider: str, input_tokens: int, output_tokens: int) -> None:
        self.tokens[provider]["input"] += input_tokens or 0
        self.tokens[provider]["output"] += output_tokens or 0

    def summary(self) -> dict:
        return {
            "used": dict(self.used),
            "limits": self.limits.model_dump(),
            "tokens": {k: dict(v) for k, v in self.tokens.items()},
        }
