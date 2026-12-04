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

Tool calling (`converse`) is `models.generate_content` with `config` (a dict the SDK validates into
`GenerateContentConfig`):

- `tools=[Tool(function_declarations=[FunctionDeclaration(name, description,
  parameters_json_schema), ...])]` (the SDK writes `parameters_json_schema` snake_case on the wire,
  as it does `thinking_level`; the API accepts proto field names).
  A strict tool's schema comes from `model_json_schema()` or the given dict with `$ref`s inlined,
  every object closed (`additionalProperties: false`) and `default` dropped; Gemini has no strict
  flag and supports bounds such as `minLength`, so those stay. A non-strict tool's schema is sent
  as given.
- `automatic_function_calling={"disable": True}`; no `tool_config` (tool choice is never forced).
- `system_instruction`, `max_output_tokens`, and `thinking_config` from the same mapping as
  `complete` (`gemini-3*` only; `low`, `medium` and `high` pass through; `xhigh` and `max` become
  HIGH, the highest level `ThinkingLevel` has).
- `http_options={"timeout": <milliseconds>}`, the SDK's per-request override of the client timeout.

`contents`: a `UserTurn` is a user content with one text part. An `AssistantTurn` goes back as the
candidate's `types.Content` object exactly as received (thought signatures on the parts included;
`AssistantTurn.state`); a turn with no state is rebuilt from its text and calls, and one holding
another adapter's state raises `ValueError` (only the adapter that made a state reads it). A
model turn with no parts is left out (the API rejects an empty content). A `ToolResultsTurn` is
one user content: a `function_response` part per result in call order (`name`,
`response={"output": text}`, or `{"error": text}` for an error result; `id` only when the call
part carried one), then the note as a text part. A user content that would follow another
(after a left-out model turn) is merged into it, as roles must alternate.

Response: the first candidate's `content.parts`. A part with `function_call` is a call (`name`,
`args`); a call without an `id` is named `call-<turn>-<n>`, where `<turn>` counts the assistant
turns before this one and `<n>` is the call's 0-based position. Text is the parts that are text and
not `thought`. A call at the end of a response whose `finish_reason` is MAX_TOKENS is cut off: it is
returned with no arguments and a fixed error. Stop: MAX_TOKENS is `max_tokens`; otherwise calls
give `tool_use`, STOP `end_turn`, anything else `other`. A blocked prompt (`prompt_feedback.
block_reason`) or a blocked finish reason raises `LLMRefusal` (fixed text, with usage per model).
Usage is `usage_metadata` under the requested model (`req.model`, which pricing keys on).

Errors: `ServerError` and a 429 `ClientError` raise `LLMRetryable(maybe_billed=False)`, any other
4xx `LLMRejected(status)`. The SDK does not wrap transport errors: the `httpx`/`httpx2` exception
propagates as is, so a transport error is `LLMRetryable`, with `maybe_billed=False` only when it is
a `ConnectError` or `ConnectTimeout` (nothing was sent). Messages carry the exception's type name
only, raised `from None`.

