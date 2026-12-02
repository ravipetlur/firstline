import json
from typing import Any

import anthropic
import httpx
import httpx2
import pytest
import respx
from contract.provider_contract import ProviderContract, Verdict, make_request
from pydantic import BaseModel

from firstline.llm.providers.anthropic import AnthropicProvider
from firstline.llm.types import LLMRefusal, LLMRetryable

URL = "https://api.anthropic.com/v1/messages"
COUNT_URL = "https://api.anthropic.com/v1/messages/count_tokens"


def _message(text: str, *, stop_reason: str = "end_turn", usage: dict[str, int] | None = None):
    return {
        "id": "msg_synthetic",
        "type": "message",
        "role": "assistant",
        "model": "claude-opus-5-5",
        "content": [{"type": "text", "text": text}],
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": usage or {"input_tokens": 11, "output_tokens": 7},
    }


class AnthropicMock:
    def __init__(self, router: respx.MockRouter) -> None:
        self.router = router
        self.route = router.post(URL)

    def respond_parsed(self, obj: BaseModel, usage: dict[str, int] | None = None) -> None:
        self.route.respond(200, json=_message(obj.model_dump_json(), usage=usage))

    def respond_text(self, text: str) -> None:
        self.route.respond(200, json=_message(text))

    def respond_refusal(self) -> None:
        body = _message("", stop_reason="refusal", usage={"input_tokens": 11, "output_tokens": 7})
        body["stop_details"] = {"type": "refusal", "category": "general_harms"}
        self.route.respond(200, json=body)

    def respond_rate_limited(self) -> None:
        self.route.respond(
            429,
            json={"type": "error", "error": {"type": "rate_limit_error", "message": "slow down"}},
        )

    def respond_invalid_json(self) -> None:
        self.route.respond(200, json=_message("this is not json"))

    def respond_count_tokens(self, n: int) -> None:
        self.router.post(COUNT_URL).respond(200, json={"input_tokens": n})

    def sent_effort(self) -> str | None:
        return self.last_body()["output_config"]["effort"]

    def last_body(self) -> dict[str, Any]:
        return json.loads(self.route.calls.last.request.content)


def _bridge(router: respx.MockRouter) -> anthropic.Anthropic:
    """The SDK uses `httpx2`, which respx cannot patch; forward its requests to the respx router."""

    def handler(request: httpx2.Request) -> httpx2.Response:
        forwarded = httpx.Request(
            request.method, str(request.url), headers=request.headers.raw, content=request.read()
        )
        try:
            response = router.handler(forwarded)
        except httpx.ConnectError as exc:
            raise httpx2.ConnectError(str(exc), request=request) from exc
        return httpx2.Response(
            response.status_code, headers=response.headers.raw, content=response.content
        )

    return anthropic.Anthropic(
        api_key="test-key",
        max_retries=0,
        http_client=httpx2.Client(transport=httpx2.MockTransport(handler)),
    )


@pytest.fixture
def anthropic_mock():
    with respx.mock(assert_all_called=False) as router:
        mock = AnthropicMock(router)
        mock.client = _bridge(router)
        yield mock


class TestAnthropic(ProviderContract):
    __test__ = True

    @pytest.fixture
    def mock(self, anthropic_mock: AnthropicMock) -> AnthropicMock:
        return anthropic_mock

    @pytest.fixture
    def provider(self, anthropic_mock: AnthropicMock) -> AnthropicProvider:
        return AnthropicProvider(api_key="test-key", client=anthropic_mock.client)


def test_usage_mapping_includes_cache(anthropic_mock: AnthropicMock) -> None:
    mock = anthropic_mock
    mock.respond_parsed(
        Verdict(label="x", confidence=1.0),
        usage={
            "input_tokens": 100,
            "output_tokens": 20,
            "cache_read_input_tokens": 5,
            "cache_creation_input_tokens": 3,
        },
    )
    usage = AnthropicProvider(api_key="test-key", client=mock.client).complete(make_request()).usage
    assert (usage.input_tokens, usage.output_tokens) == (100, 20)
    assert (usage.cache_read_tokens, usage.cache_write_tokens) == (5, 3)


