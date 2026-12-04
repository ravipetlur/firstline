import dataclasses
import json
from typing import Any

import httpx
import pytest
import respx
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
from google import genai
from google.genai import types
from pydantic import BaseModel, ConfigDict, Field

from firstline.llm.converse import (
    AssistantTurn,
    ToolCall,
    ToolResult,
    ToolResultsTurn,
    ToolSpec,
    UserTurn,
)
from firstline.llm.providers.gemini import GeminiProvider
from firstline.llm.types import LLMRefusal, Usage

MODELS = "https://generativelanguage.googleapis.com/v1/models"
URL = f"{MODELS}/{MODEL}:generateContent"
MODEL_URL = f"{MODELS}/{MODEL}"
SIGNATURE = "c3ludGhldGljLXNpZ25hdHVyZQ=="  # base64 of synthetic bytes


def _usage_json(usage: Usage) -> dict[str, int]:
    return {
        "promptTokenCount": usage.input_tokens + usage.cache_read_tokens,
        "cachedContentTokenCount": usage.cache_read_tokens,
        "candidatesTokenCount": usage.output_tokens,
        "totalTokenCount": usage.input_tokens + usage.cache_read_tokens + usage.output_tokens,
    }


def _response(
    parts: list[dict[str, Any]], finish: str = "STOP", usage: Usage | None = USAGE
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "candidates": [{"content": {"role": "model", "parts": parts}, "finishReason": finish}],
        "modelVersion": MODEL,
    }
    if usage is not None:
        body["usageMetadata"] = _usage_json(usage)
    return body


class GeminiConverseMock:
    def __init__(self, router: respx.MockRouter) -> None:
        self.router = router
        self.route = router.post(URL)
        self.model_route = router.get(MODEL_URL)
        self.spy = SpyClient(router)
        self.client = genai.Client(
            api_key="test-key", http_options=types.HttpOptions(httpx_client=self.spy.client)
        )

    def serve(self, body: dict[str, Any], status: int = 200) -> None:
        self.route.mock(return_value=httpx.Response(status, json=body), side_effect=None)

    def respond_calls(
        self,
        calls: list[tuple[str, str, dict[str, object]]],
        usage: Usage = USAGE,
        *,
        ids: bool = True,
    ) -> list[dict[str, Any]]:
        parts: list[dict[str, Any]] = [{"text": "Checking.", "thought": True}]
        for i, (call_id, name, args) in enumerate(calls):
            call: dict[str, Any] = {"name": name, "args": args}
            if ids:
                call["id"] = call_id
            part: dict[str, Any] = {"functionCall": call}
            if i == 0:
                part["thoughtSignature"] = SIGNATURE
            parts.append(part)
        self.serve(_response(parts, usage=usage))
        return parts

    def respond_text(self, text: str, stop: str) -> None:
        finish = {"end_turn": "STOP", "max_tokens": "MAX_TOKENS", "other": "OTHER"}[stop]
        self.serve(_response([{"text": text}], finish))

    def respond_max_tokens_partial_call(self) -> None:
        call = {"id": "call-cut", "name": "echo", "args": {"text": "PARTIAL-he"}}
        self.serve(_response([{"functionCall": call}], "MAX_TOKENS"))

    def respond_status(self, code: int) -> None:
        error = {"code": code, "message": "vendor detail jane.doe@acme.example", "status": "X"}
        self.serve({"error": error}, status=code)

    def respond_timeout(self) -> None:
        self.route.mock(side_effect=httpx.ReadTimeout("timed out"))

    def respond_unreachable(self, how: str = "refused") -> None:
        error = {"refused": httpx.ConnectError, "timeout": httpx.ConnectTimeout}[how]
        self.route.mock(side_effect=error("cannot connect"))

    def respond_refusal(self) -> None:
        self.serve(_response([], "SAFETY", usage=Usage(11, 7)))

    def respond_model_status(self, code: int) -> None:
        status = {401: "UNAUTHENTICATED", 403: "PERMISSION_DENIED"}.get(code, "UNKNOWN")
        error = {"code": code, "message": "vendor detail jane.doe@acme.example", "status": status}
        self.model_route.mock(return_value=httpx.Response(code, json={"error": error}))

    def respond_model(self, found: bool | None) -> None:
        if found is True:
            self.model_route.mock(
                return_value=httpx.Response(200, json={"name": f"models/{MODEL}"})
            )
        elif found is False:
            error = {"error": {"code": 404, "message": "no", "status": "NOT_FOUND"}}
            self.model_route.mock(return_value=httpx.Response(404, json=error))
        else:
            error = {"error": {"code": 503, "message": "down", "status": "UNAVAILABLE"}}
            self.model_route.mock(return_value=httpx.Response(503, json=error))

    def bodies(self) -> list[dict[str, Any]]:
        return [json.loads(call.request.content) for call in self.route.calls]

    def last_timeout(self) -> float | None:
        return self.spy.timeouts[-1]


