import json
import time
from typing import Any

import httpx
import httpx2
import openai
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
from pydantic import BaseModel, create_model

from firstline.llm.converse import (
    AssistantTurn,
    ToolCall,
    ToolResult,
    ToolResultsTurn,
    ToolSpec,
    UserTurn,
)
from firstline.llm.providers.openai import OpenAIProvider
from firstline.llm.types import LLMRejected, LLMRetryable, ModelUsage, Usage

URL = "https://api.openai.com/v1/responses"
MODELS_URL = f"https://api.openai.com/v1/models/{MODEL}"
INTERNAL_BASE = "http://llm.internal.example/v1"
INTERNAL_URL = f"{INTERNAL_BASE}/responses"
INTERNAL_MODELS_URL = f"{INTERNAL_BASE}/models/{MODEL}"
ENCRYPTED = "ZW5jcnlwdGVkLXN5bnRoZXRpYw=="


def _usage_json(usage: Usage) -> dict[str, Any]:
    return {
        "input_tokens": usage.input_tokens + usage.cache_read_tokens,
        "input_tokens_details": {"cached_tokens": usage.cache_read_tokens},
        "output_tokens": usage.output_tokens,
        "output_tokens_details": {"reasoning_tokens": 0},
        "total_tokens": usage.input_tokens + usage.cache_read_tokens + usage.output_tokens,
    }


def _response(
    output: list[dict[str, Any]],
    *,
    usage: Usage | None = USAGE,
    status: str = "completed",
    incomplete: str | None = None,
) -> dict[str, Any]:
    return {
        "id": "resp_synthetic",
        "object": "response",
        "created_at": 0,
        "model": MODEL,
        "status": status,
        "incomplete_details": {"reason": incomplete} if incomplete else None,
        "output": output,
        "usage": _usage_json(usage) if usage else None,
        "parallel_tool_calls": True,
        "tool_choice": "auto",
        "tools": [],
    }


def _reasoning() -> dict[str, Any]:
    return {
        "type": "reasoning",
        "id": "rs_synthetic",
        "summary": [],
        "encrypted_content": ENCRYPTED,
    }


def _message(text: str) -> dict[str, Any]:
    return {
        "type": "message",
        "id": "msg_synthetic",
        "role": "assistant",
        "status": "completed",
        "content": [{"type": "output_text", "text": text, "annotations": []}],
    }


def _function_call(call_id: str, name: str, arguments: str) -> dict[str, Any]:
    return {
        "type": "function_call",
        "id": f"fc_{call_id}",
        "call_id": call_id,
        "name": name,
        "arguments": arguments,
        "status": "completed",
    }


