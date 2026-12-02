"""OpenAI provider (Responses API), also usable with OpenAI-compatible servers via `base_url`.

SDK notes (openai 3.61.0; the SDK uses `httpx2`): `responses.parse` parses inside the call, so
unparsable output raises before `usage` can be read, and the brief's "refusal item" check could not
run first. We therefore use `responses.create` with
`text={"format": {"type": "json_schema", "strict": True, ...}}` (schema from the SDK's
`openai.lib._pydantic.to_strict_json_schema`, the same transform `parse` applies), inspect output
items for a refusal first, then validate with pydantic so usage rides on `LLMOutputInvalid` and
`LLMRefusal`. `reasoning={"effort": ...}` is sent as named in the brief. OpenAI's `input_tokens`
includes cached tokens; `Usage` keeps them disjoint (`input_tokens` excludes `cache_read_tokens`).
The client is built with `max_retries=0` and an explicit timeout; the engine owns retries. With a
`base_url`, a 400 that rejects `reasoning` drops it and retries once, remembered per instance.
The match is a plain substring test for "reasoning" on the 400 text (compat servers have no
stable error code), bounded to one retry, compat only.
"""

from __future__ import annotations

import math
from typing import Any

import openai
from openai.lib._pydantic import to_strict_json_schema

from firstline.llm.types import (
    LLMOutputInvalid,
    LLMRefusal,
    LLMRequest,
    LLMResponse,
    LLMRetryable,
    Usage,
    schema_error_summary,
)

_TIMEOUT_S = 120.0
_RETRYABLE = (
    openai.RateLimitError,
    openai.InternalServerError,
    openai.APIConnectionError,  # includes APITimeoutError
)


def _usage(raw: Any) -> Usage | None:
    if raw is None:
        return None
    cached = getattr(getattr(raw, "input_tokens_details", None), "cached_tokens", 0) or 0
    return Usage(
        input_tokens=max((raw.input_tokens or 0) - cached, 0),
        output_tokens=raw.output_tokens or 0,
        cache_read_tokens=cached,
    )


def _refusal_text(response: Any) -> str | None:
    for item in response.output:
        if getattr(item, "type", None) != "message":
            continue
        for part in item.content:
            if getattr(part, "type", None) == "refusal":
                return part.refusal or "unspecified"
    return None


class OpenAIProvider:
    name = "openai"

    def __init__(
        self,
        api_key: str,
        *,
        base_url: str | None = None,
        client: openai.OpenAI | None = None,
    ) -> None:
        self._client = client or openai.OpenAI(
            api_key=api_key, base_url=base_url, max_retries=0, timeout=_TIMEOUT_S
        )
        self._compat = base_url is not None
        self._send_reasoning = True

    def _create(self, req: LLMRequest) -> Any:
        kwargs: dict[str, Any] = {
            "model": req.model,
            "instructions": req.system,
            "input": req.messages,
            "max_output_tokens": req.max_tokens,
        }
        if self._send_reasoning:
            kwargs["reasoning"] = {"effort": req.effort}
        if req.output_schema is not None:
            kwargs["text"] = {
                "format": {
                    "type": "json_schema",
                    "name": req.output_schema.__name__,
                    "strict": True,
                    "schema": to_strict_json_schema(req.output_schema),
                }
            }
        return self._client.responses.create(**kwargs)  # pyright: ignore[reportUnknownVariableType]

    def complete(self, req: LLMRequest) -> LLMResponse:
        try:
            try:
                response = self._create(req)
            except openai.BadRequestError as exc:
                if not (self._compat and self._send_reasoning and "reasoning" in str(exc).lower()):
                    raise
                self._send_reasoning = False
                response = self._create(req)
        except _RETRYABLE as exc:
            raise LLMRetryable(f"{type(exc).__name__}: {exc}") from exc

        usage = _usage(response.usage)
        refusal = _refusal_text(response)
        if refusal is not None:
            raise LLMRefusal(refusal, usage=usage)

        text = response.output_text
        if response.status == "failed" or not text:
            raise LLMOutputInvalid(f"no output (status={response.status})", usage=usage)
        parsed = None
        if req.output_schema is not None:
            try:
                parsed = req.output_schema.model_validate_json(text)
            except ValueError as exc:  # pydantic ValidationError is a ValueError
                raise LLMOutputInvalid(
                    f"output does not match schema: {schema_error_summary(exc)}", usage=usage
                ) from exc
        details = getattr(response, "incomplete_details", None)
        return LLMResponse(
            text=text,
            parsed=parsed,
            usage=usage or Usage(input_tokens=0, output_tokens=0),
            usage_missing=usage is None,
            stop_reason=(details.reason if details else None) or response.status or "",
            model=response.model,
        )

    def count_tokens(self, req: LLMRequest) -> int:
        """Conservative offline estimate: characters / 3, rounded up (no network)."""
        chars = len(req.system) + sum(len(str(m.get("content", ""))) for m in req.messages)
        return math.ceil(chars / 3)
