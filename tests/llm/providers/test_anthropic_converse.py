import json
import warnings
from typing import Any

import anthropic
import httpx
import pytest
import respx
from contract.provider_contract import Verdict, make_request
from contract.tool_provider_contract import (
    ANSWER,
    ECHO,
    LAST_TURN,
    MODEL,
    NUDGE,
    OPEN_MAP,
    PROMPT,
    SYSTEM,
    USAGE,
    SpyClient,
    ToolProviderContract,
    make_converse_request,
)

from firstline.llm.converse import (
    AssistantTurn,
    ModelUsage,
    ToolCall,
    ToolResult,
    ToolResultsTurn,
    UserTurn,
)
from firstline.llm.providers.anthropic import AnthropicProvider
from firstline.llm.types import LLMRefusal, LLMRejected, LLMRetryable, Usage

URL = "https://api.anthropic.com/v1/messages"
MODELS_URL = f"https://api.anthropic.com/v1/models/{MODEL}"
FALLBACK_BETA = "server-side-fallback-2026-07-01"
THINKING = {"type": "thinking", "thinking": "", "signature": "c2lnbmF0dXJlLXN5bnRoZXRpYw=="}
_STOPS = {"end_turn": "end_turn", "max_tokens": "max_tokens", "other": "pause_turn"}
_ERRORS = {
    400: "invalid_request_error",
    404: "not_found_error",
    429: "rate_limit_error",
    500: "api_error",
    529: "overloaded_error",
}


def _usage_json(usage: Usage) -> dict[str, int]:
    return {
        "input_tokens": usage.input_tokens,
        "output_tokens": usage.output_tokens,
        "cache_read_input_tokens": usage.cache_read_tokens,
        "cache_creation_input_tokens": usage.cache_write_tokens,
    }


def _message(
    content: list[dict[str, Any]], stop_reason: str, usage: Usage = USAGE, **extra: Any
) -> dict[str, Any]:
    return {
        "id": "msg_synthetic",
        "type": "message",
        "role": "assistant",
        "model": MODEL,
        "content": content,
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": _usage_json(usage),
        **extra,
    }


def _tool_use(call_id: str, name: str, args: dict[str, object]) -> dict[str, Any]:
    return {
        "type": "tool_use",
        "id": call_id,
        "name": name,
        "input": args,
        "caller": {"type": "direct"},
    }


class AnthropicConverseMock:
    def __init__(self, router: respx.MockRouter) -> None:
        self.router = router
        self.route = router.post(URL)
        self.model_route = router.get(MODELS_URL)
        self.spy = SpyClient(router)
        # Built like the production client: no SDK retries and a 120 s client default.
        self.client = anthropic.Anthropic(
            api_key="test-key", max_retries=0, timeout=120.0, http_client=self.spy.client
        )

    def serve(self, body: dict[str, Any], status: int = 200) -> None:
        self.route.mock(return_value=httpx.Response(status, json=body), side_effect=None)

    def respond_calls(
        self, calls: list[tuple[str, str, dict[str, object]]], usage: Usage = USAGE
    ) -> list[dict[str, Any]]:
        content = [
            dict(THINKING),
            {"type": "text", "text": "Checking.", "citations": None},
            *(_tool_use(i, n, a) for i, n, a in calls),
        ]
        self.serve(_message(content, "tool_use", usage))
        return content

    def respond_text(self, text: str, stop: str) -> None:
        self.serve(_message([dict(THINKING), {"type": "text", "text": text}], _STOPS[stop]))

    def respond_max_tokens_partial_call(self) -> None:
        content = [dict(THINKING), _tool_use("call-cut", "echo", {"text": "PARTIAL-he"})]
        self.serve(_message(content, "max_tokens"))

    def respond_status(self, code: int) -> None:
        error = {"type": _ERRORS[code], "message": "vendor detail jane.doe@acme.example"}
        self.serve({"type": "error", "error": error}, status=code)

    def respond_timeout(self) -> None:
        self.route.mock(side_effect=httpx.ReadTimeout("timed out"))

    def respond_unreachable(self, how: str = "refused") -> None:
        error = {"refused": httpx.ConnectError, "timeout": httpx.ConnectTimeout}[how]
        self.route.mock(side_effect=error("cannot connect"))

    def respond_refusal(self) -> None:
        body = _message([], "refusal", Usage(11, 7))
        body["stop_details"] = {"type": "refusal", "category": "cyber", "explanation": None}
        self.serve(body)

    def respond_model_status(self, code: int) -> None:
        kind = {401: "authentication_error", 403: "permission_error"}.get(code, "api_error")
        error = {"type": kind, "message": "vendor detail jane.doe@acme.example"}
        self.model_route.mock(
            return_value=httpx.Response(code, json={"type": "error", "error": error})
        )

    def respond_model(self, found: bool | None) -> None:
        if found is True:
            info = {
                "type": "model",
                "id": MODEL,
                "display_name": "Test Model",
                "created_at": "2026-01-01T00:00:00Z",
                "lifecycle": "active",
            }
            self.model_route.mock(return_value=httpx.Response(200, json=info))
        elif found is False:
            error = {"type": "error", "error": {"type": "not_found_error", "message": "no"}}
            self.model_route.mock(return_value=httpx.Response(404, json=error))
        else:
            error = {"type": "error", "error": {"type": "api_error", "message": "down"}}
            self.model_route.mock(return_value=httpx.Response(500, json=error))

    def bodies(self) -> list[dict[str, Any]]:
        return [json.loads(call.request.content) for call in self.route.calls]

    def last_timeout(self) -> float | None:
        return self.spy.timeouts[-1]

    def last_headers(self) -> httpx.Headers:
        return self.route.calls.last.request.headers


