"""Budget ledger: reserve before a model call, settle after, release on failure.

Spend = sum(settled actual_usd) + sum(open reservations' est_usd); released rows count zero.

Caps: per_run always blocks. It is `budget.per_run_usd` unless the caller passes a stage's own
`per_run_cap` (the investigate stage reserves against `lanes.investigate.max_usd_per_run`).
Day and month caps: `alert` mode only audits. `enforce` mode blocks non-essential calls at the
cap; essential calls continue past the day cap (audited alert) but are blocked once the day
would exceed 2 x per_day_usd or the month per_month_usd.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Collection
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Literal

from firstline.clock import utcnow
from firstline.config import BudgetConfig
from firstline.llm.types import BudgetExceeded, Usage
from firstline.store.audit import audit
from firstline.store.db import iso, transaction

Scope = Literal["run", "day", "month"]

_SPEND_SQL = "SELECT status, est_usd, actual_usd FROM ledger WHERE status IN ('reserved','settled')"


class Ledger:
    def __init__(
        self,
        conn: sqlite3.Connection,
        budget: BudgetConfig,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self._conn = conn
        self._budget = budget
        self._clock = clock

    def _window(self, scope: Literal["day", "month"]) -> tuple[str, str]:
        now = self._clock().astimezone(UTC)
        if scope == "day":
            start = now.replace(hour=0, minute=0, second=0, microsecond=0)
            end = start + timedelta(days=1)
        else:
            start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
            end = (start + timedelta(days=32)).replace(day=1)
        return iso(start), iso(end)

    def spent(self, scope: Scope, run_id: str | None = None) -> Decimal:
        if scope == "run":
            if run_id is None:
                raise ValueError("spent('run') needs run_id")
            rows = self._conn.execute(_SPEND_SQL + " AND run_id = ?", (run_id,)).fetchall()
        else:
            lo, hi = self._window(scope)
            rows = self._conn.execute(
                _SPEND_SQL + " AND created_at >= ? AND created_at < ?", (lo, hi)
            ).fetchall()
        return sum(
            (Decimal(r["actual_usd"] if r["status"] == "settled" else r["est_usd"]) for r in rows),
            Decimal(0),
        )

    def runs_reserved(
        self,
        *,
        lane: str,
        scope: Literal["day", "month"] = "day",
        include_released: bool = True,
        except_run_reasons: Collection[str] = (),
    ) -> int:
        """Distinct runs of `lane` with a ledger row created in the window, whatever became of
        it (reserved, settled or released): every run that reached a reservation counts.
        `include_released=False` counts only settled and open reservations: a run that was
        deferred and released its reservation (nothing spent) uses no slot.
        `except_run_reasons` leaves out only a released reservation (nothing spent) of a run
        whose stored output carries one of those `reason`s exactly (it ended for that cause
        and is tried again); the same reason with a spend or an open reservation still counts."""
        lo, hi = self._window(scope)
        reasons = list(dict.fromkeys(except_run_reasons))
        row = self._conn.execute(
            "SELECT COUNT(DISTINCT l.run_id) AS n FROM ledger l JOIN runs r ON r.run_id = l.run_id"
            " WHERE r.lane = ? AND l.created_at >= ? AND l.created_at < ?"
            + ("" if include_released else " AND l.status != 'released'")
            + (
                " AND NOT (l.status = 'released'"
                " AND COALESCE(json_extract(r.output_json, '$.reason'), '')"
                f" IN ({', '.join('?' * len(reasons))}))"
                if reasons
                else ""
            ),
            (lane, lo, hi, *reasons),
        ).fetchone()
        return int(row["n"])

    def reserve(
        self,
        run_id: str,
        est_usd: Decimal,
        *,
        essential: bool,
        per_run_cap: Decimal | None = None,
    ) -> int:
        """Reserve `est_usd` for `run_id`. `per_run_cap` replaces `budget.per_run_usd` for this
        run (a stage's own cap); day and month caps apply unchanged."""
        # Zero is allowed: a self-hosted model may be priced 0/0.
        if not est_usd.is_finite() or est_usd < 0:
            raise ValueError(f"estimate must be a finite amount >= 0, got {est_usd}")
        if per_run_cap is not None and (not per_run_cap.is_finite() or per_run_cap < 0):
            raise ValueError(f"per-run cap must be a finite amount >= 0, got {per_run_cap}")
        run_cap = self._budget.per_run_usd if per_run_cap is None else per_run_cap
        with transaction(self._conn):
            run_total = self.spent("run", run_id) + est_usd
            if run_total > run_cap:
                raise BudgetExceeded("run", f"run {run_id} would spend {run_total} of {run_cap}")
            # Hard ceilings for essential calls in enforce mode: they keep running past the
            # day cap (with an alert) but never past 2x the day cap or past the month cap.
            hard: dict[Literal["day", "month"], Decimal] = {
                "day": 2 * self._budget.per_day_usd,
                "month": self._budget.per_month_usd,
            }
            caps: list[tuple[Literal["day", "month"], Decimal]] = [
                ("day", self._budget.per_day_usd),
                ("month", self._budget.per_month_usd),
            ]
            for scope, cap in caps:
                total = self.spent(scope) + est_usd
                if total <= cap:
                    continue
                if self._budget.mode == "enforce":
                    if not essential:
                        raise BudgetExceeded(scope, f"{scope} would spend {total} of {cap}")
                    if total > hard[scope]:
                        raise BudgetExceeded(
                            scope,
                            f"{scope} would spend {total}, past the essential ceiling"
                            f" {hard[scope]}",
                        )
                audit(
                    self._conn,
                    actor="llm",
                    event="budget.alert",
                    detail={
                        "scope": scope,
                        "cap": str(cap),
                        "would_spend": str(total),
                        "run_id": run_id,
                        "essential": essential,
                        "mode": self._budget.mode,
                    },
                    clock=self._clock,
                )
            cur = self._conn.execute(
                "INSERT INTO ledger (run_id, essential, status, est_usd, created_at)"
                " VALUES (?, ?, 'reserved', ?, ?)",
                (run_id, int(essential), str(est_usd), iso(self._clock())),
            )
            assert cur.lastrowid is not None
            return cur.lastrowid

    def settle(
        self,
        reservation_id: int,
        actual_usd: Decimal,
        *,
        model: str,
        prompt_tag: str,
        prompt_sha: str,
        usage: Usage,
        fallback: str | None = None,
    ) -> None:
        if not actual_usd.is_finite() or actual_usd < 0:
            raise ValueError(f"actual cost must be >= 0, got {actual_usd}")
        with transaction(self._conn):
            cur = self._conn.execute(
                "UPDATE ledger SET status='settled', actual_usd=?, model=?, prompt_tag=?,"
                " prompt_sha=?, input_tokens=?, output_tokens=?, cache_read_tokens=?,"
                " cache_write_tokens=?, fallback=?, settled_at=?"
                " WHERE id=? AND status='reserved'",
                (
                    str(actual_usd),
                    model,
                    prompt_tag,
                    prompt_sha,
                    usage.input_tokens,
                    usage.output_tokens,
                    usage.cache_read_tokens,
                    usage.cache_write_tokens,
                    fallback,
                    iso(self._clock()),
                    reservation_id,
                ),
            )
            if cur.rowcount != 1:
                raise ValueError(f"reservation {reservation_id} is not open")

    def release(self, reservation_id: int) -> None:
        with transaction(self._conn):
            cur = self._conn.execute(
                "UPDATE ledger SET status='released', settled_at=?"
                " WHERE id=? AND status='reserved'",
                (iso(self._clock()), reservation_id),
            )
            if cur.rowcount != 1:
                raise ValueError(f"reservation {reservation_id} is not open")

    def release_stale(self, older_than: timedelta) -> int:
        """Release reservations left open by a crash between reserve and settle."""
        now = self._clock()
        with transaction(self._conn):
            cur = self._conn.execute(
                "UPDATE ledger SET status='released', settled_at=?"
                " WHERE status='reserved' AND created_at < ?",
                (iso(now), iso(now - older_than)),
            )
            if cur.rowcount:
                audit(
                    self._conn,
                    actor="llm",
                    event="budget.release_stale",
                    detail={"released": cur.rowcount, "older_than_s": older_than.total_seconds()},
                    clock=self._clock,
                )
            return cur.rowcount
