"""Doctor's free self-test of the local loop, and the paid live probe (on a scripted provider)."""

from __future__ import annotations

from decimal import Decimal
from typing import Literal

from firstline.agents.local.selftest import SECRET, live_probe, self_test
from firstline.config import ModelPrice
from firstline.llm.converse import (
    AssistantTurn,
    ConverseRequest,
    ConverseResponse,
    ModelUsage,
    ToolCall,
)
from firstline.llm.fake import FakeProvider
from firstline.llm.pricing import Pricing
from firstline.llm.types import LLMRetryable, Usage
from firstline.safety.redact import Redactor

MODEL = "test-model"
PRICING = Pricing({MODEL: ModelPrice(input=Decimal(1_000_000), output=Decimal(2_000_000))})


def test_self_test_passes() -> None:
    assert self_test() == []


class _ToolOutputLeak(Redactor):
    """Redacts everything but the planted file's text, which only a tool result carries."""

    def redact(self, text: str) -> str:
        return text if "AWS_KEY = " in text else super().redact(text)


def test_self_test_catches_a_leak_through_tool_output() -> None:
    """The ticket text is redacted, so the secret can reach the model only through the Read
    result: the self-test must catch a break in the tool-output path alone."""
    problems = self_test(redactor_factory=lambda: _ToolOutputLeak("doctor-selftest", b"k"))
    assert any("unredacted" in p for p in problems), problems
    assert SECRET not in "".join(problems)


class _WrongPlaceholder(Redactor):
    """Hides the secret in the planted file behind something that is not its placeholder."""

    def redact(self, text: str) -> str:
        if "AWS_KEY = " in text:
            return super().redact(text.replace(SECRET, "<not-the-placeholder>"))
        return super().redact(text)


def test_self_test_wants_the_redactors_own_placeholder() -> None:
    problems = self_test(redactor_factory=lambda: _WrongPlaceholder("doctor-selftest", b"k"))
    assert problems == ["the planted file's content was not shown to the model"]


class _Probe(FakeProvider):
    def __init__(
        self,
        calls: tuple[ToolCall, ...],
        error: Exception | None = None,
        *,
        served: str | None = None,
        usage_missing: bool = False,
        stop: Literal["tool_use", "end_turn", "max_tokens", "other"] = "tool_use",
    ) -> None:
        super().__init__({})
        self.calls = calls
        self.error = error
        self.served = served
        self.usage_missing = usage_missing
        self.stop = stop

    def converse(self, req: ConverseRequest) -> ConverseResponse:
        self.converse_requests.append(req)
        if self.error is not None:
            raise self.error
        return ConverseResponse(
            turn=AssistantTurn("", self.calls),
            usage=(ModelUsage(self.served or req.model, Usage(10, 5)),),
            stop=self.stop,
            usage_missing=self.usage_missing,
        )


def test_live_probe_ok_prices_the_call() -> None:
    provider = _Probe((ToolCall("c1", "ping", {"text": "ok"}),))
    probe = live_probe(provider, PRICING, MODEL, effort="medium")
    assert probe.ok and (probe.input_tokens, probe.output_tokens) == (10, 5)
    assert probe.cost_usd == Decimal(20)
    (req,) = provider.converse_requests
    assert req.max_tokens == 1024 and req.effort == "medium"
    assert [t.name for t in req.tools] == ["ping"]


def test_live_probe_bad_call_and_error() -> None:
    assert not live_probe(_Probe(()), PRICING, MODEL, effort="low").ok
    bad = (ToolCall("c", "ping", {"text": 1}),)
    assert not live_probe(_Probe(bad), PRICING, MODEL, effort="low").ok
    error = LLMRetryable("vendor says: sk-secret")
    failed = live_probe(_Probe((), error), PRICING, MODEL, effort="low")
    assert not failed.ok and "sk-secret" not in failed.detail and "LLMRetryable" in failed.detail


def test_live_probe_fails_when_a_serving_model_is_unpriced() -> None:
    ping = (ToolCall("c1", "ping", {"text": "ok"}),)
    probe = live_probe(_Probe(ping, served="gpt-5-2025-08-07"), PRICING, MODEL, effort="low")
    assert not probe.ok
    assert probe.detail == "a model that served the call has no price"


def test_live_probe_reports_missing_usage_not_zeros() -> None:
    """No usage: the tokens and cost are unknown, but the call still says whether tool calling
    works."""
    ping = (ToolCall("c1", "ping", {"text": "ok"}),)
    probe = live_probe(_Probe(ping, usage_missing=True), PRICING, MODEL, effort="low")
    assert probe.ok and probe.usage_missing and probe.detail == "valid tool call"
    assert (probe.input_tokens, probe.output_tokens, probe.cost_usd) == (0, 0, Decimal(0))
    bad = live_probe(_Probe((), usage_missing=True), PRICING, MODEL, effort="low")
    assert not bad.ok and bad.usage_missing


def test_live_probe_names_the_stop_when_no_valid_call_came_back() -> None:
    """A call cut off at the token limit reads differently from a model that did not call."""
    cut = live_probe(_Probe((), stop="max_tokens"), PRICING, MODEL, effort="low")
    assert not cut.ok and cut.detail == "no valid ping call came back (stop: max_tokens)"
    ended = live_probe(_Probe((), stop="end_turn"), PRICING, MODEL, effort="low")
    assert ended.detail == "no valid ping call came back (stop: end_turn)"
    assert (ended.input_tokens, ended.output_tokens) == (10, 5)  # paid for all the same
