"""Contract every ToolProvider (`converse` and `model_available`) must satisfy.

Subclass `ToolProviderContract`, set `__test__ = True`, and provide two fixtures: `provider`
(the ToolProvider under test) and `mock`. Every response the mock serves reports the model
`MODEL`. The mock exposes:

- `respond_calls(calls, usage=USAGE)`: one turn that calls tools, given as
  `(call_id, tool_name, arguments)` tuples, in that order. `usage` is a neutral `Usage`; the mock
  writes it in the vendor's fields so that the adapter maps it back unchanged. It returns the
  raw items the vendor needs back verbatim on the next request (Claude's content blocks,
  OpenAI's output items, Gemini's parts), including the vendor's opaque reasoning state (a
  thinking block, a reasoning item, a thought signature).
- `respond_text(text, stop)`: one turn of plain text. `stop` is the neutral label the turn
  should map to ("end_turn", "max_tokens" or "other"); the mock picks a vendor stop reason
  with that meaning.
- `respond_max_tokens_partial_call()`: a turn cut off at the output limit inside one `echo`
  call.
- `respond_status(code)`: the vendor's error response with that HTTP status.
- `respond_timeout()`: the transport times out after connecting (a read timeout): the request
  may have reached the vendor.
- `respond_unreachable(how="refused")`: the client cannot connect, because the connection is
  refused (`how="refused"`) or the connect times out (`how="timeout"`): the request never left.
- `respond_refusal()`: a refusal that reports usage.
- `respond_model(found)`: the model lookup finds `MODEL` (True), answers 404 (False), or fails
  some other way (None).
- `respond_model_status(code)`: the model lookup answers the vendor's error response with that
  HTTP status, its message holding vendor text.
- `bodies()`: the JSON bodies of the model requests sent, in order.
- `last_timeout()`: the per-request timeout, in seconds, that the adapter gave the SDK client
  for the last request, read through a spy on the client. `SpyClient` below is such a spy for
  SDKs built on `httpx2`.

An error result must be marked in the vendor's own way: `is_error: true`, an `error` key, or
output that starts with "Error: ".
"""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from typing import Any

import httpx2
import pytest
import respx
from pydantic import BaseModel, ConfigDict, Field

from contract.httpx2_bridge import forward
from firstline.llm.converse import (
    AssistantTurn,
    ConverseEffort,
    ConverseRequest,
    ModelUsage,
    ToolProvider,
    ToolResult,
    ToolResultsTurn,
    ToolSpec,
    Turn,
    UserTurn,
)
from firstline.llm.types import LLMRefusal, LLMRejected, LLMRetryable, Usage

MODEL = "test-model"
SYSTEM = "You investigate support tickets for acme.example. Use the tools you are given."
PROMPT = "Call echo once with text ok."
NUDGE = "Call StructuredOutput with your answer now."
LAST_TURN = "This is your last turn: call StructuredOutput with your answer now."
USAGE = Usage(input_tokens=11, output_tokens=7, cache_read_tokens=3)

ECHO = ToolSpec(
    "echo",
    "Return the given text unchanged.",
    input_schema={
        "type": "object",
        "properties": {"text": {"type": "string", "description": "The text to return."}},
        "required": ["text"],
        "additionalProperties": False,
    },
)

OPEN_MAP = ToolSpec(
    "open_map",
    "Look up a named query with free-form string arguments.",
    input_schema={
        "type": "object",
        "properties": {
            "query": {"type": "string"},
            "args": {"type": "object", "additionalProperties": {"type": "string"}},
        },
        "required": ["query", "args"],
        "additionalProperties": False,
    },
    strict=False,
)