class OpenAIConverseMock:
    def __init__(self, router: respx.MockRouter, base: str = "") -> None:
        self.router = router
        self.route = router.post(INTERNAL_URL if base else URL)
        self.model_route = router.get(INTERNAL_MODELS_URL if base else MODELS_URL)
        self.spy = SpyClient(router)
        # Built like the production client: no SDK retries and a 120 s client default.
        self.client = openai.OpenAI(
            api_key="test-key",
            base_url=base or None,
            max_retries=0,
            timeout=120.0,
            http_client=self.spy.client,
        )

    def serve(self, body: dict[str, Any], status: int = 200) -> None:
        self.route.mock(return_value=httpx.Response(status, json=body), side_effect=None)

    def respond_calls(
        self, calls: list[tuple[str, str, dict[str, object]]], usage: Usage = USAGE
    ) -> list[dict[str, Any]]:
        output = [
            _reasoning(),
            _message("Checking."),
            *(_function_call(i, n, json.dumps(a)) for i, n, a in calls),
        ]
        self.serve(_response(output, usage=usage))
        return output

    def respond_text(self, text: str, stop: str) -> None:
        extra: dict[str, Any] = {
            "end_turn": {},
            "max_tokens": {"status": "incomplete", "incomplete": "max_output_tokens"},
            "other": {"status": "incomplete", "incomplete": "content_filter"},
        }[stop]
        self.serve(_response([_reasoning(), _message(text)], **extra))

    def respond_max_tokens_partial_call(self) -> None:
        output = [_reasoning(), _function_call("call-cut", "echo", '{"text": "PARTIAL-he')]
        self.serve(_response(output, status="incomplete", incomplete="max_output_tokens"))

    def respond_status(self, code: int) -> None:
        error = {"message": "vendor detail jane.doe@acme.example", "type": "x", "code": None}
        self.serve({"error": error}, status=code)

    def respond_timeout(self) -> None:
        self.route.mock(side_effect=httpx.ReadTimeout("timed out"))

    def respond_unreachable(self, how: str = "refused") -> None:
        error = {"refused": httpx.ConnectError, "timeout": httpx.ConnectTimeout}[how]
        self.route.mock(side_effect=error("cannot connect"))

    def respond_refusal(self) -> None:
        refusal = {"type": "refusal", "refusal": "I cannot help with that."}
        output = [{**_message(""), "content": [refusal]}]
        self.serve(_response(output, usage=Usage(11, 7)))

    def respond_model_status(self, code: int) -> None:
        error = {"message": "vendor detail jane.doe@acme.example", "type": "x", "code": None}
        self.model_route.mock(return_value=httpx.Response(code, json={"error": error}))

    def respond_model(self, found: bool | None) -> None:
        if found is True:
            info = {"id": MODEL, "object": "model", "created": 0, "owned_by": "acme"}
            self.model_route.mock(return_value=httpx.Response(200, json=info))
        elif found is False:
            error = {"error": {"message": "no", "type": "invalid_request_error", "code": None}}
            self.model_route.mock(return_value=httpx.Response(404, json=error))
        else:
            error = {"error": {"message": "down", "type": "server_error", "code": None}}
            self.model_route.mock(return_value=httpx.Response(500, json=error))

    def bodies(self) -> list[dict[str, Any]]:
        return [json.loads(call.request.content) for call in self.route.calls]

    def last_timeout(self) -> float | None:
        return self.spy.timeouts[-1]


@pytest.fixture
def openai_mock():
    with respx.mock(assert_all_called=False) as router:
        yield OpenAIConverseMock(router)


@pytest.fixture
def provider(openai_mock: OpenAIConverseMock) -> OpenAIProvider:
    return OpenAIProvider(api_key="test-key", client=openai_mock.client)


@pytest.fixture
def compat():
    """A provider built with a `base_url`, plus its mock."""
    with respx.mock(assert_all_called=False) as router:
        mock = OpenAIConverseMock(router, INTERNAL_BASE)
        yield OpenAIProvider(api_key="test-key", base_url=INTERNAL_BASE, client=mock.client), mock


class TestOpenAIConverse(ToolProviderContract):
    __test__ = True

    @pytest.fixture
    def mock(self, openai_mock: OpenAIConverseMock) -> OpenAIConverseMock:
        return openai_mock

    @pytest.fixture
    def provider(self, openai_mock: OpenAIConverseMock) -> OpenAIProvider:
        return OpenAIProvider(api_key="test-key", client=openai_mock.client)


def test_converse_sends_store_false_and_encrypted_reasoning_include(
    openai_mock: OpenAIConverseMock, provider: OpenAIProvider
) -> None:
    openai_mock.respond_text("ok", "end_turn")
    provider.converse(make_converse_request(tools=(ECHO, OPEN_MAP), max_tokens=2000))
    [body] = openai_mock.bodies()
    assert body["store"] is False
    assert body["include"] == ["reasoning.encrypted_content"]
    assert body["reasoning"] == {"effort": "medium"}
    assert (body["model"], body["max_output_tokens"], body["instructions"]) == (MODEL, 2000, SYSTEM)
    assert body["input"] == [{"role": "user", "content": PROMPT}]
    assert "tool_choice" not in body and "previous_response_id" not in body
    echo, open_map = body["tools"]
    assert echo["type"] == "function" and echo["strict"] is True
    assert echo["description"] == ECHO.description
    assert echo["parameters"] == {
        "type": "object",
        "properties": {"text": {"type": "string", "description": "The text to return."}},
        "required": ["text"],
        "additionalProperties": False,
    }
    assert open_map["strict"] is False
    assert open_map["parameters"] == dict(OPEN_MAP.input_schema or {})


