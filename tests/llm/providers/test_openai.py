import json
import math
from typing import Any

import httpx
import openai
import pytest
import respx
from contract.httpx2_bridge import bridge_client
from contract.provider_contract import ProviderContract, Verdict, make_request
from pydantic import BaseModel

from firstline.config import LLMConfig, SecretRef
from firstline.llm.providers.openai import OpenAIProvider
from firstline.llm.registry import build_provider
from firstline.llm.types import LLMOutputInvalid, LLMRefusal, LLMRetryable

URL = "https://api.openai.com/v1/responses"
INTERNAL_URL = "http://llm.internal.example/v1/responses"


def _response(
    content: list[dict[str, Any]], *, usage: dict[str, Any] | None = None, status: str = "completed"
) -> dict[str, Any]:
    return {
        "id": "resp_synthetic",
        "object": "response",
        "created_at": 0,
        "model": "test-model",
        "status": status,
        "output": [
            {
                "type": "message",
                "id": "msg_synthetic",
                "role": "assistant",
                "status": "completed",
                "content": content,
            }
        ],
        "usage": usage
        or {
            "input_tokens": 11,
            "input_tokens_details": {"cached_tokens": 0},
            "output_tokens": 7,
            "output_tokens_details": {"reasoning_tokens": 0},
            "total_tokens": 18,
        },
        "parallel_tool_calls": True,
        "tool_choice": "auto",
        "tools": [],
    }


def _text(text: str) -> list[dict[str, Any]]:
    return [{"type": "output_text", "text": text, "annotations": []}]


class OpenAIMock:
    def __init__(self, router: respx.MockRouter, url: str = URL) -> None:
        self.router = router
        self.route = router.post(url)
        self.client = openai.OpenAI(
            api_key="test-key", max_retries=0, http_client=bridge_client(router)
        )

    def respond_parsed(self, obj: BaseModel, usage: dict[str, Any] | None = None) -> None:
        self.route.respond(200, json=_response(_text(obj.model_dump_json()), usage=usage))

    def respond_text(self, text: str) -> None:
        self.route.respond(200, json=_response(_text(text)))

    def respond_refusal(self) -> None:
        body = _response([{"type": "refusal", "refusal": "I cannot help with that."}])
        self.route.respond(200, json=body)

    def respond_rate_limited(self) -> None:
        self.route.respond(
            429, json={"error": {"message": "slow down", "type": "rate_limit_error"}}
        )

    def respond_invalid_json(self) -> None:
        self.route.respond(200, json=_response(_text("this is not json")))

    def respond_count_tokens(self, n: int) -> None:
        """No endpoint is used for OpenAI counting; the heuristic is checked separately."""

    def sent_effort(self) -> str | None:
        return self.last_body().get("reasoning", {}).get("effort")

    def last_body(self) -> dict[str, Any]:
        return json.loads(self.route.calls.last.request.content)


@pytest.fixture
def openai_mock():
    with respx.mock(assert_all_called=False) as router:
        yield OpenAIMock(router)


class TestOpenAI(ProviderContract):
    __test__ = True

    @pytest.fixture
    def mock(self, openai_mock: OpenAIMock) -> OpenAIMock:
        return openai_mock

    @pytest.fixture
    def provider(self, openai_mock: OpenAIMock) -> OpenAIProvider:
        return OpenAIProvider(api_key="test-key", client=openai_mock.client)

    def test_count_tokens_positive(self, provider: OpenAIProvider, mock: OpenAIMock) -> None:
        # Heuristic (chars / 3, rounded up), no network call.
        req = make_request()
        chars = len(req.system) + len(req.messages[0]["content"])
        assert provider.count_tokens(req) == math.ceil(chars / 3) > 0
        assert not mock.route.called


def test_request_shape(openai_mock: OpenAIMock) -> None:
    openai_mock.respond_parsed(Verdict(label="x", confidence=1.0))
    OpenAIProvider(api_key="test-key", client=openai_mock.client).complete(make_request("high"))
    body = openai_mock.last_body()
    assert body["model"] == "test-model" and body["max_output_tokens"] == 256
    assert body["instructions"].startswith("You triage")
    assert body["input"][0]["role"] == "user"
    assert body["reasoning"] == {"effort": "high"}
    assert body["text"]["format"]["type"] == "json_schema"
    assert body["text"]["format"]["schema"]["properties"]["label"]