class Cited(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ref: str
    detail: str = Field(max_length=300)


class Answer(BaseModel):
    """An answer model shaped like the real ones: nested, optional and bounded fields."""

    model_config = ConfigDict(extra="forbid")

    summary: str = Field(min_length=1)
    confidence: float = Field(ge=0, le=1)
    evidence: list[Cited] = Field(min_length=1, max_length=8)
    area: str | None = None


ANSWER = ToolSpec("StructuredOutput", "Call this once with your final answer.", input_model=Answer)


def make_converse_request(
    turns: tuple[Turn, ...] = (UserTurn(PROMPT),),
    tools: tuple[ToolSpec, ...] = (ECHO,),
    *,
    effort: ConverseEffort = "medium",
    timeout_s: float = 600.0,
    max_tokens: int = 1024,
) -> ConverseRequest:
    return ConverseRequest(
        model=MODEL,
        system=SYSTEM,
        turns=turns,
        tools=tools,
        max_tokens=max_tokens,
        effort=effort,
        timeout_s=timeout_s,
        prompt_tag="investigate@1",
        case_key="ACME-1",
    )


class SpyClient:
    """An `httpx2` client bridged to a respx router (`httpx2_bridge.forward`) that also records
    the read timeout the SDK set on each request."""

    def __init__(self, router: respx.MockRouter) -> None:
        self._router = router
        self.timeouts: list[float | None] = []
        self.client = httpx2.Client(transport=httpx2.MockTransport(self._handle))

    def _handle(self, request: httpx2.Request) -> httpx2.Response:
        timeout: dict[str, float | None] = request.extensions.get("timeout") or {}
        self.timeouts.append(timeout.get("read"))
        return forward(self._router, request)


def _dicts(node: object) -> Iterator[dict[str, Any]]:
    if isinstance(node, dict):
        yield node  # type: ignore[misc]
        for value in node.values():  # type: ignore[union-attr]
            yield from _dicts(value)
    elif isinstance(node, list):
        for value in node:  # type: ignore[union-attr]
            yield from _dicts(value)


def _lists(node: object) -> Iterator[list[Any]]:
    if isinstance(node, list):
        yield node  # type: ignore[misc]
    if isinstance(node, dict):
        children: Any = node.values()  # type: ignore[union-attr]
    elif isinstance(node, list):
        children = node
    else:
        return
    for value in children:
        yield from _lists(value)


def _strings(node: object) -> Iterator[str]:
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for value in node.values():  # type: ignore[union-attr]
            yield from _strings(value)
    elif isinstance(node, list):
        for value in node:  # type: ignore[union-attr]
            yield from _strings(value)


def tool_entry(body: Mapping[str, Any], name: str) -> dict[str, Any]:
    """The tool definition sent for `name`: the first object naming it that carries a schema."""
    for d in _dicts(body):
        if d.get("name") == name and any(isinstance(v, dict) for v in d.values()):
            return d
    raise AssertionError(f"no tool definition named {name!r} in the request")


def contains_run(body: Mapping[str, Any], items: list[Any]) -> bool:
    """True when `items` appear, unchanged and in order, as a contiguous run of some list."""
    n = len(items)
    return any(
        candidate[i : i + n] == items
        for candidate in _lists(body)
        for i in range(len(candidate) - n + 1)
    )


def result_entry(body: Mapping[str, Any], call_id: str, content: str) -> dict[str, Any]:
    """The smallest object that carries both a result's call id and its content."""
    found = [
        d
        for d in _dicts(body)
        if call_id in set(_strings(d)) and any(content in s for s in _strings(d))
    ]
    assert found, f"no result entry pairs {call_id!r} with its content"
    return min(found, key=lambda d: len(json.dumps(d)))


def marks_error(entry: Mapping[str, Any]) -> bool:
    return any(
        d.get("is_error") is True or "error" in d or "isError" in d for d in _dicts(entry)
    ) or any(s.startswith("Error: ") for s in _strings(entry))


def _forced_choice(body: Mapping[str, Any]) -> list[str]:
    problems: list[str] = []
    for d in _dicts(body):
        for key in ("tool_choice", "toolChoice"):
            if key in d and d[key] not in (None, "auto", {"type": "auto"}):
                problems.append(f"{key}={d[key]!r}")
        for key in ("functionCallingConfig", "function_calling_config"):
            config = d.get(key)
            if isinstance(config, dict) and str(config.get("mode", "")).upper() == "ANY":  # type: ignore[union-attr]
                problems.append(f"{key}.mode=ANY")
        if d.get("disable_parallel_tool_use") is True:
            problems.append("disable_parallel_tool_use")
        if d.get("parallel_tool_calls") is False:
            problems.append("parallel_tool_calls=false")
    return problems


def _keys(node: object) -> set[str]:
    return {k for d in _dicts(node) for k in d}


class ToolProviderContract:
    __test__ = False

    @pytest.fixture
    def provider(self) -> ToolProvider:
        raise NotImplementedError("subclasses must provide a `provider` fixture")

    @pytest.fixture
    def mock(self) -> Any:
        raise NotImplementedError("subclasses must provide a `mock` fixture")

    def test_tools_sent_strict_except_non_strict(self, provider: ToolProvider, mock: Any) -> None:
        mock.respond_text("ok", "end_turn")
        provider.converse(make_converse_request(tools=(ECHO, OPEN_MAP)))
        body = mock.bodies()[0]
        echo, open_map = tool_entry(body, "echo"), tool_entry(body, "open_map")
        # A vendor with a strict flag marks the strict tool, and never the non-strict one.
        assert echo.get("strict", True) is True
        assert open_map.get("strict", False) is False
        if echo.get("strict") is True:
            closed = [d for d in _dicts(echo) if d.get("type") == "object"]
            assert closed and all(d.get("additionalProperties") is False for d in closed)
        # The non-strict tool keeps its open map of string values.
        assert any(d.get("additionalProperties") == {"type": "string"} for d in _dicts(open_map))

    def test_tool_choice_never_forced(self, provider: ToolProvider, mock: Any) -> None:
        mock.respond_text("ok", "end_turn")
        provider.converse(make_converse_request(tools=(ECHO, OPEN_MAP, ANSWER)))
        assert _forced_choice(mock.bodies()[0]) == []

    def test_parallel_calls_parsed_in_order(self, provider: ToolProvider, mock: Any) -> None:
        calls: list[tuple[str, str, dict[str, object]]] = [
            ("call-a", "echo", {"text": "first"}),
            ("call-b", "open_map", {"query": "errors", "args": {"service": "billing"}}),
            ("call-c", "echo", {"text": "third"}),
        ]
        mock.respond_calls(calls)
        resp = provider.converse(make_converse_request(tools=(ECHO, OPEN_MAP)))
        got = [(c.id, c.name, dict(c.arguments or {}), c.error) for c in resp.turn.tool_calls]
        assert got == [(i, n, a, None) for i, n, a in calls]
        assert resp.stop == "tool_use"

    def test_results_paired_in_order_with_note(self, provider: ToolProvider, mock: Any) -> None:
        mock.respond_calls([("call-a", "echo", {"text": "a"}), ("call-b", "echo", {"text": "b"})])
        first = provider.converse(make_converse_request())
        results = ToolResultsTurn(
            (
                ToolResult("call-a", "echo", "RESULT-ONE"),
                ToolResult("call-b", "echo", "RESULT-TWO failed", is_error=True),
            ),
            note=LAST_TURN,
        )
        mock.respond_text("done", "end_turn")
        provider.converse(make_converse_request(turns=(UserTurn(PROMPT), first.turn, results)))
        body = mock.bodies()[1]
        text = json.dumps(body)
        assert text.index("RESULT-ONE") < text.index("RESULT-TWO") < text.index(LAST_TURN)
        one = result_entry(body, "call-a", "RESULT-ONE")
        two = result_entry(body, "call-b", "RESULT-TWO")
        assert "RESULT-TWO" not in json.dumps(one) and "RESULT-ONE" not in json.dumps(two)
        assert not marks_error(one)
        assert marks_error(two)

    def test_user_turn_after_assistant_turn(self, provider: ToolProvider, mock: Any) -> None:
        mock.respond_text("Still looking.", "end_turn")
        first = provider.converse(make_converse_request())
        assert first.turn.tool_calls == ()
        mock.respond_text("done", "end_turn")
        provider.converse(
            make_converse_request(turns=(UserTurn(PROMPT), first.turn, UserTurn(NUDGE)))
        )
        text = json.dumps(mock.bodies()[1])
        assert text.index(PROMPT) < text.index("Still looking.") < text.index(NUDGE)
        assert text.count(NUDGE) == 1

    def test_timeout_applied_per_request(self, provider: ToolProvider, mock: Any) -> None:
        for timeout_s in (600.0, 45.0):
            mock.respond_text("ok", "end_turn")
            provider.converse(make_converse_request(timeout_s=timeout_s))
            assert mock.last_timeout() == timeout_s

    def test_assistant_state_replayed_verbatim(self, provider: ToolProvider, mock: Any) -> None:
        raw = mock.respond_calls([("call-a", "echo", {"text": "a"})])
        first = provider.converse(make_converse_request())
        results = ToolResultsTurn((ToolResult("call-a", "echo", "a"),))
        mock.respond_text("done", "end_turn")
        provider.converse(make_converse_request(turns=(UserTurn(PROMPT), first.turn, results)))
        assert raw and contains_run(mock.bodies()[1], raw)

    def test_another_adapters_state_is_refused(self, provider: ToolProvider, mock: Any) -> None:
        """Only the adapter that made a turn's state reads it: another's raises before any
        request is sent (a turn with no state is rebuilt, see each adapter's own test)."""
        mock.respond_text("done", "end_turn")
        turns = (
            UserTurn(PROMPT),
            AssistantTurn("Calling.", (), state=("fake", 0)),
            UserTurn(NUDGE),
        )
        with pytest.raises(ValueError, match="another provider's state"):
            provider.converse(make_converse_request(turns=turns))
        assert mock.bodies() == []

    @pytest.mark.parametrize("stop", ["end_turn", "max_tokens", "other"])
    def test_stop_mapping(self, provider: ToolProvider, mock: Any, stop: str) -> None:
        mock.respond_text("some text", stop)
        resp = provider.converse(make_converse_request())
        assert (resp.stop, resp.turn.text, resp.turn.tool_calls) == (stop, "some text", ())

    def test_partial_call_at_max_tokens_reported_as_error(
        self, provider: ToolProvider, mock: Any
    ) -> None:
        mock.respond_max_tokens_partial_call()
        resp = provider.converse(make_converse_request())
        assert resp.stop == "max_tokens"
        [call] = resp.turn.tool_calls
        assert call.name == "echo" and call.arguments is None
        assert call.error

    def test_answer_model_schema_strict(self, provider: ToolProvider, mock: Any) -> None:
        mock.respond_text("ok", "end_turn")
        provider.converse(make_converse_request(tools=(ECHO, ANSWER)))
        entry = tool_entry(mock.bodies()[0], "StructuredOutput")
        assert entry.get("strict", True) is True
        assert {"summary", "confidence", "evidence", "area"} <= _keys(entry)
        if entry.get("strict") is True:
            # Bounds strict mode does not support are not sent as schema keywords: every bound
            # of the answer model but `minItems` of 0 or 1, which Anthropic's strict mode keeps.
            bounds = {"minLength", "maxLength", "minimum", "maximum", "maxItems"}
            assert not bounds & _keys(entry), bounds & _keys(entry)
            assert all(d["minItems"] in (0, 1) for d in _dicts(entry) if "minItems" in d)
            closed = [d for d in _dicts(entry) if d.get("type") == "object"]
            assert len(closed) >= 2 and all(d.get("additionalProperties") is False for d in closed)

    def test_usage_per_model(self, provider: ToolProvider, mock: Any) -> None:
        mock.respond_calls([("call-a", "echo", {"text": "a"})], USAGE)
        resp = provider.converse(make_converse_request())
        assert resp.usage == (ModelUsage(MODEL, USAGE),)
        assert resp.usage_missing is False

    def test_model_available_outcomes(self, provider: ToolProvider, mock: Any) -> None:
        for found in (True, False, None):
            mock.respond_model(found)
            assert provider.model_available(MODEL) is found

    @pytest.mark.parametrize("status", [401, 403])
    def test_model_available_rejected_key(
        self, provider: ToolProvider, mock: Any, status: int
    ) -> None:
        """A key the provider rejects is an error, not "could not say": `LLMRejected` with the
        status, no vendor text, nothing chained."""
        mock.respond_model_status(status)
        with pytest.raises(LLMRejected) as rejected:
            provider.model_available(MODEL)
        assert rejected.value.status == status
        assert "acme.example" not in str(rejected.value)
        assert rejected.value.__cause__ is None and rejected.value.__suppress_context__

    @pytest.mark.parametrize("case", ["429", "500", "timeout", "400", "404", "refusal"])
    def test_error_mapping(self, provider: ToolProvider, mock: Any, case: str) -> None:
        if case == "timeout":
            mock.respond_timeout()
        elif case == "refusal":
            mock.respond_refusal()
        else:
            mock.respond_status(int(case))
        req = make_converse_request()
        if case in ("429", "500", "timeout"):
            with pytest.raises(LLMRetryable) as retryable:
                provider.converse(req)
            assert retryable.value.maybe_billed is (case == "timeout")
        elif case in ("400", "404"):
            with pytest.raises(LLMRejected) as rejected:
                provider.converse(req)
            assert rejected.value.status == int(case)
        else:
            with pytest.raises(LLMRefusal) as refusal:
                provider.converse(req)
            usage, per_model = refusal.value.usage, refusal.value.model_usage
            assert usage is not None and usage.output_tokens > 0
            # Usage per billed model, so the caller can price it; `usage` is their sum.
            assert per_model and MODEL in {m.model for m in per_model}
            assert sum(m.usage.output_tokens for m in per_model) == usage.output_tokens

    @pytest.mark.parametrize("how", ["refused", "timeout"])
    def test_unreachable_host_not_billed(self, provider: ToolProvider, mock: Any, how: str) -> None:
        mock.respond_unreachable(how)
        with pytest.raises(LLMRetryable) as retryable:
            provider.converse(make_converse_request())
        assert retryable.value.maybe_billed is False
