"""The local loop's spend meter: the soft stop, the hard ceiling and estimated charges."""

from __future__ import annotations

from decimal import Decimal

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from firstline.agents.local.spend import (
    MIN_OUTPUT_TOKENS,
    TURN_MAX_TOKENS,
    SpendMeter,
    worst_case_input,
)
from firstline.config import ModelPrice
from firstline.llm.converse import ModelUsage
from firstline.llm.pricing import Pricing
from firstline.llm.types import UnknownModelError, Usage
from firstline.ports.agent import ModelSpend

MODEL = "test-model"
# Per million tokens: the dearer input rate is cache_write (2).
PRICING = Pricing(
    {
        MODEL: ModelPrice(
            input=Decimal(1), output=Decimal(10), cache_read=Decimal("0.1"), cache_write=Decimal(2)
        )
    }
)


def meter(soft: str = "1", hard: str = "1", pricing: Pricing = PRICING) -> SpendMeter:
    return SpendMeter(pricing, MODEL, soft_cap=Decimal(soft), hard_cap=Decimal(hard))


def priced(pricing: Pricing, spend: list[ModelSpend]) -> Decimal:
    """What the job settles at: pricing.toml over every entry, estimated ones included."""
    return sum(
        (
            pricing.cost(
                s.model,
                Usage(s.input_tokens, s.output_tokens, s.cache_read_tokens, s.cache_write_tokens),
            )
            for s in spend
        ),
        Decimal(0),
    )


def test_unpriced_lane_model_refused() -> None:
    with pytest.raises(UnknownModelError):
        SpendMeter(PRICING, "nope", soft_cap=Decimal(1), hard_cap=Decimal(1))


def test_meter_soft_stop() -> None:
    m = meter(soft="0.001", hard="1")
    assert not m.soft_stop()  # never before the first call
    m.record([ModelUsage(MODEL, Usage(100, 30))])  # 0.0004
    assert m.spent == Decimal("0.0004")
    assert not m.soft_stop()  # 0.0004 + 0.0004 <= 0.001
    m.record([ModelUsage(MODEL, Usage(100, 30))])
    assert m.soft_stop()  # 0.0008 + 0.0004 > 0.001
    exact = meter(soft="0.0008", hard="1")
    exact.record([ModelUsage(MODEL, Usage(100, 30))])
    assert not exact.soft_stop()  # reaching the cap is not passing it


def test_max_tokens_shrinks_then_zero() -> None:
    assert meter(hard="100").max_tokens_for(1000) == TURN_MAX_TOKENS
    m = meter(hard="0.1")
    # 1000 input tokens at the dearer input rate (2) leave 0.098: 9800 output tokens at 10.
    assert m.max_tokens_for(1000) == 9800
    m.record([ModelUsage(MODEL, Usage(0, 5000))])  # 0.05
    assert m.max_tokens_for(1000) == 4800
    m.record([ModelUsage(MODEL, Usage(0, 2800))])  # 0.078 spent
    assert m.max_tokens_for(1000) == MIN_OUTPUT_TOKENS
    m.record([ModelUsage(MODEL, Usage(1, 0))])  # one token more
    assert m.max_tokens_for(1000) == 0
    assert meter(hard="0.001").max_tokens_for(10_000) == 0  # the input alone passes the cap


def test_estimate_input_under_higher_rate() -> None:
    pricing = Pricing(
        {
            "write-dear": ModelPrice(
                input=Decimal(4),
                output=Decimal(20),
                cache_read=Decimal("0.2"),
                cache_write=Decimal(5),
            ),
            "input-dear": ModelPrice(
                input=Decimal(5),
                output=Decimal(30),
                cache_read=Decimal("0.5"),
                cache_write=Decimal(0),
            ),
        }
    )
    a = SpendMeter(pricing, "write-dear", soft_cap=Decimal(1), hard_cap=Decimal(1))
    a.charge_estimate(1000, 2000)
    assert a.spend() == [
        ModelSpend(
            model="write-dear",
            input_tokens=0,
            output_tokens=2000,
            cache_write_tokens=1000,
            estimated=True,
        )
    ]
    assert a.spent == Decimal("0.045") == priced(pricing, a.spend())
    b = SpendMeter(pricing, "input-dear", soft_cap=Decimal(1), hard_cap=Decimal(1))
    b.charge_estimate(1000, 2000)
    assert b.spend() == [
        ModelSpend(model="input-dear", input_tokens=1000, output_tokens=2000, estimated=True)
    ]
    assert b.spent == Decimal("0.065") == priced(pricing, b.spend())
    # The estimate is exactly the worst case the hard check allowed.
    c = SpendMeter(pricing, "write-dear", soft_cap=Decimal(1), hard_cap=Decimal("0.045"))
    assert c.max_tokens_for(1000) == 2000
    c.charge_estimate(1000, c.max_tokens_for(1000))
    assert c.spent == Decimal("0.045")