def test_complete_sends_store_false(openai_mock: OpenAIConverseMock) -> None:
    openai_mock.serve(
        _response([_message(Verdict(label="x", confidence=1).model_dump_json())], usage=USAGE)
    )
    OpenAIProvider(api_key="test-key", client=openai_mock.client).complete(make_request())
    [body] = openai_mock.bodies()
    assert body["store"] is False
    assert "include" not in body


@pytest.mark.parametrize(
    ("effort", "sent"),
    [
        ("low", "low"),
        ("medium", "medium"),
        ("high", "high"),
        ("xhigh", "high"),
        ("max", "high"),
    ],
)
def test_effort_xhigh_and_max_map_to_high(
    openai_mock: OpenAIConverseMock, provider: OpenAIProvider, effort: Any, sent: str
) -> None:
    openai_mock.respond_text("ok", "end_turn")
    provider.converse(make_converse_request(effort=effort))
    assert openai_mock.bodies()[0]["reasoning"] == {"effort": sent}


def test_error_result_prefixed(openai_mock: OpenAIConverseMock, provider: OpenAIProvider) -> None:
    raw = openai_mock.respond_calls([("c1", "echo", {"text": "a"}), ("c2", "echo", {"text": "b"})])
    first = provider.converse(make_converse_request())
    results = ToolResultsTurn(
        (ToolResult("c1", "echo", "one"), ToolResult("c2", "echo", "two", is_error=True)),
        note=LAST_TURN,
    )
    openai_mock.respond_text("done", "end_turn")
    provider.converse(make_converse_request(turns=(UserTurn(PROMPT), first.turn, results)))
    assert openai_mock.bodies()[1]["input"] == [
        {"role": "user", "content": PROMPT},
        *raw,
        {"type": "function_call_output", "call_id": "c1", "output": "one"},
        {"type": "function_call_output", "call_id": "c2", "output": "Error: two"},
        {"role": "user", "content": LAST_TURN},
    ]


def test_nudge_shape(openai_mock: OpenAIConverseMock, provider: OpenAIProvider) -> None:
    openai_mock.respond_text("Still looking.", "end_turn")
    first = provider.converse(make_converse_request())
    openai_mock.respond_text("done", "end_turn")
    provider.converse(make_converse_request(turns=(UserTurn(PROMPT), first.turn, UserTurn(NUDGE))))
    items = openai_mock.bodies()[1]["input"]
    assert items[0] == {"role": "user", "content": PROMPT}
    assert items[-1] == {"role": "user", "content": NUDGE}
    assert items[-2]["type"] == "message" and items[-2]["role"] == "assistant"


def test_stateless_assistant_turn_rebuilt_from_neutral_fields(
    openai_mock: OpenAIConverseMock, provider: OpenAIProvider
) -> None:
    turn = AssistantTurn(
        "Calling.",
        (ToolCall("c1", "echo", {"text": "a"}), ToolCall("c2", "echo", None, error="cut")),
    )
    openai_mock.respond_text("done", "end_turn")
    results = ToolResultsTurn((ToolResult("c1", "echo", "a"), ToolResult("c2", "echo", "x", True)))
    provider.converse(make_converse_request(turns=(UserTurn(PROMPT), turn, results)))
    assert openai_mock.bodies()[0]["input"][1:4] == [
        {"role": "assistant", "content": "Calling."},
        {"type": "function_call", "call_id": "c1", "name": "echo", "arguments": '{"text": "a"}'},
        {"type": "function_call", "call_id": "c2", "name": "echo", "arguments": "{}"},
    ]