def test_request_has_fallbacks_and_no_tool_choice(anthropic_mock: AnthropicMock) -> None:
    mock = anthropic_mock
    mock.respond_parsed(Verdict(label="x", confidence=1.0))
    AnthropicProvider(api_key="test-key", client=mock.client).complete(make_request("high"))
    body = mock.last_body()
    assert body["fallbacks"] == "default"
    assert body["output_config"]["effort"] == "high"
    assert body["output_config"]["format"]["type"] == "json_schema"
    assert body["output_config"]["format"]["schema"]["additionalProperties"] is False
    assert "tool_choice" not in body and "thinking" not in body
    assert body["model"] == "test-model" and body["max_tokens"] == 256
    request = mock.route.calls.last.request
    assert "server-side-fallback-2026-07-01" in request.headers["anthropic-beta"]


def test_plain_text_without_schema(anthropic_mock: AnthropicMock) -> None:
    mock = anthropic_mock
    mock.respond_text("hello")
    provider = AnthropicProvider(api_key="test-key", client=mock.client)
    resp = provider.complete(make_request(schema=None))
    assert resp.text == "hello" and resp.parsed is None
    assert "fallbacks" in mock.last_body()


def test_refusal_carries_category(anthropic_mock: AnthropicMock) -> None:
    mock = anthropic_mock
    mock.respond_refusal()
    with pytest.raises(LLMRefusal, match="general_harms"):
        AnthropicProvider(api_key="test-key", client=mock.client).complete(make_request())


def test_server_error_and_connection_error_are_retryable(anthropic_mock: AnthropicMock) -> None:
    mock = anthropic_mock
    provider = AnthropicProvider(api_key="test-key", client=mock.client)
    mock.route.respond(500, json={"type": "error", "error": {"type": "api_error", "message": "x"}})
    with pytest.raises(LLMRetryable):
        provider.complete(make_request())
    mock.route.mock(side_effect=httpx.ConnectError("down"))
    with pytest.raises(LLMRetryable):
        provider.complete(make_request())


def test_other_status_errors_are_reraised(anthropic_mock: AnthropicMock) -> None:
    mock = anthropic_mock
    import anthropic

    mock.route.respond(
        400, json={"type": "error", "error": {"type": "invalid_request_error", "message": "bad"}}
    )
    with pytest.raises(anthropic.BadRequestError):
        AnthropicProvider(api_key="test-key", client=mock.client).complete(make_request())


def test_client_has_no_sdk_retries() -> None:
    assert AnthropicProvider(api_key="test-key")._client.max_retries == 0


def test_invalid_output_keeps_usage(anthropic_mock: AnthropicMock) -> None:
    from firstline.llm.types import LLMOutputInvalid

    anthropic_mock.respond_invalid_json()
    provider = AnthropicProvider(api_key="test-key", client=anthropic_mock.client)
    with pytest.raises(LLMOutputInvalid) as info:
        provider.complete(make_request())
    assert info.value.usage is not None and info.value.usage.output_tokens == 7


LEAK = "jane.doe@acme.example"


@pytest.mark.parametrize(
    "text",
    [
        f"Sure! Contact {LEAK} now, or {LEAK}.",  # not JSON
        '{"label": "' + LEAK + '", "confidence": "' + LEAK + '"}',  # JSON, wrong type
    ],
)
def test_invalid_output_message_carries_no_model_text(anthropic_mock, text: str) -> None:  # type: ignore[no-untyped-def]
    from firstline.llm.types import LLMOutputInvalid

    anthropic_mock.respond_text(text)
    provider = AnthropicProvider(api_key="test-key", client=anthropic_mock.client)
    with pytest.raises(LLMOutputInvalid) as info:
        provider.complete(make_request())
    message = str(info.value)
    assert LEAK not in message and "Sure" not in message, message
    assert ":" in message  # loc:type pairs
