from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import BaseModel

from firstline.config import BudgetConfig
from firstline.llm.fake import FakeProvider
from firstline.llm.gateway import LLMGateway
from firstline.llm.ledger import Ledger
from firstline.llm.pricing import Pricing
from firstline.llm.types import (
    BudgetExceeded,
    LLMOutputInvalid,
    LLMRefusal,
    LLMRequest,
    LLMResponse,
    LLMRetryable,
    Usage,
)
from firstline.store import open_db

D = Decimal


def _req(tag: str = "triage@1", case: str = "SUP-3", **kw) -> LLMRequest:  # type: ignore[no-untyped-def]
    base = dict(
        model="claude-opus-5-5",
        system="sys",
        messages=[{"role": "user", "content": "hi"}],
        max_tokens=1000,
        effort="low",
        prompt_tag=tag,
        prompt_sha="sha",
        case_key=case,
    )
    base.update(kw)
    return LLMRequest(**base)  # type: ignore[arg-type]


def _resp(inp: int = 1000, out: int = 500) -> LLMResponse:
    return LLMResponse("ok", None, Usage(inp, out), "end_turn", "claude-opus-5-5")


def _gw(script, budget: BudgetConfig | None = None):  # type: ignore[no-untyped-def]
    conn = open_db(":memory:")
    now = datetime(2026, 12, 1, tzinfo=UTC)
    ledger = Ledger(conn, budget or BudgetConfig(), clock=lambda: now)
    provider = script if hasattr(script, "complete") else FakeProvider(script)
    return LLMGateway(provider, ledger, Pricing.load()), conn, ledger


def _statuses(conn) -> list[str]:  # type: ignore[no-untyped-def]
    return [r["status"] for r in conn.execute("SELECT status FROM ledger ORDER BY id")]


class Flaky:
    name = "flaky"

    def __init__(self, outcomes: list[LLMResponse | BaseException]) -> None:
        self.outcomes = outcomes
        self.calls = 0

    def count_tokens(self, req: LLMRequest) -> int:
        return 100

    def complete(self, req: LLMRequest) -> LLMResponse:
        o = self.outcomes[self.calls]
        self.calls += 1
        if isinstance(o, BaseException):
            raise o
        return o


def test_gateway_settles_actual_cost() -> None:
    gw, conn, ledger = _gw({("triage", "SUP-3"): _resp(1000, 500)})
    out = gw.complete(_req(), run_id="r1", essential=False)
    assert out.text == "ok"
    # 1000*4/1M + 500*20/1M
    assert ledger.spent("run", run_id="r1") == D("0.014")
    assert _statuses(conn) == ["settled"]


def test_gateway_reserves_estimate_before_call() -> None:
    seen: list[Decimal] = []

    class Spy(Flaky):
        def complete(self, req: LLMRequest) -> LLMResponse:
            seen.append(ledger.spent("run", run_id="r1"))
            return _resp()

    spy = Spy([])
    gw, _, ledger = _gw(spy)
    gw.complete(_req(), run_id="r1", essential=False)
    # 100 tokens * 4/1M + 1000 * 20/1M
    assert seen == [D("0.0204")]


def test_gateway_blocks_when_estimate_exceeds_run_cap() -> None:
    gw, conn, _ = _gw({("triage", "SUP-3"): _resp()}, BudgetConfig(per_run_usd=D("0.001")))
    with pytest.raises(BudgetExceeded):
        gw.complete(_req(), run_id="r1", essential=True)
    assert _statuses(conn) == []


def test_gateway_retries_once_on_invalid_output() -> None:
    p = Flaky([LLMOutputInvalid("bad", usage=Usage(1000, 0)), _resp()])
    gw, conn, ledger = _gw(p)
    gw.complete(_req(), run_id="r1", essential=False)
    assert p.calls == 2
    assert _statuses(conn) == ["settled", "settled"]
    assert ledger.spent("run", run_id="r1") == D("0.004") + D("0.014")


def test_gateway_invalid_without_usage_releases_first() -> None:
    p = Flaky([LLMOutputInvalid("bad"), _resp()])
    gw, conn, _ = _gw(p)
    gw.complete(_req(), run_id="r1", essential=False)
    assert _statuses(conn) == ["released", "settled"]


def test_gateway_second_invalid_raises_and_releases() -> None:
    p = Flaky([LLMOutputInvalid("bad"), LLMOutputInvalid("bad2")])
    gw, conn, ledger = _gw(p)
    with pytest.raises(LLMOutputInvalid):
        gw.complete(_req(), run_id="r1", essential=False)
    assert p.calls == 2
    assert _statuses(conn) == ["released", "released"]
    assert ledger.spent("day") == D("0")


@pytest.mark.parametrize("exc", [LLMRefusal("no"), LLMRetryable("later"), RuntimeError("boom")])
def test_gateway_releases_on_provider_error(exc: Exception) -> None:
    gw, conn, ledger = _gw(Flaky([exc]))
    with pytest.raises(type(exc)):
        gw.complete(_req(), run_id="r1", essential=False)
    assert _statuses(conn) == ["released"]
    assert ledger.spent("day") == D("0")


