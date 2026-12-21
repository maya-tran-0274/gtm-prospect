from __future__ import annotations

from dataclasses import dataclass


class LLMRefusal(RuntimeError):
    """The provider declined the request (Anthropic refusal / Gemini safety block)."""


@dataclass
class LLMResult:
    text: str
    input_tokens: int = 0
    output_tokens: int = 0
    refused: bool = False
    refusal_detail: str = ""
