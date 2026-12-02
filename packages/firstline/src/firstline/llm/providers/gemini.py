"""Gemini provider (google-genai).

SDK notes (google-genai 3.6.1; the SDK uses `httpx2`): `generate_content` takes `config` as a dict
or `GenerateContentConfig`; structured output uses `response_mime_type` plus `response_schema`
with the pydantic class, and `response.parsed` holds the validated instance (None when the output
does not match, so we raise `LLMOutputInvalid` with usage). Safety blocks are checked first:
`prompt_feedback.block_reason`, or a candidate `finish_reason` of SAFETY (and the related
PROHIBITED_CONTENT, BLOCKLIST, SPII) become `LLMRefusal`. `effort` maps to
`ThinkingConfig(thinking_level=...)` only for `gemini-3*` models and is ignored otherwise. Gemini's
`prompt_token_count` includes cached tokens; `thoughts_token_count` (billed as output) and
`tool_use_prompt_token_count` (input) are added in; `Usage` keeps them disjoint. The client is
built with an explicit timeout (milliseconds) and no SDK retries (`retry_options` unset); the
engine owns retries. 429 and 5xx (`ClientError` 429, `ServerError`) and transport errors are
`LLMRetryable`.
"""

from __future__ import annotations

from typing import Any

from google import genai
from google.genai import errors, types

from firstline.llm.types import (
    LLMOutputInvalid,
    LLMRefusal,
    LLMRequest,
    LLMResponse,
    LLMRetryable,
    Usage,
)

_TIMEOUT_MS = 120_000
_BLOCKED = {"SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII", "IMAGE_SAFETY"}
_LEVELS = {"low": "LOW", "medium": "MEDIUM", "high": "HIGH"}


def _name(value: Any) -> str:
    return str(getattr(value, "name", value) or "")


def _is_transport_error(exc: Exception) -> bool:
    return any(
        c.__name__ == "TransportError" and c.__module__.startswith("httpx")
        for c in type(exc).__mro__
    )


def _retryable(exc: Exception) -> bool:
    if isinstance(exc, errors.ServerError):
        return True
    if isinstance(exc, errors.APIError):
        return exc.code == 429
    return _is_transport_error(exc)


def _usage(raw: Any) -> Usage | None:
    if raw is None:
        return None
    cached = raw.cached_content_token_count or 0
    prompt = (raw.prompt_token_count or 0) + (raw.tool_use_prompt_token_count or 0)
    return Usage(
        input_tokens=max(prompt - cached, 0),
        # Thinking tokens are billed as output but reported separately from candidates.
        output_tokens=(raw.candidates_token_count or 0) + (raw.thoughts_token_count or 0),
        cache_read_tokens=cached,
    )


def _contents(req: LLMRequest) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for m in req.messages:
        role = "model" if m.get("role") == "assistant" else "user"
        out.append({"role": role, "parts": [{"text": str(m.get("content", ""))}]})
    return out


class GeminiProvider:
    name = "gemini"

    def __init__(self, api_key: str, *, client: genai.Client | None = None) -> None:
        self._client = client or genai.Client(
            api_key=api_key, http_options=types.HttpOptions(timeout=_TIMEOUT_MS)
        )

    def complete(self, req: LLMRequest) -> LLMResponse:
        config: dict[str, Any] = {
            "system_instruction": req.system,
            "max_output_tokens": req.max_tokens,
        }
        if req.output_schema is not None:
            config["response_mime_type"] = "application/json"
            config["response_schema"] = req.output_schema
        if req.model.startswith("gemini-3") and req.effort in _LEVELS:
            config["thinking_config"] = types.ThinkingConfig(thinking_level=_LEVELS[req.effort])  # type: ignore[arg-type]
        try:
            response = self._client.models.generate_content(  # pyright: ignore[reportUnknownMemberType]
                model=req.model,
                contents=_contents(req),  # type: ignore[arg-type]
                config=config,  # type: ignore[arg-type]
            )
        except Exception as exc:
            if _retryable(exc):
                raise LLMRetryable(f"{type(exc).__name__}: {exc}") from exc
            raise

        usage = _usage(response.usage_metadata)
        feedback = response.prompt_feedback
        if feedback is not None and feedback.block_reason is not None:
            raise LLMRefusal(f"prompt blocked: {_name(feedback.block_reason)}", usage=usage)
        candidate = response.candidates[0] if response.candidates else None
        finish = _name(candidate.finish_reason) if candidate else ""
        if finish in _BLOCKED:
            raise LLMRefusal(f"response blocked: {finish}", usage=usage)

        text = response.text or ""
        if not text:
            raise LLMOutputInvalid("empty generation", usage=usage)
        parsed = None
        if req.output_schema is not None:
            parsed = response.parsed
            if not isinstance(parsed, req.output_schema):
                raise LLMOutputInvalid("output does not match schema", usage=usage)
        return LLMResponse(
            text=text,
            parsed=parsed,
            usage=usage or Usage(input_tokens=0, output_tokens=0),
            usage_missing=usage is None,
            stop_reason=finish,
            model=response.model_version or req.model,
        )

    def count_tokens(self, req: LLMRequest) -> int:
        try:
            result = self._client.models.count_tokens(  # pyright: ignore[reportUnknownMemberType]
                model=req.model,
                # `count_tokens` rejects `system_instruction` on the Developer API, so the system
                # text is counted as a leading content block.
                contents=[{"role": "user", "parts": [{"text": req.system}]}, *_contents(req)],  # type: ignore[arg-type]
            )
        except Exception as exc:
            if _retryable(exc):
                raise LLMRetryable(f"{type(exc).__name__}: {exc}") from exc
            raise
        return result.total_tokens or 0