@pytest.fixture
def gemini_mock():
    with respx.mock(assert_all_called=False) as router:
        yield GeminiConverseMock(router)


@pytest.fixture
def provider(gemini_mock: GeminiConverseMock) -> GeminiProvider:
    return GeminiProvider(api_key="test-key", client=gemini_mock.client)


class TestGeminiConverse(ToolProviderContract):
    __test__ = True

    @pytest.fixture
    def mock(self, gemini_mock: GeminiConverseMock) -> GeminiConverseMock:
        return gemini_mock

    @pytest.fixture
    def provider(self, gemini_mock: GeminiConverseMock) -> GeminiProvider:
        return GeminiProvider(api_key="test-key", client=gemini_mock.client)


def test_request_shape(gemini_mock: GeminiConverseMock, provider: GeminiProvider) -> None:
    gemini_mock.respond_text("ok", "end_turn")
    provider.converse(make_converse_request(tools=(ECHO, OPEN_MAP), max_tokens=2000))
    [body] = gemini_mock.bodies()
    assert body["systemInstruction"]["parts"] == [{"text": SYSTEM}]
    assert body["contents"] == [{"role": "user", "parts": [{"text": PROMPT}]}]
    assert body["generationConfig"]["maxOutputTokens"] == 2000
    [tool] = body["tools"]
    echo, open_map = tool["functionDeclarations"]
    assert (echo["name"], echo["description"]) == ("echo", ECHO.description)
    assert echo["parameters_json_schema"] == dict(ECHO.input_schema or {})
    assert open_map["parameters_json_schema"] == dict(OPEN_MAP.input_schema or {})
    assert "toolConfig" not in body


