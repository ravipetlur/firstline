"""Doctor's free self-test of the local loop, and the paid live probe (on a scripted provider)."""

from __future__ import annotations

from decimal import Decimal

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


class _LeakyRedactor(Redactor):
    def redact(self, text: str) -> str:
        return text


def test_self_test_catches_leak() -> None:
    problems = self_test(redactor_factory=lambda: _LeakyRedactor("doctor-selftest", b"k"))
    assert any("unredacted" in p for p in problems), problems
    assert SECRET not in "".join(problems)


class _Probe(FakeProvider):
    def __init__(self, calls: tuple[ToolCall, ...], error: Exception | None = None) -> None:
        super().__init__({})
        self.calls = calls
        self.error = error

    def converse(self, req: ConverseRequest) -> ConverseResponse:
        self.converse_requests.append(req)
        if self.error is not None:
            raise self.error
        return ConverseResponse(
            turn=AssistantTurn("", self.calls),
            usage=(ModelUsage(req.model, Usage(10, 5)),),
            stop="tool_use",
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
    assert not live_probe(_Probe(()), PRICING, MODEL).ok
    assert not live_probe(_Probe((ToolCall("c", "ping", {"text": 1}),)), PRICING, MODEL).ok
    failed = live_probe(_Probe((), LLMRetryable("vendor says: sk-secret")), PRICING, MODEL)
    assert not failed.ok and "sk-secret" not in failed.detail and "LLMRetryable" in failed.detail
