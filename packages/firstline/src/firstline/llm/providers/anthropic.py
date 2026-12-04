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

Tool calling (`converse`) makes the same `beta.messages.create` call, with the same
`betas=["server-side-fallback-2026-07-01"]` and `fallbacks="default"`, plus:

- `tools`: one `BetaToolParam` per tool, `{"name", "description", "input_schema"}`. A strict tool
  adds `"strict": True`, and its schema comes from `anthropic.transform_schema` (it closes every
  object and moves keywords strict mode lacks, such as `minLength` and `maximum`, into the
  description). A non-strict tool sends its schema as given, without `strict`.
- `output_config={"effort": effort}`: all five levels pass through
  (`BetaOutputConfigParam.effort` is `low | medium | high | xhigh | max`).
- `cache_control={"type": "ephemeral"}` at the top level (automatic prompt caching: every turn
  resends a growing prefix).
- `timeout=req.timeout_s`, the SDK's per-request override; the client's 120 s default applies
  only to `complete` and `count_tokens`.
- No `tool_choice`, `thinking` or `disable_parallel_tool_use`.

Messages: a `UserTurn` is `{"role": "user", "content": text}`. An `AssistantTurn` is
`{"role": "assistant", "content": blocks}`, where `blocks` are the response's content blocks as
`block.to_dict(mode="json", warnings=False)`: the fields the API sent, under their API names,
which is what `BetaMessage.to_param()` sends back. Thinking, `redacted_thinking` and `fallback`
blocks go back unchanged and in place. A turn with no state is rebuilt from its text and calls;
one holding another adapter's state raises `ValueError` (only the adapter that made a state
reads it). A non-streaming response leaves out a declined partial
entirely, so its content needs none of the omissions the echo rule asks for after a streamed
mid-output fallback. A turn with no content is not sent (the API rejects an empty assistant
message, and two user messages in a row are one turn). A `ToolResultsTurn` is one user message
of `tool_result` blocks (`tool_use_id`, `content`, `is_error`) in call order, then the note as a
`text` block.

Response: the `text` blocks give the turn's text and the `tool_use` blocks (`id`, `name`,
`input`) its calls. `stop_reason` maps `tool_use` and `end_turn` to themselves, `max_tokens` and
`model_context_window_exceeded` to `max_tokens`, and anything else to `other`; `refusal` raises
`LLMRefusal`, whose `model_usage` is the per-model usage below and whose `usage` is its sum. At
`max_tokens`, a `tool_use` block that ends the content was cut off (its `input` may still parse
as a valid but partial object), so it comes back as a `ToolCall` with an error and no arguments.
Usage: when a fallback served the response (a `fallback_message` entry in `usage.iterations`),
top-level `usage` covers only the serving attempt, so the iterations are summed per `model` (an
entry without a model ran on the requested model). Usage is reported under the requested model
(`req.model`, which is what pricing keys on), whatever snapshot id the vendor reports; only a
fallback attempt is reported under its own model. Every iteration counts, a declined attempt
included, though the vendor may not bill one: the usage can overstate the charge, never
understate it. Otherwise the top-level `usage` is reported under the requested model.

Errors: an `APIStatusError` with status 429 or 5xx (`RateLimitError`, `InternalServerError`, 529
overloaded) raises `LLMRetryable(maybe_billed=False)`, and any other 4xx raises
`LLMRejected(status)`; `APIConnectionError` (which includes `APITimeoutError`) raises
`LLMRetryable`, with `maybe_billed=False` when the connection was never made (the SDK chains the
`httpx2.ConnectError` or `httpx2.ConnectTimeout` as `__cause__`) and True otherwise (a read
timeout or a connection dropped after the request went out). Their messages carry the
exception's type name only, and the vendor exception is not chained, so vendor text (which can
echo the request) never reaches a log.