@pytest.fixture
def anthropic_mock():
    with respx.mock(assert_all_called=False) as router:
        yield AnthropicConverseMock(router)


@pytest.fixture
def provider(anthropic_mock: AnthropicConverseMock) -> AnthropicProvider:
    return AnthropicProvider(api_key="test-key", client=anthropic_mock.client)


class TestAnthropicConverse(ToolProviderContract):
    __test__ = True

    @pytest.fixture
    def mock(self, anthropic_mock: AnthropicConverseMock) -> AnthropicConverseMock:
        return anthropic_mock

    @pytest.fixture
    def provider(self, anthropic_mock: AnthropicConverseMock) -> AnthropicProvider:
        return AnthropicProvider(api_key="test-key", client=anthropic_mock.client)


def test_cache_control_and_effort_sent(
    anthropic_mock: AnthropicConverseMock, provider: AnthropicProvider
) -> None:
    anthropic_mock.respond_text("ok", "end_turn")
    provider.converse(make_converse_request(tools=(ECHO, OPEN_MAP), max_tokens=2000))
    body = anthropic_mock.bodies()[0]
    assert body["cache_control"] == {"type": "ephemeral"}
    assert body["output_config"] == {"effort": "medium"}
    assert (body["model"], body["max_tokens"], body["system"]) == (MODEL, 2000, SYSTEM)
    assert body["messages"] == [{"role": "user", "content": PROMPT}]
    assert "tool_choice" not in body and "thinking" not in body
    echo, open_map = body["tools"]
    assert echo == {
        "name": "echo",
        "description": ECHO.description,
        "input_schema": anthropic.transform_schema(dict(ECHO.input_schema or {})),
        "strict": True,
    }
    assert open_map == {
        "name": "open_map",
        "description": OPEN_MAP.description,
        "input_schema": dict(OPEN_MAP.input_schema or {}),
    }


def test_answer_model_sent_through_transform_schema(
    anthropic_mock: AnthropicConverseMock, provider: AnthropicProvider
) -> None:
    anthropic_mock.respond_text("ok", "end_turn")
    provider.converse(make_converse_request(tools=(ANSWER,)))
    [tool] = anthropic_mock.bodies()[0]["tools"]
    assert ANSWER.input_model is not None
    assert tool["strict"] is True
    assert tool["input_schema"] == anthropic.transform_schema(ANSWER.input_model)
    assert "maxLength: 300" in json.dumps(tool["input_schema"])  # kept as a hint, not a keyword


@pytest.mark.parametrize("effort", ["low", "medium", "high", "xhigh", "max"])
def test_xhigh_and_max_pass_through(
    anthropic_mock: AnthropicConverseMock, provider: AnthropicProvider, effort: Any
) -> None:
    anthropic_mock.respond_text("ok", "end_turn")
    provider.converse(make_converse_request(effort=effort))
    assert anthropic_mock.bodies()[0]["output_config"] == {"effort": effort}


