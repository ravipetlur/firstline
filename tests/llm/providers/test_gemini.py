import dataclasses
import json
from typing import Any

import httpx
import pytest
import respx
from contract.httpx2_bridge import bridge_client
from contract.provider_contract import ProviderContract, Verdict, make_request
from google import genai
from google.genai import errors, types
from pydantic import BaseModel

from firstline.config import LLMConfig, SecretRef
from firstline.llm.providers.gemini import GeminiProvider
from firstline.llm.registry import build_provider
from firstline.llm.types import LLMOutputInvalid, LLMRefusal, LLMRetryable

MODELS = "https://generativelanguage.googleapis.com/v1/models"
BASE = f"{MODELS}/test-model"
USAGE = {"promptTokenCount": 11, "candidatesTokenCount": 7, "totalTokenCount": 18}


def _candidate(text: str, finish: str = "STOP") -> dict[str, Any]:
    return {
        "content": {"role": "model", "parts": [{"text": text}]},
        "finishReason": finish,
        "index": 0,
    }


def _body(text: str, usage: dict[str, int] | None = None) -> dict[str, Any]:
    return {
        "candidates": [_candidate(text)],
        "usageMetadata": usage or USAGE,
        "modelVersion": "test-model",
    }


def _client(router: respx.MockRouter) -> genai.Client:
    return genai.Client(
        api_key="test-key",
        http_options=types.HttpOptions(httpx_client=bridge_client(router)),
    )


class GeminiMock:
    def __init__(self, router: respx.MockRouter) -> None:
        self.router = router
        self.route = router.post(f"{BASE}:generateContent")
        self.client = _client(router)

    def respond_parsed(self, obj: BaseModel, usage: dict[str, int] | None = None) -> None:
        self.route.respond(200, json=_body(obj.model_dump_json(), usage))

    def respond_text(self, text: str) -> None:
        self.route.respond(200, json=_body(text))

    def respond_refusal(self) -> None:
        self.route.respond(
            200, json={"promptFeedback": {"blockReason": "SAFETY"}, "usageMetadata": USAGE}
        )

    def respond_rate_limited(self) -> None:
        self.route.respond(
            429,
            json={"error": {"code": 429, "message": "slow down", "status": "RESOURCE_EXHAUSTED"}},
        )

    def respond_invalid_json(self) -> None:
        self.route.respond(200, json=_body("this is not json"))

    def respond_count_tokens(self, n: int) -> None:
        self.router.post(f"{BASE}:countTokens").respond(200, json={"totalTokens": n})

    def sent_effort(self) -> str | None:
        thinking = self.last_body()["generationConfig"].get("thinkingConfig")
        return thinking["thinking_level"].lower() if thinking else None

    def last_body(self) -> dict[str, Any]:
        return json.loads(self.route.calls.last.request.content)


@pytest.fixture
def gemini_mock():
    with respx.mock(assert_all_called=False) as router:
        yield GeminiMock(router)


class TestGemini(ProviderContract):
    __test__ = True

    @pytest.fixture
    def mock(self, gemini_mock: GeminiMock) -> GeminiMock:
        return gemini_mock

    @pytest.fixture
    def provider(self, gemini_mock: GeminiMock) -> GeminiProvider:
        return GeminiProvider(api_key="test-key", client=gemini_mock.client)


def test_request_shape(gemini_mock: GeminiMock) -> None:
    gemini_mock.respond_parsed(Verdict(label="x", confidence=1.0))
    GeminiProvider(api_key="test-key", client=gemini_mock.client).complete(make_request())
    body = gemini_mock.last_body()
    assert body["systemInstruction"]["parts"][0]["text"].startswith("You triage")
    assert body["contents"][0]["role"] == "user"
    assert body["contents"][0]["parts"][0]["text"] == "Printer on floor 3 is offline."
    config = body["generationConfig"]
    assert config["responseMimeType"] == "application/json"
    assert config["maxOutputTokens"] == 256
    assert "label" in json.dumps(config["responseSchema"])
    assert "thinkingConfig" not in config  # test-model has no known thinking support


@pytest.mark.parametrize(
    ("effort", "level"),
    [("low", "LOW"), ("medium", "MEDIUM"), ("high", "HIGH"), ("xhigh", "HIGH"), ("max", "HIGH")],
)
def test_effort_maps_to_thinking_level_on_gemini_3(
    gemini_mock: GeminiMock, effort: str, level: str
) -> None:
    mock = gemini_mock
    mock.router.post(f"{MODELS}/gemini-3-pro:generateContent").respond(
        200, json=_body(Verdict(label="x", confidence=1.0).model_dump_json())
    )
    req = dataclasses.replace(make_request(effort), model="gemini-3-pro")
    GeminiProvider(api_key="test-key", client=mock.client).complete(req)
    sent = json.loads(mock.router.calls.last.request.content)["generationConfig"]["thinkingConfig"]
    # the SDK forwards this nested key snake_case; the API accepts it
    assert sent == {"thinking_level": level}


def test_effort_ignored_for_other_models(gemini_mock: GeminiMock) -> None:
    gemini_mock.respond_parsed(Verdict(label="x", confidence=1.0))
    req = dataclasses.replace(make_request("high"), model="gemini-2.5-flash")
    gemini_mock.router.post(f"{MODELS}/gemini-2.5-flash:generateContent").respond(
        200, json=_body(Verdict(label="x", confidence=1.0).model_dump_json())
    )
    GeminiProvider(api_key="test-key", client=gemini_mock.client).complete(req)
    body = json.loads(gemini_mock.router.calls.last.request.content)
    assert "thinkingConfig" not in body["generationConfig"]