def test_automatic_function_calling_disabled(
    gemini_mock: GeminiConverseMock, provider: GeminiProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[Any] = []
    real = gemini_mock.client.models.generate_content

    def spy(**kwargs: Any) -> Any:
        sent.append(kwargs["config"])
        return real(**kwargs)

    monkeypatch.setattr(gemini_mock.client.models, "generate_content", spy)
    gemini_mock.respond_text("ok", "end_turn")
    provider.converse(make_converse_request())
    assert sent[0]["automatic_function_calling"] == {"disable": True}
    # Nothing in the wire body asks the SDK to run tools or the server to force a call.
    assert "automaticFunctionCalling" not in gemini_mock.bodies()[0]


def test_answer_schema_inlines_refs_and_closes_objects(
    gemini_mock: GeminiConverseMock, provider: GeminiProvider
) -> None:
    gemini_mock.respond_text("ok", "end_turn")
    provider.converse(make_converse_request(tools=(ANSWER,)))
    [declaration] = gemini_mock.bodies()[0]["tools"][0]["functionDeclarations"]
    text = json.dumps(declaration)
    assert "$ref" not in text and "$defs" not in text and '"default"' not in text
    schema = declaration["parameters_json_schema"]
    assert schema["additionalProperties"] is False
    assert schema["properties"]["evidence"]["items"]["additionalProperties"] is False


class _Where(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str


class _Lookup(BaseModel):
    model_config = ConfigDict(extra="forbid")

    default: str = Field(description="A field named like a keyword.")
    where: _Where = Field(description="Where to look.")
    limit: int = 5


def test_inlining_keeps_field_names_and_ref_siblings(
    gemini_mock: GeminiConverseMock, provider: GeminiProvider
) -> None:
    """A field named `default` is a field, not the keyword; a `$ref`'s description is kept."""
    gemini_mock.respond_text("ok", "end_turn")
    lookup = ToolSpec("lookup", "Look something up.", input_model=_Lookup)
    provider.converse(make_converse_request(tools=(lookup,)))
    [declaration] = gemini_mock.bodies()[0]["tools"][0]["functionDeclarations"]
    schema = declaration["parameters_json_schema"]
    props = schema["properties"]
    assert set(props) == {"default", "where", "limit"}
    assert props["default"]["description"] == "A field named like a keyword."
    assert props["where"]["description"] == "Where to look."
    assert props["where"]["properties"] == {"path": {"title": "Path", "type": "string"}}
    assert props["where"]["additionalProperties"] is False
    assert "default" not in props["limit"]  # the keyword is still dropped
    text = json.dumps(schema)
    assert "$ref" not in text and "$defs" not in text


def test_missing_call_ids_generated_not_sent_back(
    gemini_mock: GeminiConverseMock, provider: GeminiProvider
) -> None:
    gemini_mock.respond_calls([("", "echo", {"text": "a"}), ("", "echo", {"text": "b"})], ids=False)
    first = provider.converse(make_converse_request())
    assert [c.id for c in first.turn.tool_calls] == ["call-0-0", "call-0-1"]
    results = ToolResultsTurn(
        (ToolResult("call-0-0", "echo", "one"), ToolResult("call-0-1", "echo", "two", True))
    )
    gemini_mock.respond_calls([("", "echo", {"text": "c"})], ids=False)
    second = provider.converse(make_converse_request(turns=(UserTurn(PROMPT), first.turn, results)))
    # The second assistant turn counts the first one.
    assert [c.id for c in second.turn.tool_calls] == ["call-1-0"]
    sent = gemini_mock.bodies()[1]["contents"]
    # The vendor never issued these ids, so the answers pair by name and order, without them.
    assert sent[2] == {
        "role": "user",
        "parts": [
            {"functionResponse": {"name": "echo", "response": {"output": "one"}}},
            {"functionResponse": {"name": "echo", "response": {"error": "two"}}},
        ],
    }
    assert "call-0-0" not in json.dumps(sent)


def test_vendor_call_ids_echoed(gemini_mock: GeminiConverseMock, provider: GeminiProvider) -> None:
    gemini_mock.respond_calls([("vc-1", "echo", {"text": "a"})])
    first = provider.converse(make_converse_request())
    assert [c.id for c in first.turn.tool_calls] == ["vc-1"]
    results = ToolResultsTurn((ToolResult("vc-1", "echo", "one"),), note=LAST_TURN)
    gemini_mock.respond_text("done", "end_turn")
    provider.converse(make_converse_request(turns=(UserTurn(PROMPT), first.turn, results)))
    last = gemini_mock.bodies()[1]["contents"][-1]
    assert last["parts"] == [
        {"functionResponse": {"id": "vc-1", "name": "echo", "response": {"output": "one"}}},
        {"text": LAST_TURN},
    ]


def test_thought_signature_parts_replayed(
    gemini_mock: GeminiConverseMock, provider: GeminiProvider
) -> None:
    raw = gemini_mock.respond_calls([("c1", "echo", {"text": "a"}), ("c2", "echo", {"text": "b"})])
    first = provider.converse(make_converse_request())
    results = ToolResultsTurn((ToolResult("c1", "echo", "a"), ToolResult("c2", "echo", "b")))
    gemini_mock.respond_text("done", "end_turn")
    provider.converse(make_converse_request(turns=(UserTurn(PROMPT), first.turn, results)))
    model_turn = gemini_mock.bodies()[1]["contents"][1]
    assert model_turn["role"] == "model"
    assert model_turn["parts"] == raw
    assert model_turn["parts"][1]["thoughtSignature"] == SIGNATURE
    # The thought part is replayed but is not turn text.
    assert first.turn.text == ""


@pytest.mark.parametrize(
    ("effort", "sent"),
    [("low", "LOW"), ("medium", "MEDIUM"), ("high", "HIGH"), ("xhigh", "HIGH"), ("max", "HIGH")],
)
def test_effort_mapping(
    gemini_mock: GeminiConverseMock, provider: GeminiProvider, effort: Any, sent: str
) -> None:
    gemini_mock.router.post(f"{MODELS}/gemini-3-pro:generateContent").respond(
        200, json=_response([{"text": "ok"}])
    )
    req = dataclasses.replace(make_converse_request(effort=effort), model="gemini-3-pro")
    provider.converse(req)
    body = json.loads(gemini_mock.router.calls.last.request.content)
    assert body["generationConfig"]["thinkingConfig"] == {"thinking_level": sent}


def test_model_available_transport_error_is_none(
    gemini_mock: GeminiConverseMock, provider: GeminiProvider
) -> None:
    gemini_mock.model_route.mock(side_effect=httpx.ConnectError("down"))
    assert provider.model_available(MODEL) is None


def test_effort_ignored_off_gemini_3(
    gemini_mock: GeminiConverseMock, provider: GeminiProvider
) -> None:
    gemini_mock.respond_text("ok", "end_turn")
    provider.converse(make_converse_request(effort="max"))
    assert "thinkingConfig" not in gemini_mock.bodies()[0]["generationConfig"]


def test_safety_block_is_refusal(gemini_mock: GeminiConverseMock, provider: GeminiProvider) -> None:
    gemini_mock.serve(
        {"promptFeedback": {"blockReason": "SAFETY"}, "usageMetadata": _usage_json(USAGE)}
    )
    with pytest.raises(LLMRefusal) as blocked:
        provider.converse(make_converse_request())
    assert blocked.value.usage == USAGE
    assert [(m.model, m.usage) for m in blocked.value.model_usage] == [(MODEL, USAGE)]
    assert "SAFETY" not in str(blocked.value)

    gemini_mock.respond_refusal()
    with pytest.raises(LLMRefusal) as finished:
        provider.converse(make_converse_request())
    assert finished.value.usage == Usage(11, 7)


def test_error_messages_carry_no_vendor_text(
    gemini_mock: GeminiConverseMock, provider: GeminiProvider
) -> None:
    for code in (429, 503, 400):
        gemini_mock.respond_status(code)
        with pytest.raises(Exception) as caught:
            provider.converse(make_converse_request())
        assert "jane.doe" not in str(caught.value)
        assert caught.value.__cause__ is None and caught.value.__suppress_context__


def test_missing_usage_is_flagged(
    gemini_mock: GeminiConverseMock, provider: GeminiProvider
) -> None:
    gemini_mock.serve(_response([{"text": "ok"}], usage=None))
    resp = provider.converse(make_converse_request())
    assert resp.usage_missing is True
    assert resp.usage[0].usage == Usage(0, 0)


def test_usage_is_under_the_requested_model_not_the_version(
    gemini_mock: GeminiConverseMock, provider: GeminiProvider
) -> None:
    body = _response([{"text": "ok"}])
    body["modelVersion"] = f"{MODEL}-001"
    gemini_mock.serve(body)
    resp = provider.converse(make_converse_request())
    assert [u.model for u in resp.usage] == [MODEL]


def test_stop_decided_by_calls_and_stateless_turn_rebuilt(
    gemini_mock: GeminiConverseMock, provider: GeminiProvider
) -> None:
    turn = AssistantTurn(
        "Calling.",
        (ToolCall("c1", "echo", {"text": "a"}), ToolCall("c2", "echo", None, error="cut")),
    )
    results = ToolResultsTurn((ToolResult("c1", "echo", "a"), ToolResult("c2", "echo", "x", True)))
    gemini_mock.respond_text("done", "end_turn")
    provider.converse(make_converse_request(turns=(UserTurn(PROMPT), turn, results)))
    contents = gemini_mock.bodies()[0]["contents"]
    assert contents[1] == {
        "role": "model",
        "parts": [
            {"text": "Calling."},
            {"functionCall": {"name": "echo", "args": {"text": "a"}}},
            {"functionCall": {"name": "echo", "args": {}}},
        ],
    }
    assert "id" not in json.dumps(contents[2])


def test_nudge_follows_assistant_text(
    gemini_mock: GeminiConverseMock, provider: GeminiProvider
) -> None:
    gemini_mock.respond_text("Still looking.", "end_turn")
    first = provider.converse(make_converse_request())
    gemini_mock.respond_text("done", "end_turn")
    provider.converse(make_converse_request(turns=(UserTurn(PROMPT), first.turn, UserTurn(NUDGE))))
    contents = gemini_mock.bodies()[1]["contents"]
    assert [c["role"] for c in contents] == ["user", "model", "user"]
    assert contents[-1]["parts"] == [{"text": NUDGE}]


@pytest.mark.parametrize(
    "candidate",
    [
        {"finishReason": "MALFORMED_FUNCTION_CALL"},
        {"content": {"role": "model"}, "finishReason": "MAX_TOKENS"},
        {"content": {"role": "model", "parts": []}, "finishReason": "MAX_TOKENS"},
    ],
)
def test_empty_model_turn_skipped_and_user_turns_merged(
    gemini_mock: GeminiConverseMock, provider: GeminiProvider, candidate: dict[str, Any]
) -> None:
    gemini_mock.serve({"candidates": [candidate], "usageMetadata": _usage_json(USAGE)})
    first = provider.converse(make_converse_request())
    assert first.turn.tool_calls == ()
    gemini_mock.respond_text("done", "end_turn")
    provider.converse(make_converse_request(turns=(UserTurn(PROMPT), first.turn, UserTurn(NUDGE))))
    assert gemini_mock.bodies()[1]["contents"] == [
        {"role": "user", "parts": [{"text": PROMPT}, {"text": NUDGE}]}
    ]


def test_empty_stateless_turn_skipped(
    gemini_mock: GeminiConverseMock, provider: GeminiProvider
) -> None:
    gemini_mock.respond_text("done", "end_turn")
    provider.converse(
        make_converse_request(turns=(UserTurn(PROMPT), AssistantTurn("", ()), UserTurn(NUDGE)))
    )
    assert gemini_mock.bodies()[0]["contents"] == [
        {"role": "user", "parts": [{"text": PROMPT}, {"text": NUDGE}]}
    ]