def test_record_raises_for_unpriced_serving_model_after_priced_entries() -> None:
    m = meter()
    with pytest.raises(UnknownModelError):
        m.record(
            [ModelUsage(MODEL, Usage(1000, 100)), ModelUsage("fallback-unpriced", Usage(500, 50))]
        )
    assert m.spent == Decimal("0.002")
    assert [(s.model, s.input_tokens, s.estimated) for s in m.spend()] == [
        (MODEL, 1000, False),
        ("fallback-unpriced", 500, False),
    ]


def test_spend_one_entry_per_model_plus_estimates() -> None:
    m = meter()
    m.record([ModelUsage(MODEL, Usage(10, 1, 2, 3))])
    m.charge_estimate(5, 6)
    m.record([ModelUsage(MODEL, Usage(1, 1, 1, 1))])
    m.charge_estimate(5, 6)
    assert m.spend() == [
        ModelSpend(
            model=MODEL, input_tokens=11, output_tokens=2, cache_read_tokens=3, cache_write_tokens=4
        ),
        ModelSpend(
            model=MODEL, input_tokens=0, output_tokens=12, cache_write_tokens=10, estimated=True
        ),
    ]
    assert m.spent == priced(PRICING, m.spend())


def test_worst_case_input_counts_utf8_bytes() -> None:
    assert worst_case_input(10, []) == 10
    assert worst_case_input(10, ["abc", "é", "日本"]) == 10 + 3 + 2 + 6


_PRICE = st.decimals(min_value=0, max_value=100, places=3)


@settings(max_examples=300, deadline=None)
@given(st.data())
def test_hard_cap_never_passed(data: st.DataObject) -> None:
    """For random prices, result sizes and usages within the vendor's own bounds (each call's
    input tokens of every kind within the meter's worst-case input for it, output within its
    max_tokens), priced spend plus estimated charges never pass the hard cap, and the job prices
    the meter's entries exactly as the meter did."""
    rates = ModelPrice(
        input=data.draw(_PRICE),
        output=data.draw(_PRICE),
        cache_read=data.draw(_PRICE),
        cache_write=data.draw(_PRICE),
    )
    pricing = Pricing({MODEL: rates})
    hard = data.draw(st.decimals(min_value="0.001", max_value="5", places=4))
    m = SpendMeter(pricing, MODEL, soft_cap=hard, hard_cap=hard)
    base = data.draw(st.integers(0, 60_000))  # system prompt, tool schemas, first message
    added: list[str] = []
    for _ in range(data.draw(st.integers(1, 25))):
        worst = worst_case_input(base, added)
        max_tokens = m.max_tokens_for(worst)
        if max_tokens == 0:
            break
        assert MIN_OUTPUT_TOKENS <= max_tokens <= TURN_MAX_TOKENS
        outcome = data.draw(st.sampled_from(["answered", "failed", "usage_missing"]))
        if outcome == "failed":  # a maybe-billed failure: charged, nothing added
            m.charge_estimate(worst, max_tokens)
        elif outcome == "usage_missing":
            m.charge_estimate(worst, max_tokens)
            base = worst + max_tokens
        else:
            inp = data.draw(st.integers(0, worst))
            cache_read = data.draw(st.integers(0, worst - inp))
            cache_write = data.draw(st.integers(0, worst - inp - cache_read))
            out = data.draw(st.integers(0, max_tokens))
            m.record([ModelUsage(MODEL, Usage(inp, out, cache_read, cache_write))])
            base = inp + cache_read + cache_write + out
        if outcome != "failed":
            added = data.draw(st.lists(st.text(max_size=300), max_size=4))
        assert m.spent <= hard
        assert priced(pricing, m.spend()) == m.spent
