"""settle_agent_run: the branches that turn an agent run's report into a settled amount."""

from __future__ import annotations

import sqlite3
from decimal import Decimal
from typing import Any

from firstline.config import BudgetConfig
from firstline.engine.agent_spend import settle_agent_run
from firstline.llm.ledger import Ledger
from firstline.llm.pricing import Pricing
from firstline.ports.agent import AgentRunInfo, ModelSpend
from firstline.store import open_db

D = Decimal
MODEL = "claude-sonnet-5-5"  # input 2.00, output 10.00 per million tokens
RESERVED = D("2")


def _settle(result: AgentRunInfo | None) -> tuple[dict[str, Any], D]:
    conn: sqlite3.Connection = open_db(":memory:")
    ledger = Ledger(conn, BudgetConfig())
    rid = ledger.reserve("run-1", RESERVED, essential=False, per_run_cap=RESERVED)
    out: dict[str, Any] = {}
    settle_agent_run(
        ledger=ledger,
        pricing=Pricing.load(),
        conn=conn,
        rid=rid,
        run_id="run-1",
        lane="investigate",
        reserved=RESERVED,
        result=result,
        default_model=MODEL,
        prompt_tag="investigate@1",
        prompt_sha="0" * 64,
        out=out,
    )
    row = conn.execute("SELECT status, actual_usd FROM ledger WHERE id=?", (rid,)).fetchone()
    assert row["status"] == "settled"
    return out, D(row["actual_usd"])


def test_settle_complete_zero() -> None:
    out, actual = _settle(AgentRunInfo(terminal="completed", spend_complete=True))
    assert actual == 0
    assert out["settled_basis"] == "complete"


def test_settle_complete_priced_includes_estimated_entries() -> None:
    spend = [
        ModelSpend(model=MODEL, input_tokens=100_000, output_tokens=10_000),  # 0.2 + 0.1
        ModelSpend(model=MODEL, input_tokens=50_000, output_tokens=0, estimated=True),  # 0.1
    ]
    out, actual = _settle(
        AgentRunInfo(terminal="error", spend=spend, spend_complete=True, sdk_cost_usd=D("1.9"))
    )
    assert actual == D("0.4")
    assert out["settled_basis"] == "complete"


def test_settle_complete_unpriced_never_below_reservation_or_sdk_cost() -> None:
    """As every unpriced run: the full reservation, or the SDK's cost when that is higher."""
    spend = [ModelSpend(model="mystery-model", input_tokens=10, output_tokens=10)]
    out, actual = _settle(AgentRunInfo(terminal="completed", spend=spend, spend_complete=True))
    assert (out["settled_basis"], actual) == ("unpriced", RESERVED)
    out, actual = _settle(
        AgentRunInfo(terminal="completed", spend=spend, spend_complete=True, sdk_cost_usd=D("3.5"))
    )
    assert (out["settled_basis"], actual) == ("unpriced", D("3.5"))
    out, actual = _settle(
        AgentRunInfo(terminal="completed", spend=spend, spend_complete=True, sdk_cost_usd=D("0.5"))
    )
    assert (out["settled_basis"], actual) == ("unpriced", RESERVED)


def test_settle_sdk_paths_unchanged() -> None:
    priced = [ModelSpend(model=MODEL, input_tokens=100_000, output_tokens=10_000)]
    out, actual = _settle(AgentRunInfo(terminal="completed", spend=priced))
    assert (out["settled_basis"], actual) == ("priced", D("0.3"))
    out, actual = _settle(AgentRunInfo(terminal="aborted", sdk_cost_usd=D("0.37")))
    assert (out["settled_basis"], actual) == ("sdk_cost", D("0.37"))
    out, actual = _settle(AgentRunInfo(terminal="no_output"))
    assert (out["settled_basis"], actual) == ("full_reservation", RESERVED)
    out, actual = _settle(None)
    assert (out["settled_basis"], actual) == ("full_reservation", RESERVED)
    unpriced = [ModelSpend(model="mystery-model", input_tokens=10, output_tokens=10)]
    out, actual = _settle(AgentRunInfo(terminal="completed", spend=unpriced, sdk_cost_usd=D("3.5")))
    assert (out["settled_basis"], actual) == ("unpriced", D("3.5"))