def test_turn_text_joins_message_parts_and_skips_reasoning(
    openai_mock: OpenAIConverseMock, provider: OpenAIProvider
) -> None:
    openai_mock.serve(_response([_reasoning(), _message("Part one. "), _message("Two.")]))
    resp = provider.converse(make_converse_request())
    assert resp.turn.text == "Part one. Two."
    assert resp.stop == "end_turn"


@pytest.mark.parametrize(
    "arguments", ["not json", '{"text": "cut', "[1, 2]", '"just a string"', "null"]
)
def test_unparsable_arguments_become_a_call_error(
    openai_mock: OpenAIConverseMock, provider: OpenAIProvider, arguments: str
) -> None:
    openai_mock.serve(_response([_function_call("c1", "echo", arguments)]))
    [call] = provider.converse(make_converse_request()).turn.tool_calls
    assert (call.id, call.name, call.arguments) == ("c1", "echo", None)
    assert call.error and "PARTIAL" not in call.error and arguments not in call.error


def test_null_arguments_become_a_call_error(
    openai_mock: OpenAIConverseMock, provider: OpenAIProvider
) -> None:
    """`"arguments": null` (not the string "null") never crashes the run."""
    item = {**_function_call("c1", "echo", "{}"), "arguments": None}
    openai_mock.serve(_response([item]))
    [call] = provider.converse(make_converse_request()).turn.tool_calls
    assert (call.id, call.name, call.arguments) == ("c1", "echo", None)
    assert call.error == "the call's arguments are not a JSON object"


def test_only_a_trailing_call_counts_as_cut(
    openai_mock: OpenAIConverseMock, provider: OpenAIProvider
) -> None:
    output = [
        _function_call("c1", "echo", '{"text": "a"}'),
        _function_call("c2", "echo", '{"text": "b"}'),
    ]
    openai_mock.serve(_response(output, status="incomplete", incomplete="max_output_tokens"))
    first, last = provider.converse(make_converse_request()).turn.tool_calls
    assert first.error is None and first.arguments == {"text": "a"}
    assert last.arguments is None and last.error


def test_calls_decide_tool_use_even_for_other_statuses(
    openai_mock: OpenAIConverseMock, provider: OpenAIProvider
) -> None:
    openai_mock.serve(_response([_function_call("c1", "echo", '{"text": "a"}')]))
    assert provider.converse(make_converse_request()).stop == "tool_use"
    openai_mock.serve(_response([], status="failed"))
    assert provider.converse(make_converse_request()).stop == "other"


def test_missing_usage_is_marked(openai_mock: OpenAIConverseMock, provider: OpenAIProvider) -> None:
    openai_mock.serve(_response([_message("x")], usage=None))
    resp = provider.converse(make_converse_request())
    assert resp.usage_missing is True


def test_usage_is_under_the_requested_model_not_the_snapshot_id(
    openai_mock: OpenAIConverseMock, provider: OpenAIProvider
) -> None:
    body = _response([_message("x")])
    body["model"] = f"{MODEL}-2025-08-07"
    openai_mock.serve(body)
    resp = provider.converse(make_converse_request())
    assert resp.usage == (ModelUsage(MODEL, USAGE),)


def test_errors_carry_only_the_type_name(
    openai_mock: OpenAIConverseMock, provider: OpenAIProvider
) -> None:
    for code in (400, 429, 500):
        openai_mock.respond_status(code)
        with pytest.raises((LLMRejected, LLMRetryable)) as info:
            provider.converse(make_converse_request())
        assert "jane.doe" not in str(info.value) and info.value.__cause__ is None
        assert info.value.__suppress_context__
    openai_mock.respond_timeout()
    with pytest.raises(LLMRetryable) as timed_out:
        provider.converse(make_converse_request())
    assert "timed out" not in str(timed_out.value) and timed_out.value.__cause__ is None


