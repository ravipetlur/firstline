"""The status strip: effective modes, spend today, queue and review depth, intake, kill switch."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Literal

from firstline.autonomy import ActionKind, Mode, effective_mode
from firstline.config import FirstlineConfig
from firstline.eval.agreement import bar_mode, gather_evidence
from firstline.store.db import iso
from firstline.store.settings import KILL_SWITCH_KEY, SettingsStore
from firstline.ui.queries._util import pending_count, row_spend

KillSource = Literal["config", "settings", "unreadable"]
UI_ACTOR_PREFIX = "ui:"

# The same rule as `Ledger.spent`: settled rows count what they cost, open reservations count
# their estimate, released reservations count nothing.
_SPEND_SQL = (
    "SELECT status, est_usd, actual_usd FROM ledger"
    " WHERE status IN ('reserved', 'settled') AND created_at >= ? AND created_at < ?"
)
_KILL_ACTOR_SQL = (
    "SELECT actor FROM audit WHERE event = 'settings.set'"
    " AND json_extract(detail_json, '$.key') = ? AND json_extract(detail_json, '$.value') = 'on'"
    " ORDER BY id DESC LIMIT 1"
)


@dataclass(frozen=True)
class KillState:
    on: bool
    source: KillSource | None
    at: str | None
    by: str | None


@dataclass(frozen=True)
class ModeRow:
    kind: ActionKind
    configured: Mode
    effective: Mode
    overridden: bool


@dataclass(frozen=True)
class StatusStrip:
    modes: list[ModeRow]
    spend_today: Decimal
    cap_today: Decimal
    queue_depth: int
    review_depth: int
    last_intake: str | None
    kill: KillState

    @property
    def spend_ratio(self) -> float:
        """Spend today as a fraction of the day cap (can exceed 1)."""
        return float(self.spend_today / self.cap_today) if self.cap_today > 0 else 0.0


def read_status(conn: sqlite3.Connection, cfg: FirstlineConfig, now: datetime) -> StatusStrip:
    kill = read_kill(conn, cfg)
    day = now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    return StatusStrip(
        modes=_modes(conn, cfg, kill_on=kill.on),
        spend_today=spend_between(conn, iso(day), iso(day + timedelta(days=1))),
        cap_today=cfg.llm.budget.per_day_usd,
        queue_depth=_count(conn, "SELECT COUNT(*) FROM jobs WHERE state IN ('queued', 'leased')"),
        review_depth=_review_depth(conn),
        last_intake=_last_intake(conn),
        kill=kill,
    )


def read_kill(conn: sqlite3.Connection, cfg: FirstlineConfig) -> KillState:
    """Where the kill switch stands. The config switch wins; unreadable settings read as on."""
    if cfg.safety.kill_switch:
        return KillState(on=True, source="config", at=None, by=None)
    try:
        row = conn.execute(
            "SELECT updated_at FROM settings WHERE key = ?", (KILL_SWITCH_KEY,)
        ).fetchone()
    except sqlite3.Error:
        return KillState(on=True, source="unreadable", at=None, by=None)
    # SettingsStore decides on/off (and fails closed); this only adds who and when.
    if not SettingsStore(conn).kill_switch():
        return KillState(on=False, source=None, at=None, by=None)
    if row is None:  # on without a row: the store raised while reading it
        return KillState(on=True, source="unreadable", at=None, by=None)
    return KillState(on=True, source="settings", at=str(row["updated_at"]), by=_kill_actor(conn))


def spend_between(conn: sqlite3.Connection, lo_iso: str, hi_iso: str) -> Decimal:
    """Ledger spend with `lo <= created_at < hi`: settled `actual_usd` plus reserved `est_usd`."""
    total = Decimal(0)
    for row in conn.execute(_SPEND_SQL, (lo_iso, hi_iso)):
        total += row_spend(row["status"], row["est_usd"], row["actual_usd"])
    return total


def _modes(conn: sqlite3.Connection, cfg: FirstlineConfig, *, kill_on: bool) -> list[ModeRow]:
    settings = SettingsStore(conn)
    rows: list[ModeRow] = []
    for kind in ActionKind:
        configured = settings.autonomy_mode(kind, cfg.autonomy[kind])
        effective = effective_mode(kind, configured, kill_switch=kill_on)
        if kind is ActionKind.DRAFT_PR and effective is Mode.AUTO:
            # As Writeback acts: `auto` below the agreement bar is `suggest`.
            effective = bar_mode(kind, effective, gather_evidence(conn, cfg.promotion.bars)[kind])
        rows.append(
            ModeRow(
                kind=kind,
                configured=configured,
                effective=effective,
                overridden=_overridden(settings, kind),
            )
        )
    return rows


def _overridden(settings: SettingsStore, kind: ActionKind) -> bool:
    try:
        return settings.autonomy_override(kind) is not None
    except ValueError:  # a value is set, it just is not a mode
        return True
    except sqlite3.Error:
        return False


def _kill_actor(conn: sqlite3.Connection) -> str | None:
    try:
        row = conn.execute(_KILL_ACTOR_SQL, (KILL_SWITCH_KEY,)).fetchone()
    except sqlite3.Error:
        return None
    if row is None:
        return None
    actor = str(row["actor"])
    return actor.removeprefix(UI_ACTOR_PREFIX)


def _review_depth(conn: sqlite3.Connection) -> int:
    """The inbox's own pending count: one rule for the strip and the queue."""
    return pending_count(conn)


def _last_intake(conn: sqlite3.Connection) -> str | None:
    """When an intake cursor last moved (cursors are settings `intake.cursor.<source>`)."""
    try:
        row = conn.execute(
            "SELECT MAX(updated_at) FROM settings WHERE key LIKE 'intake.cursor.%'"
        ).fetchone()
    except sqlite3.Error:  # unreadable settings already show as a stopped kill switch
        return None
    return None if row is None or row[0] is None else str(row[0])


def _count(conn: sqlite3.Connection, sql: str, params: tuple[str, ...] = ()) -> int:
    row = conn.execute(sql, params).fetchone()
    return int(row[0]) if row is not None else 0
