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
`base_url`, a 400 that rejects `store`, `include` or `reasoning` drops that one field and retries,
remembered per instance and shared by `complete` and `converse`; each field is dropped at most
once. A structured error `param` decides when the 400 has one; otherwise (compat servers have no
stable error code) the rejection phrase must sit directly beside the quoted field (a bare
word or a "not persisted" message never counts), `include` before `store` before `reasoning`.
Dropping `store` logs one fixed warning per
instance. The text is used to match and never surfaced. Compat only.

Every call sends `store=False` (nothing is kept on the vendor's side).

Tool calling (`converse`) is `responses.create` with:

- `tools`: one `FunctionToolParam` per tool, `{"type": "function", "name", "description",
  "parameters", "strict"}`. A strict tool's schema is closed (`additionalProperties: false`) and
  every property is `required`: a property that was optional becomes nullable
  (`anyOf: [schema, {"type": "null"}]`), as strict mode demands. Keywords strict mode lacks
  (`minLength`, `maxLength`, `minimum`, `maximum`, `exclusiveMinimum`, `exclusiveMaximum`,
  `multipleOf`, `minItems`, `maxItems`) and `default` are dropped; the bound stays as a hint in
  the description. The closing pass is the SDK's `_ensure_strict_json_schema`. A non-strict tool
  sends `strict: False` and its schema as given.
- `include=["reasoning.encrypted_content"]`, `reasoning={"effort": ...}` (`low`, `medium` and
  `high` pass through; `xhigh` and `max` become `high`), `max_output_tokens`, `instructions`,
  `store=False` and `timeout=req.timeout_s` (the SDK's per-request override).
- No `tool_choice`, `parallel_tool_calls` or `previous_response_id`.

Input items: a `UserTurn` is `{"role": "user", "content": text}`. An `AssistantTurn` goes back as
the response's output items, each as `item.to_dict(mode="json", warnings=False)` (the fields the
API sent, under their API names; reasoning items carry their `encrypted_content`). A turn with
no state is rebuilt from its text and calls; one holding another adapter's state raises
`ValueError` (only the adapter that made a state reads it). A `ToolResultsTurn` is one
`function_call_output` item (`call_id`, `output`) per result in call order, an error result's
output prefixed "Error: " (the item has no error flag), then the note as a user message.

Response: `function_call` items (`call_id`, `name`, `arguments` as a JSON string) are the calls;
arguments that are not a JSON object give a `ToolCall` with an error and no arguments, and so does
a last output item that is a call when the response stopped at `max_output_tokens`. The text is
the `output_text` parts of the `message` items. Stop: `incomplete_details.reason ==
"max_output_tokens"` is `max_tokens`; otherwise calls give `tool_use`, a `completed` response
`end_turn` and anything else `other`. A `refusal` part raises `LLMRefusal` (fixed text, with the
usage). Usage is `usage` with cached tokens split out, under the requested model (`req.model`,
which pricing keys on; the vendor reports a dated snapshot id).

Errors: 429 and 5xx raise `LLMRetryable(maybe_billed=False)`, any other 4xx `LLMRejected(status)`,
and `APIConnectionError` `LLMRetryable`, with `maybe_billed=False` when the connection was never
made (`httpx2.ConnectError` or `httpx2.ConnectTimeout` as `__cause__`). Messages carry the
exception's type name only, raised `from None`.

`model_available` calls `models.retrieve(model)`: a model gives True, `NotFoundError` False, any
other `APIError` None; with a `base_url`, a 404 or any error gives None (compat servers rarely
implement the lookup). A 401 or 403 (the key was refused) raises `LLMRejected(status)` on any
endpoint.
"""

from __future__ import annotations

import copy
import json
import logging
import math
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal, cast

import openai
from openai.lib._pydantic import (
    _ensure_strict_json_schema,  # pyright: ignore[reportPrivateUsage]
    to_strict_json_schema,
)

from firstline.llm.converse import (
    AssistantTurn,
    ConverseEffort,
    ConverseRequest,
    ConverseResponse,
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
    REFUSED,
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
    ModelUsage,
    Usage,
    schema_error_summary,
)

_TIMEOUT_S = 120.0
_AUTH_FAILURES = frozenset({401, 403})  # the key was refused: `model_available` raises
_RETRYABLE = (
    openai.RateLimitError,
    openai.InternalServerError,
    openai.APIConnectionError,  # includes APITimeoutError
)
_Stop = Literal["tool_use", "end_turn", "max_tokens", "other"]
# A compat server that rejects one of these fields loses it for good (see `_post`).
_DROPPABLE = ("include", "store", "reasoning")
# What a rejection can quote for each field: its name, with a dotted or indexed part counting as
# the field (`reasoning.effort` is `reasoning`). The value Firstline sends in `include` names
# `include`, never `reasoning`, although it starts with "reasoning.".
_INCLUDE_VALUE = "reasoning.encrypted_content"
_QUOTE = r"""['"`]"""
_REST = r"""(?:[.\[][^'"`]*)?"""
_QUOTED_NAME = {
    "include": rf"(?:include{_REST}|{re.escape(_INCLUDE_VALUE)})",
    "store": rf"store{_REST}",
    "reasoning": rf"reasoning(?!\.encrypted_content{_QUOTE}){_REST}",
}
_NOT_KEPT = re.compile(r"persist|stored", re.I)  # the stateless-mode complaint, not a rejection
_PHRASE = (
    r"(?:unsupported|unknown|unrecognized|unexpected|extra)\s+(?:parameter|argument|field|name|key)"
)
_SUFFIX = r"(?:is\s+|are\s+)?(?:not\s+(?:supported|permitted|allowed)|unsupported)"
_log = logging.getLogger(__name__)


def _error_object(exc: openai.APIStatusError) -> dict[str, Any]:
    body: Any = exc.body
    if not isinstance(body, dict):
        return {}
    outer = cast("dict[str, Any]", body)
    inner: Any = outer.get("error", outer)
    return cast("dict[str, Any]", inner) if isinstance(inner, dict) else outer


def _error_message(exc: openai.APIStatusError) -> str:
    error = _error_object(exc)
    for key in ("message", "detail"):
        value = error.get(key)
        if isinstance(value, str) and value:
            return value
    if isinstance(exc.body, str) and exc.body:
        return exc.body
    return exc.message


def _rejected_field(exc: openai.APIStatusError, sent: Sequence[str]) -> str | None:
    """The droppable field this 400 rejects, or None.

    The structured `param` decides when the server gives one (a prefix match, so
    `reasoning.effort` is `reasoning`; `include`'s value `reasoning.encrypted_content` is
    `include`, in the param or the message). Otherwise the message must put a rejection phrase
    directly beside the quoted field ("Unsupported parameter: 'store'", "'store' is not
    supported"); a bare word or a field quoted elsewhere in the message never counts. A message
    about items not being persisted or stored (the stateless-mode complaint) is checked first and
    never drops anything. The text is only matched, never surfaced.
    """
    text = _error_message(exc)
    if _NOT_KEPT.search(text):
        return None
    param: Any = exc.param or _error_object(exc).get("param")
    if isinstance(param, str) and param:
        field = "include" if param == _INCLUDE_VALUE else re.split(r"[.\[]", param)[0]
        return field if field in _DROPPABLE and field in sent else None
    for field in _DROPPABLE:
        if field not in sent:
            continue
        token = rf"{_QUOTE}{_QUOTED_NAME[field]}{_QUOTE}"
        before = rf"\b{_PHRASE}s?\s*(?::\s*)?{token}"  # no two whitespace runs side by side
        after = rf"{token}\s+{_SUFFIX}\b"
        if re.search(before, text, re.I) or re.search(after, text, re.I):
            return field
    return None


_EFFORT: dict[ConverseEffort, str] = {
    "low": "low",
    "medium": "medium",
    "high": "high",
    "xhigh": "high",
    "max": "high",
}
_UNSUPPORTED = (
    "minLength",
    "maxLength",
    "minimum",
    "maximum",
    "exclusiveMinimum",
    "exclusiveMaximum",
    "multipleOf",
    "minItems",
    "maxItems",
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


@dataclass(frozen=True)
class _Replay:
    """A response's output items as JSON, sent back unchanged on the next request."""

    items_json: str


def _nullable(schema: dict[str, Any]) -> dict[str, Any]:
    variants: list[Any] = [schema.get("type"), *(schema.get("anyOf") or ())]
    for variant in variants:
        kind: Any = (
            cast("dict[str, Any]", variant).get("type") if isinstance(variant, dict) else variant
        )
        if kind == "null" or (isinstance(kind, list) and "null" in kind):
            return schema
    return {"anyOf": [schema, {"type": "null"}]}


def _prepare(node: Any) -> None:
    """Make optional properties nullable and drop keywords strict mode lacks, in place."""
    if not isinstance(node, dict):
        return
    schema: dict[str, Any] = node  # pyright: ignore[reportUnknownVariableType]
    hints = [f"{k}: {schema[k]}" for k in _UNSUPPORTED if k in schema]
    for key in (*_UNSUPPORTED, "default"):
        schema.pop(key, None)
    if hints:
        text = f"({', '.join(hints)})"
        schema["description"] = (
            f"{schema['description']} {text}" if schema.get("description") else text
        )
    props = schema.get("properties")
    if isinstance(props, dict):
        required = set(schema.get("required") or ())
        for name, sub in list(props.items()):  # pyright: ignore[reportUnknownVariableType, reportUnknownArgumentType]
            _prepare(sub)
            if name not in required and isinstance(sub, dict):
                props[name] = _nullable(sub)  # pyright: ignore[reportUnknownArgumentType]
    for key in ("$defs", "definitions"):
        defs = schema.get(key)
        if isinstance(defs, dict):
            for sub in defs.values():  # pyright: ignore[reportUnknownVariableType]
                _prepare(sub)
    for key in ("items", "additionalProperties"):
        _prepare(schema.get(key))
    for key in ("anyOf", "allOf", "oneOf"):
        subs = schema.get(key)
        if isinstance(subs, list):
            for sub in subs:  # pyright: ignore[reportUnknownVariableType]
                _prepare(sub)


def _strict_schema(spec: ToolSpec) -> dict[str, Any]:
    if spec.input_model is not None:
        schema: dict[str, Any] = spec.input_model.model_json_schema()
    else:
        schema = copy.deepcopy(dict(spec.input_schema or {}))
    _prepare(schema)
    return _ensure_strict_json_schema(schema, path=(), root=schema)


def _tool_param(spec: ToolSpec) -> dict[str, Any]:
    if spec.strict:
        parameters = _strict_schema(spec)
    elif spec.input_model is not None:
        parameters = spec.input_model.model_json_schema()
    else:
        parameters = dict(spec.input_schema or {})
    return {
        "type": "function",
        "name": spec.name,
        "description": spec.description,
        "parameters": parameters,
        "strict": spec.strict,
    }


def _assistant_items(turn: AssistantTurn) -> list[Any]:
    if isinstance(turn.state, _Replay):
        return json.loads(turn.state.items_json)
    if turn.state is not None:  # another adapter's state: never guessed at
        raise ValueError(FOREIGN_STATE)
    # A turn with no state: rebuild it from the neutral fields.
    items: list[Any] = [{"role": "assistant", "content": turn.text}] if turn.text else []
    for call in turn.tool_calls:
        args = dict(call.arguments) if call.arguments is not None else {}
        items.append(
            {
                "type": "function_call",
                "call_id": call.id,
                "name": call.name,
                "arguments": json.dumps(args),
            }
        )
    return items


def _results(turn: ToolResultsTurn) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = [
        {
            "type": "function_call_output",
            "call_id": r.call_id,
            "output": f"Error: {r.content}" if r.is_error else r.content,
        }
        for r in turn.results
    ]
    if turn.note:
        items.append({"role": "user", "content": turn.note})
    return items


def _input_items(turns: Sequence[Turn]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for turn in turns:
        if isinstance(turn, UserTurn):
            items.append({"role": "user", "content": turn.text})
        elif isinstance(turn, AssistantTurn):
            items.extend(_assistant_items(turn))
        else:
            items.extend(_results(turn))
    return items


def _tool_calls(output: Sequence[Any], cut: bool) -> tuple[ToolCall, ...]:
    calls: list[ToolCall] = []
    for i, item in enumerate(output):
        if item.type != "function_call":
            continue
        try:
            args: object = json.loads(item.arguments)
        except (ValueError, TypeError):  # TypeError: `"arguments": null`
            args = None
        if cut and i == len(output) - 1:
            calls.append(ToolCall(item.call_id, item.name, None, error=CUT_OFF))
        elif not isinstance(args, dict):
            calls.append(ToolCall(item.call_id, item.name, None, error=NOT_OBJECT))
        else:
            calls.append(ToolCall(item.call_id, item.name, dict(args)))  # pyright: ignore[reportUnknownArgumentType]
    return tuple(calls)


def _output_text(output: Sequence[Any]) -> str:
    return "".join(
        part.text
        for item in output
        if item.type == "message"
        for part in item.content
        if part.type == "output_text"
    )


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
        self._dropped: set[str] = set()

    def _post(self, kwargs: dict[str, Any], **options: Any) -> Any:
        """`responses.create`, minus the fields this compat server has rejected.

        With a `base_url`, a 400 that rejects `store`, `include` or `reasoning` drops that one field
        and retries; a field is dropped at most once, so the loop ends.
        """
        while True:
            sent = {k: v for k, v in kwargs.items() if k not in self._dropped}
            try:
                return self._client.responses.create(**sent, **options)  # pyright: ignore[reportUnknownVariableType]
            except openai.BadRequestError as exc:
                field = _rejected_field(exc, list(sent)) if self._compat else None
                if field is None:
                    raise
                self._dropped.add(field)
                if field == "store":
                    # One line per instance: the server keeps what it is sent from now on.
                    _log.warning("compatible server rejected `store`; sending without it")

    def _create(self, req: LLMRequest) -> Any:
        kwargs: dict[str, Any] = {
            "model": req.model,
            "instructions": req.system,
            "input": req.messages,
            "max_output_tokens": req.max_tokens,
            "store": False,
            "reasoning": {"effort": req.effort},
        }
        if req.output_schema is not None:
            kwargs["text"] = {
                "format": {
                    "type": "json_schema",
                    "name": req.output_schema.__name__,
                    "strict": True,
                    "schema": to_strict_json_schema(req.output_schema),
                }
            }
        return self._post(kwargs)

    def complete(self, req: LLMRequest) -> LLMResponse:
        try:
            response = self._create(req)
        except _RETRYABLE as exc:
            raise LLMRetryable(type(exc).__name__) from None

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

    def converse(self, req: ConverseRequest) -> ConverseResponse:
        kwargs: dict[str, Any] = {
            "model": req.model,
            "instructions": req.system,
            "input": _input_items(req.turns),
            "tools": [_tool_param(spec) for spec in req.tools],
            "max_output_tokens": req.max_tokens,
            "store": False,
            "include": [_INCLUDE_VALUE],
            "reasoning": {"effort": _EFFORT[req.effort]},
        }
        try:
            response = self._post(kwargs, timeout=req.timeout_s)
        except openai.APIConnectionError as exc:  # includes APITimeoutError
            raise connection_error(exc) from None
        except openai.APIStatusError as exc:
            mapped = status_error(exc, exc.status_code)
            if mapped is None:
                raise
            raise mapped from None

        raw = _usage(response.usage)
        usage = (ModelUsage(req.model, raw or Usage(input_tokens=0, output_tokens=0)),)
        if _refusal_text(response) is not None:
            raise LLMRefusal(
                REFUSED, usage=usage[0].usage if raw else None, model_usage=usage if raw else ()
            )

        output: list[Any] = list(response.output)
        details = getattr(response, "incomplete_details", None)
        cut = getattr(details, "reason", None) == "max_output_tokens"
        calls = _tool_calls(output, cut=cut)
        stop: _Stop
        if cut:
            stop = "max_tokens"
        elif calls:
            stop = "tool_use"
        elif response.status == "completed":
            stop = "end_turn"
        else:
            stop = "other"
        turn = AssistantTurn(
            text=_output_text(output),
            tool_calls=calls,
            # warnings=False: pydantic's serializer warning would quote the model's arguments.
            state=_Replay(json.dumps([i.to_dict(mode="json", warnings=False) for i in output])),
        )
        return ConverseResponse(turn=turn, usage=usage, stop=stop, usage_missing=raw is None)

    def model_available(self, model: str) -> bool | None:
        try:
            self._client.models.retrieve(model)
        except openai.NotFoundError:
            return None if self._compat else False
        except openai.APIStatusError as exc:
            if exc.status_code in _AUTH_FAILURES:  # unambiguous on any endpoint
                raise LLMRejected(exc.status_code) from None
            return None
        except openai.APIError:
            return None
        return True