`model_available` calls `models.retrieve(model)` (`GET /v1/models/{model_id}`): a model gives
True, `NotFoundError` False, a 401 or 403 (the key was refused) raises `LLMRejected(status)`, and
any other `APIError` None.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal, cast

import anthropic

from firstline.llm.converse import (
    AssistantTurn,
    ConverseRequest,
    ConverseResponse,
    ModelUsage,
    ToolCall,
    ToolResultsTurn,
    ToolSpec,
    Turn,
    UserTurn,
)
from firstline.llm.providers._shared import (
    CUT_OFF,
    FOREIGN_STATE,
    NOT_OBJECT,
    connection_error,
    status_error,
)
from firstline.llm.types import (
    LLMOutputInvalid,
    LLMRefusal,
    LLMRejected,
    LLMRequest,
    LLMResponse,
    LLMRetryable,
    Usage,
    schema_error_summary,
)

_BETAS = ["server-side-fallback-2026-07-01"]
_TIMEOUT_S = 120.0
_AUTH_FAILURES = frozenset({401, 403})  # the key was refused: `model_available` raises
_RETRYABLE = (
    anthropic.RateLimitError,
    anthropic.InternalServerError,
    anthropic.APIConnectionError,  # includes APITimeoutError
)
_Stop = Literal["tool_use", "end_turn", "max_tokens", "other"]
_STOPS: dict[str, _Stop] = {
    "tool_use": "tool_use",
    "end_turn": "end_turn",
    "max_tokens": "max_tokens",
    "model_context_window_exceeded": "max_tokens",
}


def _usage(raw: Any) -> Usage:
    return Usage(
        input_tokens=raw.input_tokens or 0,
        output_tokens=raw.output_tokens or 0,
        cache_read_tokens=getattr(raw, "cache_read_input_tokens", None) or 0,
        cache_write_tokens=getattr(raw, "cache_creation_input_tokens", None) or 0,
    )


@dataclass(frozen=True)
class _Replay:
    """A response's content blocks as JSON, sent back unchanged on the next request."""

    content_json: str


def _tool_param(spec: ToolSpec) -> dict[str, Any]:
    if spec.strict:
        source = spec.input_model or dict(spec.input_schema or {})
        return {
            "name": spec.name,
            "description": spec.description,
            "input_schema": anthropic.transform_schema(source),
            "strict": True,
        }
    if spec.input_model is not None:
        schema: dict[str, Any] = spec.input_model.model_json_schema()
    else:
        schema = dict(spec.input_schema or {})
    return {"name": spec.name, "description": spec.description, "input_schema": schema}


def _assistant_content(turn: AssistantTurn) -> list[Any]:
    if isinstance(turn.state, _Replay):
        return json.loads(turn.state.content_json)
    if turn.state is not None:  # another adapter's state: never guessed at
        raise ValueError(FOREIGN_STATE)
    # A turn with no state: rebuild it from the neutral fields.
    blocks: list[Any] = [{"type": "text", "text": turn.text}] if turn.text else []
    for call in turn.tool_calls:
        args = dict(call.arguments) if call.arguments is not None else {}
        blocks.append({"type": "tool_use", "id": call.id, "name": call.name, "input": args})
    return blocks