def _model(**fields: Any) -> type[BaseModel]:
    return create_model("Args", **fields)


def test_optional_arguments_required_and_nullable_in_strict_schema(
    openai_mock: OpenAIConverseMock, provider: OpenAIProvider
) -> None:
    schema = {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "A path."},
            "limit": {"type": "integer", "minimum": 1, "maximum": 500},
            "style": {"type": "string", "enum": ["a", "b"]},
            "already": {"anyOf": [{"type": "string"}, {"type": "null"}]},
            "nested": {
                "type": "object",
                "properties": {"a": {"type": "string"}, "b": {"type": "boolean"}},
                "required": ["a"],
                "additionalProperties": False,
            },
        },
        "required": ["path"],
        "additionalProperties": False,
    }
    tool = ToolSpec("find", "Find things.", input_schema=schema)
    openai_mock.respond_text("ok", "end_turn")
    provider.converse(make_converse_request(tools=(tool,)))
    [entry] = openai_mock.bodies()[0]["tools"]
    params = entry["parameters"]
    assert entry["strict"] is True
    assert params["required"] == ["path", "limit", "style", "already", "nested"]
    props = params["properties"]
    assert props["path"] == {"type": "string", "description": "A path."}
    assert props["limit"]["anyOf"][1] == {"type": "null"}
    assert props["style"]["anyOf"][1] == {"type": "null"}
    assert props["already"] == schema["properties"]["already"]
    nested = props["nested"]["anyOf"][0]
    assert nested["required"] == ["a", "b"]
    assert nested["properties"]["a"] == {"type": "string"}
    assert nested["properties"]["b"]["anyOf"][1] == {"type": "null"}
    assert nested["additionalProperties"] is False
    # Bounds strict mode does not support are dropped from the keywords and kept as a hint.
    assert '"minimum":' not in json.dumps(params) and '"maximum":' not in json.dumps(params)
    assert "maximum: 500" in json.dumps(params)
    # The caller's schema is not mutated.
    assert schema["required"] == ["path"] and "minimum" in schema["properties"]["limit"]  # type: ignore[index]


def test_answer_model_sent_strict_with_every_field_required(
    openai_mock: OpenAIConverseMock, provider: OpenAIProvider
) -> None:
    openai_mock.respond_text("ok", "end_turn")
    provider.converse(make_converse_request(tools=(ANSWER,)))
    [entry] = openai_mock.bodies()[0]["tools"]
    params = entry["parameters"]
    assert params["required"] == ["summary", "confidence", "evidence", "area"]
    assert "maxLength: 300" in json.dumps(params)


def test_non_strict_tool_schema_sent_untouched(
    openai_mock: OpenAIConverseMock, provider: OpenAIProvider
) -> None:
    openai_mock.respond_text("ok", "end_turn")
    provider.converse(make_converse_request(tools=(OPEN_MAP,)))
    [entry] = openai_mock.bodies()[0]["tools"]
    assert entry["strict"] is False
    assert entry["parameters"] == dict(OPEN_MAP.input_schema or {})


def test_complete_keeps_the_client_default_timeout(
    openai_mock: OpenAIConverseMock, provider: OpenAIProvider
) -> None:
    openai_mock.serve(_response([_message(Verdict(label="x", confidence=1).model_dump_json())]))
    provider.complete(make_request())
    assert openai_mock.last_timeout() == 120.0


# --- compatible servers (base_url) ---

_REJECT = {
    "store": "Unsupported parameter: 'store'.",
    "include": "Unknown parameter: 'include'.",
    "reasoning": "Unsupported parameter: 'reasoning'.",
}


def _reject(field: str) -> httpx.Response:
    return httpx.Response(400, json={"error": {"message": _REJECT[field], "type": "invalid"}})