def test_fallbacks_beta_sent_as_complete(
    anthropic_mock: AnthropicConverseMock, provider: AnthropicProvider
) -> None:
    anthropic_mock.serve(
        _message(
            [{"type": "text", "text": Verdict(label="x", confidence=1).model_dump_json()}],
            "end_turn",
        )
    )
    provider.complete(make_request())
    complete_headers = anthropic_mock.last_headers()
    anthropic_mock.respond_text("ok", "end_turn")
    provider.converse(make_converse_request())
    complete_body, converse_body = anthropic_mock.bodies()
    assert converse_body["fallbacks"] == complete_body["fallbacks"] == "default"
    assert FALLBACK_BETA in anthropic_mock.last_headers()["anthropic-beta"]
    assert complete_headers["anthropic-beta"] == anthropic_mock.last_headers()["anthropic-beta"]


def test_complete_unchanged(
    anthropic_mock: AnthropicConverseMock, provider: AnthropicProvider
) -> None:
    anthropic_mock.serve(
        _message(
            [{"type": "text", "text": Verdict(label="x", confidence=1).model_dump_json()}],
            "end_turn",
        )
    )
    resp = provider.complete(make_request("high"))
    assert resp.parsed == Verdict(label="x", confidence=1)
    [body] = anthropic_mock.bodies()
    assert set(body) == {
        "max_tokens",
        "messages",
        "model",
        "fallbacks",
        "output_config",
        "system",
    }
    assert body["output_config"]["effort"] == "high"
    assert anthropic_mock.last_timeout() == 120.0  # the client default, not a per-call override


def test_results_go_in_one_user_message_with_note_last(
    anthropic_mock: AnthropicConverseMock, provider: AnthropicProvider
) -> None:
    raw = anthropic_mock.respond_calls(
        [("c1", "echo", {"text": "a"}), ("c2", "echo", {"text": "b"})]
    )
    first = provider.converse(make_converse_request())
    results = ToolResultsTurn(
        (ToolResult("c1", "echo", "one"), ToolResult("c2", "echo", "two", is_error=True)),
        note=LAST_TURN,
    )
    anthropic_mock.respond_text("done", "end_turn")
    provider.converse(make_converse_request(turns=(UserTurn(PROMPT), first.turn, results)))
    assert anthropic_mock.bodies()[1]["messages"] == [
        {"role": "user", "content": PROMPT},
        {"role": "assistant", "content": raw},
        {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "c1", "content": "one", "is_error": False},
                {"type": "tool_result", "tool_use_id": "c2", "content": "two", "is_error": True},
                {"type": "text", "text": LAST_TURN},
            ],
        },
    ]


def test_nudge_shape(anthropic_mock: AnthropicConverseMock, provider: AnthropicProvider) -> None:
    anthropic_mock.respond_text("Still looking.", "end_turn")
    first = provider.converse(make_converse_request())
    anthropic_mock.respond_text("done", "end_turn")
    provider.converse(make_converse_request(turns=(UserTurn(PROMPT), first.turn, UserTurn(NUDGE))))
    messages = anthropic_mock.bodies()[1]["messages"]
    assert [m["role"] for m in messages] == ["user", "assistant", "user"]
    assert messages[2] == {"role": "user", "content": NUDGE}


def test_thinking_redacted_and_fallback_blocks_replayed_verbatim(
    anthropic_mock: AnthropicConverseMock, provider: AnthropicProvider
) -> None:
    content: list[dict[str, Any]] = [
        {
            "type": "fallback",
            "from": {"model": MODEL},
            "to": {"model": "claude-opus-4-8"},
            "trigger": {"type": "refusal", "category": "cyber"},
        },
        dict(THINKING),
        {"type": "redacted_thinking", "data": "ZW5jcnlwdGVkLXN5bnRoZXRpYw=="},
        {"type": "text", "text": "Reading.", "citations": None},
        _tool_use("c1", "echo", {"text": "a"}),
    ]
    anthropic_mock.serve(_message(content, "tool_use"))
    first = provider.converse(make_converse_request())
    assert [c.id for c in first.turn.tool_calls] == ["c1"]
    anthropic_mock.respond_text("done", "end_turn")
    results = ToolResultsTurn((ToolResult("c1", "echo", "a"),))
    provider.converse(make_converse_request(turns=(UserTurn(PROMPT), first.turn, results)))
    assert anthropic_mock.bodies()[1]["messages"][1] == {"role": "assistant", "content": content}


