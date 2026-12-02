"""The Spend screen: today and the month against the caps, and spend by day, lane and model.

Every amount goes through `row_spend` (settled: actual, reserved: estimate, released: nothing),
the rule the status strip uses. Days are UTC days, as in the strip.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from firstline.config import BudgetConfig
from firstline.store.db import iso
from firstline.ui.queries._util import as_text, row_spend
from firstline.ui.queries.status import spend_between

_LINES_SQL = (
    "SELECT l.status, l.est_usd, l.actual_usd, l.model, l.created_at,"
    " l.input_tokens, l.output_tokens, r.lane"
    " FROM ledger l LEFT JOIN runs r ON r.run_id = l.run_id"
    " WHERE l.status IN ('reserved', 'settled') AND l.created_at >= ? AND l.created_at < ?"
)


@dataclass(frozen=True)
class SpendLine:
    name: str
    calls: int
    input_tokens: int
    output_tokens: int
    usd: Decimal


@dataclass(frozen=True)
class SpendReport:
    today: Decimal
    month: Decimal
    per_run: Decimal
    per_day: Decimal
    per_month: Decimal
    mode: str
    open_reservations: int
    by_day: list[SpendLine]
    by_lane: list[SpendLine]
    by_model: list[SpendLine]

    @property
    def day_ratio(self) -> float:
        return _ratio(self.today, self.per_day)

    @property
    def month_ratio(self) -> float:
        return _ratio(self.month, self.per_month)

    @property
    def max_day_usd(self) -> Decimal:
        return max((line.usd for line in self.by_day), default=Decimal(0))


def _ratio(spent: Decimal, cap: Decimal) -> float:
    """Spend as a fraction of its cap (can exceed 1)."""
    return float(spent / cap) if cap > 0 else 0.0


def spend_report(
    conn: sqlite3.Connection, budget: BudgetConfig, now: datetime, *, days: int = 30
) -> SpendReport:
    """Spend today and month to date, plus the last `days` UTC days grouped three ways."""
    day = now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    tomorrow = day + timedelta(days=1)
    window_lo = day - timedelta(days=days - 1)
    acc: dict[str, dict[str, _Sum]] = {"day": {}, "lane": {}, "model": {}}
    for row in conn.execute(_LINES_SQL, (iso(window_lo), iso(tomorrow))):
        usd = row_spend(row["status"], row["est_usd"], row["actual_usd"])
        keys = {
            "day": as_text(row["created_at"])[:10],
            "lane": as_text(row["lane"]) or "unknown",
            "model": as_text(row["model"]) or "unknown",
        }
        for group, name in keys.items():
            acc[group].setdefault(name, _Sum()).add(row, usd)
    reserved = conn.execute("SELECT COUNT(*) FROM ledger WHERE status = 'reserved'").fetchone()
    return SpendReport(
        today=spend_between(conn, iso(day), iso(tomorrow)),
        month=spend_between(conn, iso(day.replace(day=1)), iso(tomorrow)),
        per_run=budget.per_run_usd,
        per_day=budget.per_day_usd,
        per_month=budget.per_month_usd,
        mode=budget.mode,
        open_reservations=int(reserved[0]) if reserved is not None else 0,
        by_day=_lines(acc["day"], newest_first=True),
        by_lane=_lines(acc["lane"]),
        by_model=_lines(acc["model"]),
    )


class _Sum:
    def __init__(self) -> None:
        self.calls = 0
        self.input_tokens = 0
        self.output_tokens = 0
        self.usd = Decimal(0)

    def add(self, row: sqlite3.Row, usd: Decimal) -> None:
        self.calls += 1
        self.input_tokens += int(row["input_tokens"] or 0)
        self.output_tokens += int(row["output_tokens"] or 0)
        self.usd += usd


def _lines(groups: dict[str, _Sum], *, newest_first: bool = False) -> list[SpendLine]:
    lines = [
        SpendLine(n, s.calls, s.input_tokens, s.output_tokens, s.usd) for n, s in groups.items()
    ]
    if newest_first:
        return sorted(lines, key=lambda line: line.name, reverse=True)
    return sorted(lines, key=lambda line: (-line.usd, line.name))