def _ok(text: str = "ok") -> httpx.Response:
    return httpx.Response(200, json=_response([_message(text)]))


def test_compat_drops_each_rejected_field_once(
    compat: tuple[OpenAIProvider, OpenAIConverseMock],
) -> None:
    provider, mock = compat
    mock.route.mock(
        side_effect=[
            _reject("store"),
            _reject("include"),
            _reject("reasoning"),
            _ok(),
            _ok(),
        ]
    )
    provider.converse(make_converse_request())
    first, second, third, fourth = mock.bodies()
    assert {"store", "include", "reasoning"} <= set(first)
    assert "store" not in second and {"include", "reasoning"} <= set(second)
    assert not {"store", "include"} & set(third) and "reasoning" in third
    assert not {"store", "include", "reasoning"} & set(fourth)
    # Remembered per instance: the next call does not send any of them.
    provider.converse(make_converse_request())
    assert not {"store", "include", "reasoning"} & set(mock.bodies()[-1])
    assert len(mock.bodies()) == 5


def test_compat_field_not_dropped_twice(compat: tuple[OpenAIProvider, OpenAIConverseMock]) -> None:
    provider, mock = compat
    mock.route.mock(side_effect=[_reject("store"), _reject("store")])
    with pytest.raises(LLMRejected) as info:
        provider.converse(make_converse_request())
    assert info.value.status == 400
    assert len(mock.bodies()) == 2


def test_compat_unrelated_400_not_retried(
    compat: tuple[OpenAIProvider, OpenAIConverseMock],
) -> None:
    provider, mock = compat
    bad = {"error": {"message": "max_output_tokens too large", "type": "x"}}
    mock.route.mock(return_value=httpx.Response(400, json=bad), side_effect=None)
    with pytest.raises(LLMRejected):
        provider.converse(make_converse_request())
    assert len(mock.bodies()) == 1


def test_compat_complete_drops_store_and_reasoning(
    compat: tuple[OpenAIProvider, OpenAIConverseMock],
) -> None:
    provider, mock = compat
    verdict = httpx.Response(
        200, json=_response([_message(Verdict(label="x", confidence=1).model_dump_json())])
    )
    mock.route.mock(side_effect=[_reject("store"), _reject("reasoning"), verdict])
    assert provider.complete(make_request("high")).parsed is not None
    first, second, third = mock.bodies()
    assert first["store"] is False and "store" not in second and "reasoning" in second
    assert "reasoning" not in third and "store" not in third


def test_dropped_field_is_shared_between_complete_and_converse(
    compat: tuple[OpenAIProvider, OpenAIConverseMock],
) -> None:
    provider, mock = compat
    verdict = httpx.Response(
        200, json=_response([_message(Verdict(label="x", confidence=1).model_dump_json())])
    )
    mock.route.mock(side_effect=[_reject("store"), verdict, _ok()])
    provider.complete(make_request())
    provider.converse(make_converse_request())
    assert "store" not in mock.bodies()[-1]


def test_no_drop_without_base_url(
    openai_mock: OpenAIConverseMock, provider: OpenAIProvider
) -> None:
    openai_mock.route.mock(return_value=_reject("store"), side_effect=None)
    with pytest.raises(LLMRejected) as info:
        provider.converse(make_converse_request())
    assert info.value.status == 400
    assert len(openai_mock.bodies()) == 1
    with pytest.raises(openai.BadRequestError):
        provider.complete(make_request())
    assert len(openai_mock.bodies()) == 2


def test_model_available_on_a_compat_server_is_none_for_404_and_errors(
    compat: tuple[OpenAIProvider, OpenAIConverseMock],
) -> None:
    provider, mock = compat
    mock.respond_model(True)
    assert provider.model_available(MODEL) is True
    for found in (False, None):
        mock.respond_model(found)
        assert provider.model_available(MODEL) is None


