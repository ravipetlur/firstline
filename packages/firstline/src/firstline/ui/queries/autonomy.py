"""The Autonomy screen: one row per action kind with its mode, evidence and what blocks a move."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Literal

from firstline.autonomy import MODE_CAPS, ActionKind, Mode
from firstline.config import FirstlineConfig
from firstline.eval.agreement import Evidence, bar_mode, gather_evidence, promotion_blocker
from firstline.store.settings import SettingsStore, autonomy_key
from firstline.ui.kinds import kind_description, kind_label

_CHANGE_SQL = (
    "SELECT actor FROM audit WHERE event = 'autonomy.set'"
    " AND json_extract(detail_json, '$.kind') = ? ORDER BY id DESC LIMIT 1"
)


@dataclass(frozen=True)
class AutonomyRow:
    kind: ActionKind
    label: str
    description: str
    configured: Mode
    config_default: Mode
    effective: Mode
    cap: Mode | None
    source: Literal["config", "settings", "invalid"]
    changed_by: str | None
    changed_at: str | None
    evidence: Evidence
    blockers: dict[Mode, str | None]
    below_bar_while_auto: bool


def autonomy_rows(conn: sqlite3.Connection, cfg: FirstlineConfig) -> list[AutonomyRow]:
    """Rows in `ActionKind` order. `configured` is what Writeback reads (settings beat config);
    `effective` also applies the cap and, for `draft_pr`, the bar (`auto` below it acts as
    `suggest`), not the kill switch (the page shows that separately)."""
    settings = SettingsStore(conn)
    evidence = gather_evidence(conn, cfg.promotion.bars)
    rows: list[AutonomyRow] = []
    for kind in ActionKind:
        default = cfg.autonomy[kind]
        configured = settings.autonomy_mode(kind, default)
        source: Literal["config", "settings", "invalid"] = "config"
        try:
            if settings.autonomy_override(kind) is not None:
                source = "settings"
        except (ValueError, sqlite3.Error):
            source = "invalid"
        changed_by, changed_at = _changed(conn, kind) if source != "config" else (None, None)
        cap = MODE_CAPS.get(kind)
        ev = evidence[kind]
        rows.append(
            AutonomyRow(
                kind=kind,
                label=kind_label(kind),
                description=kind_description(kind),
                configured=configured,
                config_default=default,
                effective=bar_mode(
                    kind, min(configured, cap) if cap is not None else configured, ev
                ),
                cap=cap,
                source=source,
                changed_by=changed_by,
                changed_at=changed_at,
                evidence=ev,
                blockers={mode: promotion_blocker(kind, mode, ev) for mode in Mode},
                below_bar_while_auto=configured == Mode.AUTO and not ev.clears_bar,
            )
        )
    return rows


def _changed(conn: sqlite3.Connection, kind: ActionKind) -> tuple[str | None, str | None]:
    """Who changed this kind's setting last, and when (the settings row's `updated_at`)."""
    try:
        at = conn.execute(
            "SELECT updated_at FROM settings WHERE key = ?", (autonomy_key(kind),)
        ).fetchone()
        who = conn.execute(_CHANGE_SQL, (kind.value,)).fetchone()
    except sqlite3.Error:
        return None, None
    actor = None if who is None else str(who["actor"]).removeprefix("ui:")
    return actor, None if at is None else str(at["updated_at"])
