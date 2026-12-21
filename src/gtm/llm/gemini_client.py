"""Gemini backend: structured outputs and Google Search grounding.

Credentials resolve from GEMINI_API_KEY (or GOOGLE_API_KEY).
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from google import genai
from google.genai import errors, types
from pydantic import BaseModel
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential_jitter

from ..config import ROOT, StageLLM
from .base import LLMResult


def _is_transient(exc: BaseException) -> bool:
    return isinstance(exc, errors.APIError) and (exc.code == 429 or exc.code >= 500)


_retry = retry(
    retry=retry_if_exception(_is_transient),
    wait=wait_exponential_jitter(initial=2, max=60),
    stop=stop_after_attempt(5),
    reraise=True,
)


def _usage(resp: types.GenerateContentResponse) -> tuple[int, int]:
    u = resp.usage_metadata
    if not u:
        return 0, 0
    return (u.prompt_token_count or 0) + (u.tool_use_prompt_token_count or 0), (u.candidates_token_count or 0) + (
        u.thoughts_token_count or 0
    )


def _blocked(resp: types.GenerateContentResponse) -> str:
    if resp.prompt_feedback and resp.prompt_feedback.block_reason:
        return f"prompt blocked: {resp.prompt_feedback.block_reason}"
    if not resp.candidates:
        return "no candidates returned"
    reason = resp.candidates[0].finish_reason
    if reason and str(reason).endswith(("SAFETY", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII")):
        return f"response blocked: {reason}"
    return ""


class GeminiAuthError(RuntimeError):
    """Credentials rejected: retrying or moving to the next query cannot help."""


def _is_auth_error(exc: BaseException) -> bool:
    if not isinstance(exc, errors.APIError):
        return False
    return exc.code in (401, 403) or "API_KEY_INVALID" in str(exc)


def _make_client() -> genai.Client:
    """Vertex AI with a service account if GEMINI_SERVICE_ACCOUNT_FILE is set, else GEMINI_API_KEY."""
    sa_file = os.environ.get("GEMINI_SERVICE_ACCOUNT_FILE", "")
    if sa_file:
        from google.oauth2 import service_account

        path = Path(sa_file) if Path(sa_file).is_absolute() else ROOT / sa_file
        creds = service_account.Credentials.from_service_account_file(
            str(path), scopes=["https://www.googleapis.com/auth/cloud-platform"]
        )
        project = os.environ.get("GEMINI_VERTEX_PROJECT") or json.loads(path.read_text())["project_id"]
        location = os.environ.get("GEMINI_VERTEX_LOCATION", "global")
        return genai.Client(vertexai=True, project=project, location=location, credentials=creds)
    return genai.Client()


class GeminiClient:
    def __init__(self):
        self.client = _make_client()

    def _call(self, **kwargs) -> types.GenerateContentResponse:
        try:
            return self.client.models.generate_content(**kwargs)
        except errors.APIError as e:
            if _is_auth_error(e):
                raise GeminiAuthError(f"Gemini rejected the credentials: {e.message or e}") from e
            raise

    @_retry
    def structured(self, cfg: StageLLM, system: str, user: str, schema: type[BaseModel]) -> LLMResult:
        resp = self._call(
            model=cfg.model,
            contents=user,
            config=types.GenerateContentConfig(
                system_instruction=system,
                response_mime_type="application/json",
                response_schema=schema,
                max_output_tokens=cfg.max_tokens,
            ),
        )
        inp, out = _usage(resp)
        if why := _blocked(resp):
            return LLMResult("", inp, out, refused=True, refusal_detail=why)
        return LLMResult(resp.text or "", inp, out)

    @_retry
    def grounded_search(self, model: str, system: str, user: str) -> tuple[types.GenerateContentResponse, LLMResult]:
        """One Google-Search-grounded call. Returns the raw response (for grounding metadata)."""
        resp = self._call(
            model=model,
            contents=user,
            config=types.GenerateContentConfig(
                system_instruction=system,
                tools=[types.Tool(google_search=types.GoogleSearch())],
            ),
        )
        inp, out = _usage(resp)
        if why := _blocked(resp):
            return resp, LLMResult("", inp, out, refused=True, refusal_detail=why)
        return resp, LLMResult(resp.text or "", inp, out)