def _messages(turns: Sequence[Turn]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for turn in turns:
        if isinstance(turn, UserTurn):
            out.append({"role": "user", "content": turn.text})
        elif isinstance(turn, AssistantTurn):
            content = _assistant_content(turn)
            if content:
                out.append({"role": "assistant", "content": content})
        else:
            out.append({"role": "user", "content": _results(turn)})
    return out


def _results(turn: ToolResultsTurn) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = [
        {
            "type": "tool_result",
            "tool_use_id": r.call_id,
            "content": r.content,
            "is_error": r.is_error,
        }
        for r in turn.results
    ]
    if turn.note:
        blocks.append({"type": "text", "text": turn.note})
    return blocks


def _tool_calls(content: Sequence[Any], cut: bool) -> tuple[ToolCall, ...]:
    calls: list[ToolCall] = []
    for i, block in enumerate(content):
        if block.type != "tool_use":
            continue
        args: object = block.input
        if cut and i == len(content) - 1:
            calls.append(ToolCall(block.id, block.name, None, error=CUT_OFF))
        elif not isinstance(args, dict):
            calls.append(ToolCall(block.id, block.name, None, error=NOT_OBJECT))
        else:
            calls.append(ToolCall(block.id, block.name, dict(cast("dict[str, object]", args))))
    return tuple(calls)


def _model_usages(message: Any, requested: str) -> tuple[ModelUsage, ...]:
    iterations: list[Any] = list(getattr(message.usage, "iterations", None) or [])
    if not any(getattr(it, "type", None) == "fallback_message" for it in iterations):
        return (ModelUsage(requested, _usage(message.usage)),)
    totals: dict[str, Usage] = {}
    for it in iterations:
        # Only a fallback attempt ran on another model; the rest is the requested model's.
        fallback = getattr(it, "type", None) == "fallback_message"
        model = (getattr(it, "model", None) or requested) if fallback else requested
        usage = _usage(it)
        seen = totals.get(model)
        totals[model] = (
            usage
            if seen is None
            else Usage(
                input_tokens=seen.input_tokens + usage.input_tokens,
                output_tokens=seen.output_tokens + usage.output_tokens,
                cache_read_tokens=seen.cache_read_tokens + usage.cache_read_tokens,
                cache_write_tokens=seen.cache_write_tokens + usage.cache_write_tokens,
            )
        )
    return tuple(ModelUsage(model, usage) for model, usage in totals.items())


def _summed(usages: Sequence[ModelUsage]) -> Usage:
    return Usage(
        input_tokens=sum(u.usage.input_tokens for u in usages),
        output_tokens=sum(u.usage.output_tokens for u in usages),
        cache_read_tokens=sum(u.usage.cache_read_tokens for u in usages),
        cache_write_tokens=sum(u.usage.cache_write_tokens for u in usages),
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

    def converse(self, req: ConverseRequest) -> ConverseResponse:
        messages: Any = _messages(req.turns)
        tools: Any = [_tool_param(spec) for spec in req.tools]
        try:
            message = self._client.beta.messages.create(
                model=req.model,
                max_tokens=req.max_tokens,
                system=req.system,
                messages=messages,
                tools=tools,
                output_config={"effort": req.effort},
                cache_control={"type": "ephemeral"},
                betas=_BETAS,
                fallbacks="default",
                timeout=req.timeout_s,
            )
        except anthropic.APIConnectionError as exc:  # includes APITimeoutError
            raise connection_error(exc) from None
        except anthropic.APIStatusError as exc:
            mapped = status_error(exc, exc.status_code)
            if mapped is None:
                raise
            raise mapped from None

        usage = _model_usages(message, req.model)
        if message.stop_reason == "refusal":
            details = getattr(message, "stop_details", None)
            category = getattr(details, "category", None) or "unspecified"
            raise LLMRefusal(category, usage=_summed(usage), model_usage=usage)

        stop: _Stop = _STOPS.get(message.stop_reason or "", "other")
        content = list(message.content)
        turn = AssistantTurn(
            text="".join(b.text for b in content if b.type == "text"),
            tool_calls=_tool_calls(content, cut=stop == "max_tokens"),
            # warnings=False: pydantic's serializer warning would quote the model's arguments.
            state=_Replay(json.dumps([b.to_dict(mode="json", warnings=False) for b in content])),
        )
        return ConverseResponse(turn=turn, usage=usage, stop=stop)

    def model_available(self, model: str) -> bool | None:
        try:
            self._client.models.retrieve(model)
        except anthropic.NotFoundError:
            return False
        except anthropic.APIStatusError as exc:
            if exc.status_code in _AUTH_FAILURES:
                raise LLMRejected(exc.status_code) from None
            return None
        except anthropic.APIError:
            return None
        return True