def test_complete_sends_store_false(openai_mock: OpenAIMock) -> None:
    openai_mock.respond_parsed(Verdict(label="x", confidence=1.0))
    OpenAIProvider(api_key="test-key", client=openai_mock.client).complete(make_request())
    assert openai_mock.last_body()["store"] is False


def test_usage_cached_tokens_split_from_input(openai_mock: OpenAIMock) -> None:
    openai_mock.respond_parsed(
        Verdict(label="x", confidence=1.0),
        usage={
            "input_tokens": 100,
            "input_tokens_details": {"cached_tokens": 40},
            "output_tokens": 20,
            "output_tokens_details": {"reasoning_tokens": 0},
            "total_tokens": 120,
        },
    )
    usage = (
        OpenAIProvider(api_key="test-key", client=openai_mock.client).complete(make_request()).usage
    )
    # OpenAI counts cached tokens inside input_tokens; Usage keeps them disjoint.
    assert (usage.input_tokens, usage.cache_read_tokens, usage.output_tokens) == (60, 40, 20)


def test_plain_text_without_schema(openai_mock: OpenAIMock) -> None:
    openai_mock.respond_text("hello")
    provider = OpenAIProvider(api_key="test-key", client=openai_mock.client)
    resp = provider.complete(make_request(schema=None))
    assert resp.text == "hello" and resp.parsed is None
    assert "text" not in openai_mock.last_body()


def test_refusal_detected_before_parsing(openai_mock: OpenAIMock) -> None:
    openai_mock.respond_refusal()
    with pytest.raises(LLMRefusal, match="cannot help"):
        OpenAIProvider(api_key="test-key", client=openai_mock.client).complete(make_request())


def test_invalid_output_keeps_usage(openai_mock: OpenAIMock) -> None:
    openai_mock.respond_invalid_json()
    provider = OpenAIProvider(api_key="test-key", client=openai_mock.client)
    with pytest.raises(LLMOutputInvalid) as info:
        provider.complete(make_request())
    assert info.value.usage is not None and info.value.usage.output_tokens == 7


def test_server_and_connection_errors_are_retryable(openai_mock: OpenAIMock) -> None:
    provider = OpenAIProvider(api_key="test-key", client=openai_mock.client)
    openai_mock.route.respond(500, json={"error": {"message": "x", "type": "server_error"}})
    with pytest.raises(LLMRetryable):
        provider.complete(make_request())
    openai_mock.route.mock(side_effect=httpx.ConnectError("down"))
    with pytest.raises(LLMRetryable):
        provider.complete(make_request())


def test_other_status_errors_are_reraised(openai_mock: OpenAIMock) -> None:
    openai_mock.route.respond(400, json={"error": {"message": "bad", "type": "invalid"}})
    with pytest.raises(openai.BadRequestError):
        OpenAIProvider(api_key="test-key", client=openai_mock.client).complete(make_request())
    assert openai_mock.route.call_count == 1


def test_client_has_no_sdk_retries_and_explicit_timeout() -> None:
    client = OpenAIProvider(api_key="test-key")._client
    assert client.max_retries == 0
    assert client.timeout == 120.0


def test_api_key_not_in_errors(openai_mock: OpenAIMock) -> None:
    openai_mock.route.respond(500, json={"error": {"message": "x", "type": "server_error"}})
    provider = OpenAIProvider(api_key="test-key", client=openai_mock.client)
    with pytest.raises(LLMRetryable) as info:
        provider.complete(make_request())
    assert "test-key" not in str(info.value)


@pytest.fixture
def internal_provider(monkeypatch: pytest.MonkeyPatch):
    """A provider built with `base_url`, its own client bridged to the respx router."""
    with respx.mock(assert_all_called=False) as router:
        route = router.post(INTERNAL_URL)
        real = openai.OpenAI
        monkeypatch.setattr(
            "firstline.llm.providers.openai.openai.OpenAI",
            lambda **kw: real(**kw, http_client=bridge_client(router)),
        )
        provider = OpenAIProvider(api_key="test-key", base_url="http://llm.internal.example/v1")
        yield provider, route


def _ok_body() -> dict[str, Any]:
    return _response(_text(Verdict(label="x", confidence=1.0).model_dump_json()))