def test_thinking_and_tool_use_tokens_are_billed(gemini_mock: GeminiMock) -> None:
    gemini_mock.respond_parsed(
        Verdict(label="x", confidence=1.0),
        usage={
            "promptTokenCount": 100,
            "toolUsePromptTokenCount": 15,
            "candidatesTokenCount": 20,
            "thoughtsTokenCount": 30,
            "cachedContentTokenCount": 40,
            "totalTokenCount": 165,
        },
    )
    usage = (
        GeminiProvider(api_key="test-key", client=gemini_mock.client).complete(make_request()).usage
    )
    assert (usage.input_tokens, usage.cache_read_tokens, usage.output_tokens) == (75, 40, 50)


def test_empty_generation_is_invalid_with_usage(gemini_mock: GeminiMock) -> None:
    body = _body("")
    body["candidates"] = [{"finishReason": "STOP", "index": 0}]
    gemini_mock.route.respond(200, json=body)
    provider = GeminiProvider(api_key="test-key", client=gemini_mock.client)
    with pytest.raises(LLMOutputInvalid) as info:
        provider.complete(make_request(schema=None))
    assert info.value.usage is not None and info.value.usage.output_tokens == 7


def test_usage_cached_tokens_split_from_input(gemini_mock: GeminiMock) -> None:
    gemini_mock.respond_parsed(
        Verdict(label="x", confidence=1.0),
        usage={
            "promptTokenCount": 100,
            "candidatesTokenCount": 20,
            "cachedContentTokenCount": 40,
            "totalTokenCount": 120,
        },
    )
    usage = (
        GeminiProvider(api_key="test-key", client=gemini_mock.client).complete(make_request()).usage
    )
    # Gemini counts cached tokens inside promptTokenCount; Usage keeps them disjoint.
    assert (usage.input_tokens, usage.cache_read_tokens, usage.output_tokens) == (60, 40, 20)


def test_plain_text_without_schema(gemini_mock: GeminiMock) -> None:
    gemini_mock.respond_text("hello")
    resp = GeminiProvider(api_key="test-key", client=gemini_mock.client).complete(
        make_request(schema=None)
    )
    assert resp.text == "hello" and resp.parsed is None
    config = gemini_mock.last_body()["generationConfig"]
    assert "responseSchema" not in config and "responseMimeType" not in config


def test_gemini_safety_block_is_refusal(gemini_mock: GeminiMock) -> None:
    gemini_mock.respond_refusal()
    with pytest.raises(LLMRefusal, match="SAFETY"):
        GeminiProvider(api_key="test-key", client=gemini_mock.client).complete(make_request())


def test_safety_finish_reason_is_refusal(gemini_mock: GeminiMock) -> None:
    body = _body("")
    body["candidates"] = [{"finishReason": "SAFETY", "index": 0}]
    gemini_mock.route.respond(200, json=body)
    with pytest.raises(LLMRefusal):
        GeminiProvider(api_key="test-key", client=gemini_mock.client).complete(make_request())


def test_invalid_output_keeps_usage(gemini_mock: GeminiMock) -> None:
    gemini_mock.respond_invalid_json()
    provider = GeminiProvider(api_key="test-key", client=gemini_mock.client)
    with pytest.raises(LLMOutputInvalid) as info:
        provider.complete(make_request())
    assert info.value.usage is not None and info.value.usage.output_tokens == 7


def test_server_and_connection_errors_are_retryable(gemini_mock: GeminiMock) -> None:
    provider = GeminiProvider(api_key="test-key", client=gemini_mock.client)
    gemini_mock.route.respond(503, json={"error": {"code": 503, "message": "x"}})
    with pytest.raises(LLMRetryable):
        provider.complete(make_request())
    gemini_mock.route.mock(side_effect=httpx.ConnectError("down"))
    with pytest.raises(LLMRetryable):
        provider.complete(make_request())


def test_other_status_errors_are_reraised(gemini_mock: GeminiMock) -> None:
    gemini_mock.route.respond(400, json={"error": {"code": 400, "message": "bad"}})
    with pytest.raises(errors.ClientError):
        GeminiProvider(api_key="test-key", client=gemini_mock.client).complete(make_request())


def test_client_has_explicit_timeout() -> None:
    provider = GeminiProvider(api_key="test-key")
    assert provider._client._api_client._http_options.timeout == 120_000


def test_api_key_not_in_errors(gemini_mock: GeminiMock) -> None:
    gemini_mock.route.respond(503, json={"error": {"code": 503, "message": "x"}})
    provider = GeminiProvider(api_key="test-key", client=gemini_mock.client)
    with pytest.raises(LLMRetryable) as info:
        provider.complete(make_request())
    assert "test-key" not in str(info.value)


def test_registry_builds_gemini(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    cfg = LLMConfig(provider="gemini", model="test-model", api_key=SecretRef("env:GEMINI_API_KEY"))
    assert build_provider(cfg).name == "gemini"


def test_missing_usage_is_marked(gemini_mock: GeminiMock) -> None:
    body = _body("hello")
    del body["usageMetadata"]
    gemini_mock.route.respond(200, json=body)
    resp = GeminiProvider(api_key="test-key", client=gemini_mock.client).complete(
        make_request(schema=None)
    )
    assert resp.usage_missing is True


def test_present_usage_is_not_marked(gemini_mock: GeminiMock) -> None:
    gemini_mock.respond_text("hello")
    resp = GeminiProvider(api_key="test-key", client=gemini_mock.client).complete(
        make_request(schema=None)
    )
    assert resp.usage_missing is False
