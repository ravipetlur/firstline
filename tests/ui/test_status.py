"""The status strip query: modes, spend, queue and review depth, last intake, kill state."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from firstline.autonomy import ActionKind, Mode
from firstline.clock import utcnow
from firstline.config import FirstlineConfig
from firstline.store.db import iso
from firstline.store.reviews import ReviewStore
from firstline.store.settings import SettingsStore
from firstline.ui.db import connect
from firstline.ui.queries.inbox import pending_count
from firstline.ui.queries.status import KillState, read_kill, read_status, spend_between

AT = datetime(2026, 12, 2, 14, 2, tzinfo=UTC)


def _config_kill(cfg: FirstlineConfig) -> FirstlineConfig:
    return cfg.model_copy(update={"safety": cfg.safety.model_copy(update={"kill_switch": True})})


def test_status_on_replay_db(db: Path, cfg: FirstlineConfig) -> None:
    conn = connect(db)
    status = read_status(conn, cfg, utcnow())
    assert [row.kind for row in status.modes] == list(ActionKind)
    for row in status.modes:
        assert row.configured == Mode.SHADOW
        assert row.effective == Mode.SHADOW
        assert not row.overridden
    shadowed = int(
        conn.execute("SELECT COUNT(*) AS n FROM outbox WHERE outcome='shadowed'").fetchone()["n"]
    )
    assert shadowed > 0
    assert status.review_depth == shadowed
    assert status.queue_depth == 0
    settled = sum(
        (
            Decimal(r["actual_usd"])
            for r in conn.execute("SELECT actual_usd FROM ledger WHERE status='settled'")
        ),
        Decimal(0),
    )
    assert settled > 0
    assert status.spend_today == settled
    assert status.cap_today == cfg.llm.budget.per_day_usd
    assert status.last_intake is not None
    assert status.kill == KillState(on=False, source=None, at=None, by=None)

    first = int(conn.execute("SELECT MIN(id) AS i FROM outbox").fetchone()["i"])
    ReviewStore(conn).add(first, "useful", reviewer="sam")
    assert read_status(conn, cfg, utcnow()).review_depth == shadowed - 1
    conn.close()


def test_status_on_empty_db(empty_db: Path, cfg: FirstlineConfig) -> None:
    conn = connect(empty_db)
    status = read_status(conn, cfg, AT)
    assert status.spend_today == Decimal(0)
    assert status.queue_depth == 0 and status.review_depth == 0
    assert status.last_intake is None
    assert not status.kill.on
    assert status.spend_ratio == 0.0
    conn.close()


def test_queue_depth_and_last_intake(empty_db: Path, cfg: FirstlineConfig) -> None:
    conn = connect(empty_db)
    for i, state in enumerate(["queued", "leased", "done", "dead", "queued"]):
        conn.execute(
            "INSERT INTO jobs (source, key, revision, state, created_at) VALUES (?, ?, ?, ?, ?)",
            ("fake", f"SUP-{i}", "r1", state, iso(AT)),
        )
    store = SettingsStore(conn, clock=lambda: AT - timedelta(minutes=9))
    store.set("intake.cursor.jira", "2026-12-02T13:50:00+00:00", actor="intake")
    SettingsStore(conn, clock=lambda: AT - timedelta(minutes=4)).set(
        "intake.cursor.fake", "2026-12-02T13:58:00+00:00", actor="intake"
    )
    SettingsStore(conn, clock=lambda: AT).set("unrelated", "x", actor="cli")
    status = read_status(conn, cfg, AT)
    assert status.queue_depth == 3
    assert status.last_intake == iso(AT - timedelta(minutes=4))
    conn.close()


def test_spend_between_counts_settled_and_open_reservations(
    empty_db: Path, cfg: FirstlineConfig
) -> None:
    conn = connect(empty_db)
    rows = [
        ("settled", "0.50", "0.40", iso(AT)),
        ("reserved", "0.30", None, iso(AT + timedelta(hours=1))),
        ("released", "9.00", None, iso(AT)),
        ("settled", "0.10", "0.07", iso(AT - timedelta(days=1))),
        ("settled", "1.00", "1.00", iso(datetime(2026, 12, 3, tzinfo=UTC))),
    ]
    for status, est, actual, created in rows:
        conn.execute(
            "INSERT INTO ledger (run_id, status, est_usd, actual_usd, created_at)"
            " VALUES ('r', ?, ?, ?, ?)",
            (status, est, actual, created),
        )
    lo = iso(datetime(2026, 12, 2, tzinfo=UTC))
    hi = iso(datetime(2026, 12, 3, tzinfo=UTC))
    assert spend_between(conn, lo, hi) == Decimal("0.70")
    assert spend_between(conn, hi, iso(datetime(2026, 12, 4, tzinfo=UTC))) == Decimal("1.00")
    assert spend_between(conn, hi, hi) == Decimal(0)
    status = read_status(conn, cfg, AT)
    assert status.spend_today == Decimal("0.70")
    assert status.spend_ratio == float(Decimal("0.70") / status.cap_today)
    conn.close()


def test_kill_state_settings_and_config(empty_db: Path, cfg: FirstlineConfig) -> None:
    conn = connect(empty_db)
    assert read_kill(conn, cfg) == KillState(on=False, source=None, at=None, by=None)

    SettingsStore(conn, clock=lambda: AT).set_kill_switch(True, actor="ui:maya")
    kill = read_kill(conn, cfg)
    assert kill == KillState(on=True, source="settings", at=iso(AT), by="maya")
    status = read_status(conn, cfg, AT)
    assert status.kill == kill
    assert all(row.effective <= Mode.SHADOW for row in status.modes)

    # The newest "on" names who stopped it; a CLI actor shows as is.
    later = AT + timedelta(minutes=5)
    SettingsStore(conn, clock=lambda: later).set_kill_switch(False, actor="ui:maya")
    assert not read_kill(conn, cfg).on
    SettingsStore(conn, clock=lambda: later).set_kill_switch(True, actor="cli")
    assert read_kill(conn, cfg) == KillState(on=True, source="settings", at=iso(later), by="cli")

    # A settings override above shadow is capped while the switch is on.
    SettingsStore(conn).set_autonomy(ActionKind.INTERNAL_NOTE, Mode.AUTO, actor="ui:maya")
    note = read_status(conn, cfg, AT).modes[0]
    assert note.kind == ActionKind.INTERNAL_NOTE
    assert (note.configured, note.effective, note.overridden) == (Mode.AUTO, Mode.SHADOW, True)
    SettingsStore(conn).set_kill_switch(False, actor="ui:maya")
    note = read_status(conn, cfg, AT).modes[0]
    assert note.effective == Mode.AUTO

    # The config switch wins and cannot be resumed from the UI.
    on = _config_kill(cfg)
    assert read_kill(conn, on) == KillState(on=True, source="config", at=None, by=None)
    status = read_status(conn, on, AT)
    assert all(row.effective <= Mode.SHADOW for row in status.modes)
    conn.close()


def test_kill_state_unreadable_fails_closed(empty_db: Path, cfg: FirstlineConfig) -> None:
    conn = connect(empty_db)
    conn.execute("DROP TABLE settings")
    kill = read_kill(conn, cfg)
    assert kill == KillState(on=True, source="unreadable", at=None, by=None)
    status = read_status(conn, cfg, AT)
    assert status.kill.on
    assert all(row.effective <= Mode.SHADOW for row in status.modes)
    conn.close()


def test_invalid_override_reads_as_shadow(empty_db: Path, cfg: FirstlineConfig) -> None:
    conn = connect(empty_db)
    conn.execute(
        "INSERT INTO settings (key, value, updated_at) VALUES ('autonomy.internal_note','yolo',?)",
        (iso(AT),),
    )
    note = read_status(conn, cfg, AT).modes[0]
    assert (note.configured, note.effective, note.overridden) == (Mode.SHADOW, Mode.SHADOW, True)
    conn.close()


def test_connect_does_not_migrate(tmp_path: Path) -> None:
    path = tmp_path / "plain.db"
    conn = connect(path)
    tables = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    assert tables == []
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
    assert conn.isolation_level is None
    assert isinstance(conn.execute("SELECT 1 AS one").fetchone(), sqlite3.Row)
    conn.close()


def test_review_depth_ignores_kinds_the_inbox_does_not_review(
    db: Path, cfg: FirstlineConfig
) -> None:
    conn = connect(db)
    before = read_status(conn, cfg, AT).review_depth
    now = iso(AT)
    conn.execute(
        "INSERT INTO outbox (run_id, kind, source, key, mode, outcome, payload_json,"
        " created_at, updated_at) VALUES ('x', 'unreviewed_kind', 'fake', 'HIST-1', 'shadow',"
        " 'shadowed', '{}', ?, ?)",
        (now, now),
    )
    status = read_status(conn, cfg, AT)
    assert status.review_depth == before == pending_count(conn)
    conn.close()