@pytest.mark.parametrize("status", [401, 403])
def test_model_available_on_a_compat_server_rejects_a_refused_key(
    compat: tuple[OpenAIProvider, OpenAIConverseMock], status: int
) -> None:
    """An auth failure is unambiguous on any endpoint: a compat server's too."""
    provider, mock = compat
    mock.respond_model_status(status)
    with pytest.raises(LLMRejected) as rejected:
        provider.model_available(MODEL)
    assert rejected.value.status == status


def test_model_available_connection_error_is_none(
    openai_mock: OpenAIConverseMock, provider: OpenAIProvider
) -> None:
    openai_mock.model_route.mock(side_effect=httpx.ConnectError("down"))
    assert provider.model_available(MODEL) is None


def _bad(message: str, **error: Any) -> httpx.Response:
    return httpx.Response(400, json={"error": {"message": message, "type": "invalid", **error}})


@pytest.mark.parametrize(
    "message",
    [
        "Invalid value for reasoning effort: supported values include 'low', 'medium'.",
        "Item with id 'rs_1' not found. Items are not persisted when `store` is set to false. "
        "Try again with `store` set to true.",
        "Please include a valid model and store the request properly.",
    ],
)
def test_compat_prose_mentioning_a_field_drops_nothing(
    compat: tuple[OpenAIProvider, OpenAIConverseMock], message: str
) -> None:
    provider, mock = compat
    mock.route.mock(return_value=_bad(message), side_effect=None)
    with pytest.raises(LLMRejected):
        provider.converse(make_converse_request())
    assert len(mock.bodies()) == 1
    mock.route.mock(return_value=_ok(), side_effect=None)
    provider.converse(make_converse_request())
    assert {"store", "include", "reasoning"} <= set(mock.bodies()[-1])


def test_compat_structured_param_decides(
    compat: tuple[OpenAIProvider, OpenAIConverseMock],
) -> None:
    provider, mock = compat
    mock.route.mock(
        side_effect=[
            _bad("Bad request.", param="reasoning.effort"),
            _bad("Mentions 'store' and unsupported things.", param="max_output_tokens"),
        ]
    )
    with pytest.raises(LLMRejected):
        provider.converse(make_converse_request())
    first, second = mock.bodies()
    assert "reasoning" in first and "reasoning" not in second
    assert "store" in second  # a structured param naming something else wins over the prose


_ALL = ["store", "include", "reasoning"]


def _status_error(message: str, body: Any) -> openai.BadRequestError:
    request = httpx2.Request("POST", INTERNAL_URL)
    response = httpx2.Response(400, request=request)
    return openai.BadRequestError(message, response=response, body=body)


def test_compat_body_text_is_read_not_the_generic_message() -> None:
    from firstline.llm.providers.openai import _rejected_field  # pyright: ignore

    sent = ["store", "include", "reasoning"]
    for body in (
        {"message": "Unknown parameter: 'include'."},
        {"detail": "Unknown parameter: 'include'."},
        {"error": {"message": "Unknown parameter: 'include'."}},
    ):
        assert _rejected_field(_status_error("Bad request", body), sent) == "include"
    assert _rejected_field(_status_error("Bad request", {"code": 7}), sent) is None


@pytest.mark.parametrize(
    "message",
    [
        "Invalid schema for function 'get_order': In context=('properties', 'store'), "
        "'patternProperties' is not permitted.",
        "Unknown parameter: 'tools'. Supported parameters are 'model', 'input', 'store', "
        "'reasoning'.",
        "Unknown item 'rs_1': items are not stored when 'store' is false.",
        "Unsupported input item type: 'reasoning'.",
        "Failed to extract 'reasoning' summary",
    ],
)
def test_compat_rejection_must_sit_beside_the_field(message: str) -> None:
    from firstline.llm.providers.openai import _rejected_field  # pyright: ignore

    exc = _status_error(message, {"error": {"message": message}})
    assert _rejected_field(exc, ["store", "include", "reasoning"]) is None