def test_turn_text_joins_text_blocks(
    anthropic_mock: AnthropicConverseMock, provider: AnthropicProvider
) -> None:
    content = [
        {"type": "text", "text": "Part one. "},
        dict(THINKING),
        {"type": "text", "text": "Two."},
    ]
    anthropic_mock.serve(_message(content, "end_turn"))
    assert provider.converse(make_converse_request()).turn.text == "Part one. Two."


def test_empty_assistant_content_is_not_sent(
    anthropic_mock: AnthropicConverseMock, provider: AnthropicProvider
) -> None:
    anthropic_mock.serve(_message([], "end_turn"))
    first = provider.converse(make_converse_request())
    anthropic_mock.respond_text("done", "end_turn")
    provider.converse(make_converse_request(turns=(UserTurn(PROMPT), first.turn, UserTurn(NUDGE))))
    # The API rejects an empty assistant message; two user messages in a row are one turn.
    assert anthropic_mock.bodies()[1]["messages"] == [
        {"role": "user", "content": PROMPT},
        {"role": "user", "content": NUDGE},
    ]


def test_stateless_assistant_turn_rebuilt_from_neutral_fields(
    anthropic_mock: AnthropicConverseMock, provider: AnthropicProvider
) -> None:
    turn = AssistantTurn(
        "Calling.",
        (ToolCall("c1", "echo", {"text": "a"}), ToolCall("c2", "echo", None, error="cut")),
    )
    anthropic_mock.respond_text("done", "end_turn")
    results = ToolResultsTurn((ToolResult("c1", "echo", "a"), ToolResult("c2", "echo", "x", True)))
    provider.converse(make_converse_request(turns=(UserTurn(PROMPT), turn, results)))
    assert anthropic_mock.bodies()[0]["messages"][1] == {
        "role": "assistant",
        "content": [
            {"type": "text", "text": "Calling."},
            {"type": "tool_use", "id": "c1", "name": "echo", "input": {"text": "a"}},
            {"type": "tool_use", "id": "c2", "name": "echo", "input": {}},
        ],
    }


@pytest.mark.parametrize(
    ("stop_reason", "stop"),
    [
        ("tool_use", "tool_use"),
        ("end_turn", "end_turn"),
        ("max_tokens", "max_tokens"),
        ("model_context_window_exceeded", "max_tokens"),
        ("stop_sequence", "other"),
        ("pause_turn", "other"),
        ("compaction", "other"),
        ("something_new", "other"),
    ],
)
def test_every_stop_reason_mapped(
    anthropic_mock: AnthropicConverseMock, provider: AnthropicProvider, stop_reason: str, stop: str
) -> None:
    anthropic_mock.serve(_message([{"type": "text", "text": "x"}], stop_reason))
    assert provider.converse(make_converse_request()).stop == stop


@pytest.mark.parametrize("stop_reason", ["max_tokens", "model_context_window_exceeded"])
def test_only_the_last_block_counts_as_cut(
    anthropic_mock: AnthropicConverseMock, provider: AnthropicProvider, stop_reason: str
) -> None:
    content = [
        _tool_use("c1", "echo", {"text": "whole"}),
        _tool_use("c2", "echo", {"text": "PARTIAL-he"}),
    ]
    anthropic_mock.serve(_message(content, stop_reason))
    whole, cut = provider.converse(make_converse_request()).turn.tool_calls
    assert (whole.arguments, whole.error) == ({"text": "whole"}, None)
    assert (cut.id, cut.name, cut.arguments) == ("c2", "echo", None)
    assert cut.error and "PARTIAL" not in cut.error


def test_complete_call_before_text_cut_at_max_tokens_is_kept(
    anthropic_mock: AnthropicConverseMock, provider: AnthropicProvider
) -> None:
    content = [_tool_use("c1", "echo", {"text": "whole"}), {"type": "text", "text": "And then"}]
    anthropic_mock.serve(_message(content, "max_tokens"))
    [call] = provider.converse(make_converse_request()).turn.tool_calls
    assert (call.arguments, call.error) == ({"text": "whole"}, None)