def test_openai_base_url_used(internal_provider) -> None:
    provider, route = internal_provider
    route.respond(200, json=_ok_body())
    assert provider.complete(make_request()).parsed is not None
    assert route.call_count == 1


_REASONING_400 = {"error": {"message": "Unsupported parameter: 'reasoning'.", "type": "invalid"}}


def test_openai_compatible_drops_reasoning_after_400(internal_provider) -> None:
    provider, route = internal_provider
    route.side_effect = [
        httpx.Response(400, json=_REASONING_400),
        httpx.Response(200, json=_ok_body()),
        httpx.Response(200, json=_ok_body()),
    ]
    assert provider.complete(make_request("high")).parsed is not None
    first, second = (json.loads(c.request.content) for c in route.calls)
    assert "reasoning" in first and "reasoning" not in second
    # Remembered for this instance: the next call does not send it at all.
    provider.complete(make_request("high"))
    assert route.call_count == 3
    assert "reasoning" not in json.loads(route.calls.last.request.content)


def test_openai_compatible_does_not_retry_other_400s(internal_provider) -> None:
    provider, route = internal_provider
    route.respond(400, json={"error": {"message": "max_output_tokens too large", "type": "x"}})
    with pytest.raises(openai.BadRequestError):
        provider.complete(make_request())
    assert route.call_count == 1
    route.respond(200, json=_ok_body())
    provider.complete(make_request())
    assert "reasoning" in json.loads(route.calls.last.request.content)  # not dropped


def test_reasoning_400_not_swallowed_without_base_url(openai_mock: OpenAIMock) -> None:
    openai_mock.route.respond(400, json=_REASONING_400)
    with pytest.raises(openai.BadRequestError):
        OpenAIProvider(api_key="test-key", client=openai_mock.client).complete(make_request())
    assert openai_mock.route.call_count == 1


def test_registry_builds_openai(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    cfg = LLMConfig(provider="openai", model="test-model", api_key=SecretRef("env:OPENAI_API_KEY"))
    assert build_provider(cfg).name == "openai"


def test_failed_or_empty_response_is_invalid_with_usage(openai_mock: OpenAIMock) -> None:
    provider = OpenAIProvider(api_key="test-key", client=openai_mock.client)
    failed = _response([], status="failed")
    failed["error"] = {"code": "server_error", "message": "boom"}
    openai_mock.route.respond(200, json=failed)
    with pytest.raises(LLMOutputInvalid) as info:
        provider.complete(make_request(schema=None))
    assert info.value.usage is not None and info.value.usage.output_tokens == 7
    openai_mock.route.respond(200, json=_response(_text("")))
    with pytest.raises(LLMOutputInvalid):
        provider.complete(make_request(schema=None))


def test_private_schema_helper_still_importable() -> None:
    """The provider relies on a private SDK helper; an upgrade that moves it must fail here."""
    from openai.lib._pydantic import to_strict_json_schema

    assert to_strict_json_schema(Verdict)["additionalProperties"] is False


def test_missing_usage_is_marked(openai_mock: OpenAIMock) -> None:
    body = _response(_text("hello"))
    body["usage"] = None
    openai_mock.route.respond(200, json=body)
    resp = OpenAIProvider(api_key="test-key", client=openai_mock.client).complete(
        make_request(schema=None)
    )
    assert resp.usage_missing is True


def test_present_usage_is_not_marked(openai_mock: OpenAIMock) -> None:
    openai_mock.respond_text("hello")
    resp = OpenAIProvider(api_key="test-key", client=openai_mock.client).complete(
        make_request(schema=None)
    )
    assert resp.usage_missing is False


LEAK = "jane.doe@acme.example"


@pytest.mark.parametrize(
    "text",
    [
        f"Sure! Contact {LEAK} now, or {LEAK}.",  # not JSON
        '{"label": "' + LEAK + '", "confidence": "' + LEAK + '"}',  # JSON, wrong type
    ],
)
def test_invalid_output_message_carries_no_model_text(openai_mock, text: str) -> None:  # type: ignore[no-untyped-def]
    from firstline.llm.types import LLMOutputInvalid

    openai_mock.respond_text(text)
    provider = OpenAIProvider(api_key="test-key", client=openai_mock.client)
    with pytest.raises(LLMOutputInvalid) as info:
        provider.complete(make_request())
    message = str(info.value)
    assert LEAK not in message and "Sure" not in message, message
    assert ":" in message  # loc:type pairs