@pytest.mark.parametrize(
    ("message", "field"),
    [
        ("'store' is not supported.", "store"),
        ("Parameter `include` is not allowed for this model.", "include"),
        ('"reasoning" are not permitted here', "reasoning"),
        ("'reasoning.effort' unsupported", "reasoning"),
    ],
)
def test_compat_rejection_after_the_field(message: str, field: str) -> None:
    """The suffix form: the quoted field, then the rejection ("'store' is not supported")."""
    from firstline.llm.providers.openai import _rejected_field  # pyright: ignore

    exc = _status_error(message, {"error": {"message": message}})
    assert _rejected_field(exc, ["store", "include", "reasoning"]) == field


@pytest.mark.parametrize(
    ("message", "param", "sent", "field"),
    [
        ("Unknown parameter: 'reasoning.encrypted_content'.", None, _ALL, "include"),
        ("'reasoning.encrypted_content' is not supported.", None, _ALL, "include"),
        ("Bad request.", "reasoning.encrypted_content", _ALL, "include"),
        # Without `include` sent, its value names nothing Firstline sent: nothing is dropped.
        ("'reasoning.encrypted_content' is not supported.", None, ["store", "reasoning"], None),
        ("Unsupported parameter: 'reasoning.effort'.", None, _ALL, "reasoning"),
    ],
)
def test_compat_include_value_names_include_not_reasoning(
    message: str, param: str | None, sent: list[str], field: str | None
) -> None:
    from firstline.llm.providers.openai import _rejected_field  # pyright: ignore

    error: dict[str, Any] = {"message": message} | ({"param": param} if param else {})
    exc = _status_error(message, {"error": error})
    assert _rejected_field(exc, sent) == field


def test_compat_rejection_match_is_linear_in_the_message() -> None:
    """A long run of whitespace after a rejection phrase, with no field after it, is matched
    in linear time (no two unbounded whitespace runs side by side)."""
    from firstline.llm.providers.openai import _rejected_field  # pyright: ignore

    message = "Unsupported parameter" + " " * 30_000 + "!"
    exc = _status_error(message, {"error": {"message": message}})
    start = time.perf_counter()
    assert _rejected_field(exc, ["store", "include", "reasoning"]) is None
    assert time.perf_counter() - start < 0.5
    for spaced in ("Unsupported parameter : 'store'", "Unsupported parameter:   'store'"):
        exc = _status_error(spaced, {"error": {"message": spaced}})
        assert _rejected_field(exc, ["store"]) == "store", spaced


def test_compat_not_persisted_beats_a_structured_param() -> None:
    from firstline.llm.providers.openai import _rejected_field  # pyright: ignore

    message = "Items are not persisted when `store` is set to false."
    exc = _status_error(message, {"error": {"message": message, "param": "store"}})
    assert _rejected_field(exc, ["store", "include", "reasoning"]) is None


def test_dropping_store_warns_once_with_fixed_text(
    compat: tuple[OpenAIProvider, OpenAIConverseMock], caplog: pytest.LogCaptureFixture
) -> None:
    provider, mock = compat
    mock.route.mock(
        side_effect=[_bad("Unsupported parameter: 'store'. jane.doe@acme.example"), _ok(), _ok()]
    )
    with caplog.at_level("WARNING"):
        provider.converse(make_converse_request())
        provider.converse(make_converse_request())
    [record] = [r for r in caplog.records if "store" in r.getMessage()]
    assert "jane.doe" not in record.getMessage()


def test_complete_errors_carry_only_the_type_name(
    openai_mock: OpenAIConverseMock, provider: OpenAIProvider
) -> None:
    openai_mock.respond_status(500)
    with pytest.raises(LLMRetryable) as info:
        provider.complete(make_request())
    assert str(info.value) == "InternalServerError" and info.value.__cause__ is None
