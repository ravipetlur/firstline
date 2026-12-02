"""Anthropic provider (default backend; default model `claude-opus-5-5`).

SDK notes (anthropic 2.16.0): `beta.messages.parse` accepts `output_format`, `betas` and
`fallbacks`, but it parses inside the call, so a refusal (empty content) or unparsable output
raises before `stop_reason` and `usage` can be read. We therefore use `beta.messages.create` with
`output_config={"effort": ..., "format": {"type": "json_schema", "schema": ...}}` (schema from
`anthropic.transform_schema`), check `stop_reason` first, then validate with pydantic. This keeps
usage available on invalid output so the gateway can settle the call. `betas` and `fallbacks` are
real SDK parameters (no `extra_body`). We never send `tool_choice` (forced tool choice is a 400 on
Opus 5.5) or `thinking` (adaptive by default). The client is built with `max_retries=0`; the
engine owns retries.
"""

from __future__ import annotations

from typing import Any

import anthropic

from firstline.llm.types import (
    LLMOutputInvalid,
    LLMRefusal,
    LLMRequest,
    LLMResponse,
    LLMRetryable,
    Usage,
    schema_error_summary,
)

_BETAS = ["server-side-fallback-2026-07-01"]
_TIMEOUT_S = 120.0
_RETRYABLE = (
    anthropic.RateLimitError,
    anthropic.InternalServerError,
    anthropic.APIConnectionError,  # includes APITimeoutError
)


def _usage(raw: Any) -> Usage:
    return Usage(
        input_tokens=raw.input_tokens or 0,
        output_tokens=raw.output_tokens or 0,
        cache_read_tokens=getattr(raw, "cache_read_input_tokens", None) or 0,
        cache_write_tokens=getattr(raw, "cache_creation_input_tokens", None) or 0,
    )


class AnthropicProvider:
    name = "anthropic"

    def __init__(self, api_key: str, *, client: anthropic.Anthropic | None = None) -> None:
        self._client = client or anthropic.Anthropic(
            api_key=api_key, max_retries=0, timeout=_TIMEOUT_S
        )

    def complete(self, req: LLMRequest) -> LLMResponse:
        messages: Any = req.messages  # provider-neutral dicts; the API validates them
        output_config: dict[str, Any] = {"effort": req.effort}
        if req.output_schema is not None:
            output_config["format"] = {
                "type": "json_schema",
                "schema": anthropic.transform_schema(req.output_schema),
            }
        try:
            message = self._client.beta.messages.create(
                model=req.model,
                max_tokens=req.max_tokens,
                system=req.system,
                messages=messages,
                output_config=output_config,  # type: ignore[arg-type]
                betas=_BETAS,
                fallbacks="default",
            )
        except _RETRYABLE as exc:
            raise LLMRetryable(f"{type(exc).__name__}: {exc}") from exc

        usage = _usage(message.usage)
        if message.stop_reason == "refusal":
            details = getattr(message, "stop_details", None)
            raise LLMRefusal(getattr(details, "category", None) or "unspecified", usage=usage)

        text = "".join(b.text for b in message.content if b.type == "text")
        parsed = None
        if req.output_schema is not None:
            try:
                parsed = req.output_schema.model_validate_json(text)
            except ValueError as exc:  # pydantic ValidationError is a ValueError
                raise LLMOutputInvalid(
                    f"output does not match schema: {schema_error_summary(exc)}", usage=usage
                ) from exc
        return LLMResponse(
            text=text,
            parsed=parsed,
            usage=usage,
            stop_reason=message.stop_reason or "",
            model=message.model,
        )

    def count_tokens(self, req: LLMRequest) -> int:
        messages: Any = req.messages
        try:
            result = self._client.messages.count_tokens(
                model=req.model, system=req.system, messages=messages
            )
        except _RETRYABLE as exc:
            raise LLMRetryable(f"{type(exc).__name__}: {exc}") from exc
        return result.input_tokens