def _iteration(
    kind: str, model: str | None, inp: int, out: int, read: int = 0, write: int = 0
) -> dict[str, Any]:
    """One `usage.iterations` entry (`model` left out when None)."""
    entry: dict[str, Any] = {
        "type": kind,
        "input_tokens": inp,
        "output_tokens": out,
        "cache_read_input_tokens": read,
        "cache_creation_input_tokens": write,
    }
    return entry if model is None else {**entry, "model": model}


def test_usage_reported_per_model_when_fallback_ran(
    anthropic_mock: AnthropicConverseMock, provider: AnthropicProvider
) -> None:
    body = _message([{"type": "text", "text": "ok"}], "end_turn", Usage(30, 9, 4, 2))
    body["model"] = "claude-opus-4-8"
    body["usage"]["iterations"] = [
        _iteration("message", None, 20, 5, 1, 0),
        _iteration("message", MODEL, 1, 1, 0, 0),
        _iteration("fallback_message", "claude-opus-4-8", 30, 9, 4, 2),
    ]
    anthropic_mock.serve(body)
    resp = provider.converse(make_converse_request())
    assert resp.usage == (
        ModelUsage(MODEL, Usage(21, 6, 1, 0)),
        ModelUsage("claude-opus-4-8", Usage(30, 9, 4, 2)),
    )


def test_primary_iterations_are_under_the_requested_model_despite_a_snapshot_id(
    anthropic_mock: AnthropicConverseMock, provider: AnthropicProvider
) -> None:
    body = _message([{"type": "text", "text": "ok"}], "end_turn", Usage(30, 9))
    body["usage"]["iterations"] = [
        _iteration("message", f"{MODEL}-20260101", 20, 5),
        _iteration("fallback_message", "claude-opus-4-8", 30, 9),
    ]
    anthropic_mock.serve(body)
    resp = provider.converse(make_converse_request())
    assert [u.model for u in resp.usage] == [MODEL, "claude-opus-4-8"]


def test_usage_when_only_the_fallback_ran(
    anthropic_mock: AnthropicConverseMock, provider: AnthropicProvider
) -> None:
    """Sticky routing: the fallback served the whole call, so its model carries all the usage."""
    body = _message([{"type": "text", "text": "ok"}], "end_turn", Usage(30, 9, 4, 2))
    body["usage"]["iterations"] = [_iteration("fallback_message", "claude-opus-4-8", 30, 9, 4, 2)]
    anthropic_mock.serve(body)
    resp = provider.converse(make_converse_request())
    assert resp.usage == (ModelUsage("claude-opus-4-8", Usage(30, 9, 4, 2)),)


def test_fallback_without_a_model_is_the_requested_model(
    anthropic_mock: AnthropicConverseMock, provider: AnthropicProvider
) -> None:
    body = _message([{"type": "text", "text": "ok"}], "end_turn", Usage(30, 9))
    body["usage"]["iterations"] = [
        _iteration("message", None, 20, 5),
        _iteration("fallback_message", None, 30, 9),
    ]
    anthropic_mock.serve(body)
    resp = provider.converse(make_converse_request())
    assert resp.usage == (ModelUsage(MODEL, Usage(50, 14)),)


def test_usage_without_fallback_is_top_level_under_requested_model(
    anthropic_mock: AnthropicConverseMock, provider: AnthropicProvider
) -> None:
    body = _message([{"type": "text", "text": "ok"}], "end_turn", Usage(100, 20, 5, 3))
    body["model"] = "claude-opus-5-5"
    body["usage"]["iterations"] = [
        {
            "type": "message",
            "input_tokens": 100,
            "output_tokens": 20,
            "cache_read_input_tokens": 5,
            "cache_creation_input_tokens": 3,
        }
    ]
    anthropic_mock.serve(body)
    resp = provider.converse(make_converse_request())
    # The served snapshot id differs from the request's: pricing keys on the requested model.
    assert resp.usage == (ModelUsage(MODEL, Usage(100, 20, 5, 3)),)