def test_gateway_refusal_with_usage_settles() -> None:
    gw, conn, ledger = _gw(Flaky([LLMRefusal("general_harms", usage=Usage(1000, 0))]))
    with pytest.raises(LLMRefusal):
        gw.complete(_req(), run_id="r1", essential=False)
    assert _statuses(conn) == ["settled"]
    assert ledger.spent("run", run_id="r1") == D("0.004")


def test_fake_provider_missing_key_raises() -> None:
    fp = FakeProvider({})
    with pytest.raises(KeyError, match="triage"):
        fp.complete(_req())


def test_fake_provider_count_tokens() -> None:
    fp = FakeProvider({})
    r = _req()
    assert fp.count_tokens(r) == len('[{"role": "user", "content": "hi"}]') // 3 + len("sys") // 3


class Out(BaseModel):
    label: str


def test_fake_from_yaml(tmp_path: Path) -> None:
    f = tmp_path / "f.yaml"
    f.write_text(
        "- {prompt: triage, case: SUP-3, response: {text: hi, parsed: {label: bug},"
        " usage: {input_tokens: 10, output_tokens: 5}, stop_reason: end_turn}}\n"
        "- {prompt: triage, case: SUP-4, error: refusal}\n"
        "- {prompt: triage, case: SUP-5, error: retryable}\n"
        "- {prompt: triage, case: SUP-6, error: invalid}\n"
        "- {prompt: triage, case: SUP-7, response: {text: x, parsed: {nope: 1}}}\n"
    )
    fp = FakeProvider.from_yaml(f)
    r = fp.complete(_req(output_schema=Out))
    assert r.text == "hi" and r.parsed == Out(label="bug") and r.usage == Usage(10, 5)
    for case, exc in [
        ("SUP-4", LLMRefusal),
        ("SUP-5", LLMRetryable),
        ("SUP-6", LLMOutputInvalid),
        ("SUP-7", LLMOutputInvalid),
    ]:
        with pytest.raises(exc):
            fp.complete(_req(case=case, output_schema=Out))


def test_gateway_releases_on_keyboard_interrupt() -> None:
    gw, conn, _ = _gw(Flaky([KeyboardInterrupt()]))
    with pytest.raises(KeyboardInterrupt):
        gw.complete(_req(), run_id="r1", essential=False)
    assert _statuses(conn) == ["released"]


def test_gateway_releases_when_settle_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    gw, conn, ledger = _gw(Flaky([_resp()]))

    def boom(*a, **k):  # type: ignore[no-untyped-def]
        raise RuntimeError("db locked")

    monkeypatch.setattr(ledger, "settle", boom)
    with pytest.raises(RuntimeError, match="db locked"):
        gw.complete(_req(), run_id="r1", essential=False)
    assert _statuses(conn) == ["released"]
    assert ledger.spent("day") == D("0")


def test_gateway_releases_when_pricing_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    gw, conn, _ = _gw(Flaky([_resp()]))

    def boom(*a, **k):  # type: ignore[no-untyped-def]
        raise RuntimeError("price")

    monkeypatch.setattr(gw._pricing, "cost", boom)
    with pytest.raises(RuntimeError):
        gw.complete(_req(), run_id="r1", essential=False)
    assert _statuses(conn) == ["released"]


def test_request_and_usage_validate_ranges() -> None:
    with pytest.raises(ValueError):
        _req(max_tokens=0)
    with pytest.raises(ValueError):
        Usage(-1, 0)
    with pytest.raises(ValueError):
        Usage(0, 0, cache_write_tokens=-1)


def test_from_yaml_unknown_error_kind(tmp_path: Path) -> None:
    f = tmp_path / "f.yaml"
    f.write_text("- {prompt: triage, case: SUP-3, error: explode}\n")
    with pytest.raises(ValueError, match="explode"):
        FakeProvider.from_yaml(f)


def test_usage_missing_settles_at_estimate() -> None:
    resp = LLMResponse("ok", None, Usage(0, 0), "end_turn", "claude-opus-5-5", usage_missing=True)
    gw, conn, _ = _gw(Flaky([resp]))
    est = gw.estimate(_req())
    assert est > 0
    gw.complete(_req(), run_id="r1", essential=False)
    row = conn.execute("SELECT status, est_usd, actual_usd FROM ledger").fetchone()
    assert row["status"] == "settled"
    assert D(row["actual_usd"]) == est == D(row["est_usd"])


def test_zero_priced_model_runs_and_settles_at_zero() -> None:
    from firstline.config import ModelPrice

    conn = open_db(":memory:")
    ledger = Ledger(conn, BudgetConfig(), clock=lambda: datetime(2026, 12, 1, tzinfo=UTC))
    pricing = Pricing.load({"local-llm": ModelPrice(input=D(0), output=D(0))})
    resp = LLMResponse("ok", None, Usage(500, 200), "end_turn", "local-llm")
    gw = LLMGateway(Flaky([resp]), ledger, pricing)
    out = gw.complete(_req(model="local-llm"), run_id="r1", essential=False)
    assert out.text == "ok"
    row = conn.execute("SELECT status, est_usd, actual_usd FROM ledger").fetchone()
    assert row["status"] == "settled"
    assert D(row["est_usd"]) == 0 and D(row["actual_usd"]) == 0