`model_available` calls `models.get(model=...)`: a model gives True, a 404 False, a 401 or 403
(the key was refused) raises `LLMRejected(status)`, any other error None.
"""

from __future__ import annotations

import copy
from collections.abc import Sequence
from typing import Any, Literal

from google import genai
from google.genai import errors, types

from firstline.llm.converse import (
    AssistantTurn,
    ConverseRequest,
    ConverseResponse,
    ToolCall,
    ToolResultsTurn,
    ToolSpec,
    Turn,
    UserTurn,
)
from firstline.llm.providers._shared import CUT_OFF, FOREIGN_STATE, REFUSED
from firstline.llm.types import (
    LLMOutputInvalid,
    LLMRefusal,
    LLMRejected,
    LLMRequest,
    LLMResponse,
    LLMRetryable,
    ModelUsage,
    Usage,
)

_TIMEOUT_MS = 120_000
_AUTH_FAILURES = frozenset({401, 403})  # the key was refused: `model_available` raises
_BLOCKED = {"SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII", "IMAGE_SAFETY"}
# `xhigh` and `max` map to the highest level Gemini accepts.
_LEVELS = {"low": "LOW", "medium": "MEDIUM", "high": "HIGH", "xhigh": "HIGH", "max": "HIGH"}
_Stop = Literal["tool_use", "end_turn", "max_tokens", "other"]


def _name(value: Any) -> str:
    return str(getattr(value, "name", value) or "")


def _is_transport_error(exc: Exception) -> bool:
    return any(
        c.__name__ == "TransportError" and c.__module__.startswith("httpx")
        for c in type(exc).__mro__
    )


def _thinking_config(model: str, effort: str) -> types.ThinkingConfig | None:
    """The thinking level for `effort`, shared by `complete` and `converse` (`gemini-3*` only)."""
    if model.startswith("gemini-3") and effort in _LEVELS:
        return types.ThinkingConfig(thinking_level=_LEVELS[effort])  # type: ignore[arg-type]
    return None


def _never_connected(exc: Exception) -> bool:
    return any(
        c.__name__ in ("ConnectError", "ConnectTimeout") and c.__module__.startswith("httpx")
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


def _inline_refs(node: Any, defs: dict[str, Any], depth: int = 0) -> Any:
    """`node` with each `$ref` replaced by its definition and the `$defs` and `default` keywords
    dropped. A `$ref`'s sibling keywords (pydantic puts a field's `description` there) are kept,
    over the definition's own. The names under `properties` are field names, not keywords: a
    field called `default` stays."""
    if isinstance(node, list):
        return [_inline_refs(n, defs, depth) for n in node]  # pyright: ignore[reportUnknownVariableType]
    if not isinstance(node, dict):
        return node
    schema: dict[str, Any] = node  # pyright: ignore[reportUnknownVariableType]
    out: dict[str, Any] = {}
    ref = schema.get("$ref")
    name = ref.rsplit("/", 1)[-1] if isinstance(ref, str) else ""
    inlined = name in defs and depth < 16
    if inlined:
        out.update(_inline_refs(defs[name], defs, depth + 1))
    for key, value in schema.items():
        if key in ("$defs", "default") or (key == "$ref" and inlined):
            continue
        if key == "properties" and isinstance(value, dict):
            fields: dict[str, Any] = value  # pyright: ignore[reportUnknownVariableType]
            out[key] = {field: _inline_refs(sub, defs, depth) for field, sub in fields.items()}
        else:
            out[key] = _inline_refs(value, defs, depth)
    return out


def _close(node: Any) -> None:
    """Close every object schema (`additionalProperties: false`) in place."""
    if isinstance(node, list):
        for n in node:  # pyright: ignore[reportUnknownVariableType]
            _close(n)
    elif isinstance(node, dict):
        schema: dict[str, Any] = node  # pyright: ignore[reportUnknownVariableType]
        if schema.get("type") == "object" and "properties" in schema:
            schema.setdefault("additionalProperties", False)
        for key, value in schema.items():
            if key != "properties":
                _close(value)
        props = schema.get("properties")
        if isinstance(props, dict):
            for sub in props.values():  # pyright: ignore[reportUnknownVariableType]
                _close(sub)


def _declaration(spec: ToolSpec) -> types.FunctionDeclaration:
    if spec.input_model is not None:
        schema: dict[str, Any] = spec.input_model.model_json_schema()
    else:
        schema = copy.deepcopy(dict(spec.input_schema or {}))
    if spec.strict:
        schema = _inline_refs(schema, dict(schema.get("$defs") or {}))
        _close(schema)
    # A typed object, so the SDK sends it as `parameters_json_schema` (snake_case on the wire,
    # which the API accepts) and leaves the schema's own keys (property names included) as they
    # are.
    return types.FunctionDeclaration(
        name=spec.name, description=spec.description, parameters_json_schema=schema
    )


def _call_ids(content: types.Content) -> set[str]:
    return {
        p.function_call.id for p in content.parts or () if p.function_call and p.function_call.id
    }


def _add_user(out: list[dict[str, Any] | types.Content], content: dict[str, Any]) -> None:
    """Append a user content, merging into a user content just before it (roles alternate)."""
    last = out[-1] if out else None
    if isinstance(last, dict) and last["role"] == "user":
        last["parts"].extend(content["parts"])
    else:
        out.append(content)


def _contents_for(turns: Sequence[Turn]) -> list[dict[str, Any] | types.Content]:
    out: list[dict[str, Any] | types.Content] = []
    native: set[str] = set()  # call ids the vendor made (the rest are ours: never sent back)
    for turn in turns:
        if isinstance(turn, UserTurn):
            _add_user(out, {"role": "user", "parts": [{"text": turn.text}]})
        elif isinstance(turn, AssistantTurn):
            state = turn.state
            if isinstance(state, types.Content):
                native = _call_ids(state)
                # The API rejects a content without parts: an empty turn is left out.
                if state.parts:
                    out.append(state)
                continue
            if state is not None:  # another adapter's state: never guessed at
                raise ValueError(FOREIGN_STATE)
            native = set()
            parts: list[dict[str, Any]] = [{"text": turn.text}] if turn.text else []
            for call in turn.tool_calls:
                args = dict(call.arguments) if call.arguments is not None else {}
                parts.append({"function_call": {"name": call.name, "args": args}})
            if parts:
                out.append({"role": "model", "parts": parts})
        else:
            _add_user(out, _results(turn, native))
    return out


def _results(turn: ToolResultsTurn, native: set[str]) -> dict[str, Any]:
    parts: list[dict[str, Any]] = []
    for r in turn.results:
        response = {"error": r.content} if r.is_error else {"output": r.content}
        part: dict[str, Any] = {"name": r.name, "response": response}
        if r.call_id in native:
            part["id"] = r.call_id
        parts.append({"function_response": part})
    if turn.note:
        parts.append({"text": turn.note})
    return {"role": "user", "parts": parts}


def _tool_calls(parts: Sequence[types.Part], turn_index: int, cut: bool) -> tuple[ToolCall, ...]:
    calls: list[ToolCall] = []
    for i, part in enumerate(parts):
        fc = part.function_call
        if fc is None:
            continue
        call_id = fc.id or f"call-{turn_index}-{len(calls)}"
        name = fc.name or ""
        if cut and i == len(parts) - 1:
            calls.append(ToolCall(call_id, name, None, error=CUT_OFF))
        else:
            calls.append(ToolCall(call_id, name, dict(fc.args or {})))
    return tuple(calls)


def _map_error(exc: Exception) -> Exception | None:
    """The neutral error for a vendor or transport failure, or None to propagate it."""
    if isinstance(exc, errors.APIError):
        code = int(exc.code or 0)
        if isinstance(exc, errors.ServerError) or code == 429 or code >= 500:
            return LLMRetryable(type(exc).__name__, maybe_billed=False)
        if 400 <= code < 500:
            return LLMRejected(code)
        return None
    if _is_transport_error(exc):
        return LLMRetryable(type(exc).__name__, maybe_billed=not _never_connected(exc))
    return None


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
        thinking = _thinking_config(req.model, req.effort)
        if thinking is not None:
            config["thinking_config"] = thinking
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

    def converse(self, req: ConverseRequest) -> ConverseResponse:
        config: dict[str, Any] = {
            "system_instruction": req.system,
            "max_output_tokens": req.max_tokens,
            "automatic_function_calling": {"disable": True},
            "http_options": {"timeout": int(req.timeout_s * 1000)},
        }
        if req.tools:
            config["tools"] = [
                types.Tool(function_declarations=[_declaration(t) for t in req.tools])
            ]
        thinking = _thinking_config(req.model, req.effort)
        if thinking is not None:
            config["thinking_config"] = thinking
        try:
            response = self._client.models.generate_content(  # pyright: ignore[reportUnknownMemberType]
                model=req.model,
                contents=_contents_for(req.turns),
                config=config,  # type: ignore[arg-type]
            )
        except Exception as exc:
            mapped = _map_error(exc)
            if mapped is None:
                raise
            raise mapped from None

        raw = _usage(response.usage_metadata)
        usage = (ModelUsage(req.model, raw or Usage(input_tokens=0, output_tokens=0)),)
        feedback = response.prompt_feedback
        candidate = response.candidates[0] if response.candidates else None
        finish = _name(candidate.finish_reason) if candidate else ""
        blocked = (feedback is not None and feedback.block_reason is not None) or finish in _BLOCKED
        if blocked:
            raise LLMRefusal(REFUSED, usage=raw, model_usage=usage if raw else ())

        content = candidate.content if candidate else None
        parts = list(content.parts or ()) if content else []
        cut = finish == "MAX_TOKENS"
        turn_index = sum(isinstance(t, AssistantTurn) for t in req.turns)
        calls = _tool_calls(parts, turn_index, cut)
        stop: _Stop
        if cut:
            stop = "max_tokens"
        elif calls:
            stop = "tool_use"
        elif finish == "STOP":
            stop = "end_turn"
        else:
            stop = "other"
        turn = AssistantTurn(
            text="".join(p.text for p in parts if p.text and not p.thought),
            tool_calls=calls,
            state=content,
        )
        return ConverseResponse(turn=turn, usage=usage, stop=stop, usage_missing=raw is None)

    def model_available(self, model: str) -> bool | None:
        try:
            self._client.models.get(model=model)
        except errors.APIError as exc:
            if exc.code in _AUTH_FAILURES:
                raise LLMRejected(exc.code) from None
            return False if exc.code == 404 else None
        except Exception as exc:
            if _is_transport_error(exc):
                return None
            raise
        return True