def test_refusal_after_fallback_keeps_usage_per_model(
    anthropic_mock: AnthropicConverseMock, provider: AnthropicProvider
) -> None:
    body = _message([], "refusal", Usage(30, 9))
    body["stop_details"] = {"type": "refusal", "category": "cyber", "explanation": None}
    body["usage"]["iterations"] = [
        _iteration("message", None, 20, 5),
        _iteration("fallback_message", "claude-opus-4-8", 30, 9),
    ]
    anthropic_mock.serve(body)
    with pytest.raises(LLMRefusal, match="cyber") as info:
        provider.converse(make_converse_request())
    assert info.value.model_usage == (
        ModelUsage(MODEL, Usage(20, 5)),
        ModelUsage("claude-opus-4-8", Usage(30, 9)),
    )
    assert info.value.usage == Usage(50, 14)  # the sum, as before


@pytest.mark.parametrize("code", [400, 404, 429, 500, 529])
def test_errors_carry_no_vendor_text(
    anthropic_mock: AnthropicConverseMock, provider: AnthropicProvider, code: int
) -> None:
    anthropic_mock.respond_status(code)
    with pytest.raises((LLMRetryable, LLMRejected)) as info:
        provider.converse(make_converse_request())
    assert "acme.example" not in str(info.value) and "vendor" not in str(info.value)
    assert info.value.__cause__ is None and info.value.__suppress_context__


def test_overloaded_is_retryable_unbilled(
    anthropic_mock: AnthropicConverseMock, provider: AnthropicProvider
) -> None:
    anthropic_mock.respond_status(529)
    with pytest.raises(LLMRetryable) as info:
        provider.converse(make_converse_request())
    assert info.value.maybe_billed is False


@pytest.mark.parametrize("error", [httpx.ReadError, httpx.RemoteProtocolError, httpx.WriteError])
def test_connection_dropped_after_connecting_is_maybe_billed(
    anthropic_mock: AnthropicConverseMock, provider: AnthropicProvider, error: type[Exception]
) -> None:
    anthropic_mock.route.mock(side_effect=error("connection reset"))
    with pytest.raises(LLMRetryable) as info:
        provider.converse(make_converse_request())
    assert info.value.maybe_billed is True
    assert info.value.__cause__ is None and info.value.__suppress_context__


@pytest.mark.parametrize("how", ["refused", "timeout"])
def test_unreachable_host_is_not_billed_and_names_no_vendor_text(
    anthropic_mock: AnthropicConverseMock, provider: AnthropicProvider, how: str
) -> None:
    anthropic_mock.respond_unreachable(how)
    with pytest.raises(LLMRetryable) as info:
        provider.converse(make_converse_request())
    assert info.value.maybe_billed is False
    assert str(info.value) in ("APIConnectionError", "APITimeoutError")
    assert info.value.__cause__ is None and info.value.__suppress_context__


def test_model_available_connection_error_is_unknown(
    anthropic_mock: AnthropicConverseMock, provider: AnthropicProvider
) -> None:
    anthropic_mock.model_route.mock(side_effect=httpx.ConnectError("down"))
    assert provider.model_available(MODEL) is None


def test_ids_from_the_response_are_kept(
    anthropic_mock: AnthropicConverseMock, provider: AnthropicProvider
) -> None:
    anthropic_mock.respond_calls(
        [("toolu_01", "echo", {"text": "a"}), ("toolu_01", "echo", {"text": "b"})]
    )
    calls = provider.converse(make_converse_request()).turn.tool_calls
    assert [(c.id, dict(c.arguments or {})) for c in calls] == [
        ("toolu_01", {"text": "a"}),
        ("toolu_01", {"text": "b"}),
    ]


def test_arguments_that_are_not_an_object_are_an_error(
    anthropic_mock: AnthropicConverseMock, provider: AnthropicProvider
) -> None:
    content = [{"type": "tool_use", "id": "c1", "name": "echo", "input": "PARTIAL-text"}]
    anthropic_mock.serve(_message(content, "tool_use"))
    with warnings.catch_warnings():
        warnings.simplefilter("error")  # a serializer warning would quote the arguments
        [call] = provider.converse(make_converse_request()).turn.tool_calls
    assert (call.id, call.name, call.arguments) == ("c1", "echo", None)
    assert call.error and "PARTIAL" not in call.error
