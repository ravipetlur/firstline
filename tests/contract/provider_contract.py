"""Contract every LLM Provider must satisfy.

Subclass it, set `__test__ = True`, and provide `provider` and `mock` fixtures. `mock` exposes
`respond_parsed(obj)`, `respond_refusal()`, `respond_rate_limited()` and `respond_invalid_json()`;
`respond_parsed` should report usage of 11 input and 7 output tokens.
"""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import BaseModel

from firstline.llm.types import (
    LLMOutputInvalid,
    LLMRefusal,
    LLMRequest,
    LLMRetryable,
    Provider,
)


class Verdict(BaseModel):
    label: str
    confidence: float


def make_request(effort: str = "medium", schema: type[BaseModel] | None = Verdict) -> LLMRequest:
    return LLMRequest(
        model="test-model",
        system="You triage support tickets for acme.example.",
        messages=[{"role": "user", "content": "Printer on floor 3 is offline."}],
        max_tokens=256,
        effort=effort,
        prompt_tag="triage",
        prompt_sha="0" * 64,
        case_key="ACME-1",
        output_schema=schema,
    )


class ProviderContract:
    __test__ = False

    @pytest.fixture
    def provider(self) -> Provider:
        raise NotImplementedError("subclasses must provide a `provider` fixture")

    @pytest.fixture
    def mock(self) -> Any:
        raise NotImplementedError("subclasses must provide a `mock` fixture")

    def test_parse_returns_validated_model(self, provider: Provider, mock: Any) -> None:
        mock.respond_parsed(Verdict(label="hardware", confidence=0.9))
        resp = provider.complete(make_request())
        assert resp.parsed == Verdict(label="hardware", confidence=0.9)

    def test_refusal_raises_llm_refusal(self, provider: Provider, mock: Any) -> None:
        mock.respond_refusal()
        with pytest.raises(LLMRefusal) as info:
            provider.complete(make_request())
        assert info.value.usage is not None and info.value.usage.output_tokens > 0

    def test_rate_limit_is_retryable(self, provider: Provider, mock: Any) -> None:
        mock.respond_rate_limited()
        with pytest.raises(LLMRetryable):
            provider.complete(make_request())

    def test_invalid_output_raises_output_invalid(self, provider: Provider, mock: Any) -> None:
        mock.respond_invalid_json()
        with pytest.raises(LLMOutputInvalid) as info:
            provider.complete(make_request())
        assert info.value.usage is not None and info.value.usage.output_tokens > 0

    def test_usage_mapped(self, provider: Provider, mock: Any) -> None:
        mock.respond_parsed(Verdict(label="hardware", confidence=0.9))
        usage = provider.complete(make_request()).usage
        assert (usage.input_tokens, usage.output_tokens) == (11, 7)

    def test_count_tokens_positive(self, provider: Provider, mock: Any) -> None:
        mock.respond_count_tokens(42)
        assert provider.count_tokens(make_request()) == 42

    @pytest.mark.parametrize("effort", ["low", "medium", "high"])
    def test_effort_is_mapped_or_ignored(self, provider: Provider, mock: Any, effort: str) -> None:
        mock.respond_parsed(Verdict(label="hardware", confidence=0.9))
        assert provider.complete(make_request(effort)).parsed is not None
        sent = mock.sent_effort()  # None when the provider does not map effort
        assert sent is None or sent == effort
