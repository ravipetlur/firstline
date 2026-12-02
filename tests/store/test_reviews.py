import json
import sqlite3
from datetime import UTC, datetime

import pytest

from firstline.store import open_db
from firstline.store.db import iso
from firstline.store.reviews import LabelCounts, ReviewStore

NOW = datetime(2026, 12, 2, 10, 0, tzinfo=UTC)


def _outbox(
    conn: sqlite3.Connection, kind: str = "internal_note", outcome: str = "shadowed"
) -> int:
    cur = conn.execute("INSERT INTO outbox (kind, outcome) VALUES (?, ?)", (kind, outcome))
    assert cur.lastrowid is not None
    return cur.lastrowid


def _count(conn: sqlite3.Connection, table: str) -> int:
    return int(conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"])


def test_add_label_records_row_and_audit() -> None:
    conn = open_db(":memory:")
    oid = _outbox(conn)
    store = ReviewStore(conn, clock=lambda: NOW)
    rid = store.add(oid, "useful", reviewer="maya", reason="  clear  ")
    row = conn.execute("SELECT * FROM reviews WHERE id=?", (rid,)).fetchone()
    assert row["outbox_id"] == oid
    assert row["kind"] == "internal_note"
    assert row["label"] == "useful"
    assert row["reason"] == "clear"
    assert row["reviewer"] == "maya"
    assert row["created_at"] == iso(NOW)
    audits = conn.execute("SELECT actor, event, detail_json FROM audit").fetchall()
    assert len(audits) == 1
    assert audits[0]["event"] == "review.label"
    assert audits[0]["actor"] == "maya"
    assert json.loads(audits[0]["detail_json"]) == {
        "outbox_id": oid,
        "kind": "internal_note",
        "label": "useful",
        "has_reason": True,
    }
    assert "clear" not in audits[0]["detail_json"]

    store.add(oid, "wrong", reviewer="maya", actor="ui:maya")
    assert conn.execute("SELECT actor FROM audit ORDER BY id DESC").fetchone()["actor"] == "ui:maya"


def test_add_rejects_bad_label_and_unreviewable_rows() -> None:
    conn = open_db(":memory:")
    good = _outbox(conn)
    written = _outbox(conn, outcome="written")
    store = ReviewStore(conn, clock=lambda: NOW)
    bad: list[tuple[int, str, str, str]] = [
        (good, "meh", "maya", "x"),
        (good, "useful", "", "x"),
        (good, "useful", "m" * 65, "x"),
        (good, "useful", "maya", "r" * 501),
        (written, "useful", "maya", "x"),
    ]
    for oid, label, reviewer, reason in bad:
        with pytest.raises(ValueError):
            store.add(oid, label, reviewer=reviewer, reason=reason)
    with pytest.raises(LookupError):
        store.add(9999, "useful", reviewer="maya")
    assert _count(conn, "reviews") == 0
    assert _count(conn, "audit") == 0


def test_blank_reason_stored_as_null() -> None:
    conn = open_db(":memory:")
    oid = _outbox(conn)
    store = ReviewStore(conn, clock=lambda: NOW)
    rid = store.add(oid, "wrong", reviewer="sam", reason="   ")
    assert (
        conn.execute("SELECT reason FROM reviews WHERE id=?", (rid,)).fetchone()["reason"] is None
    )
    detail = json.loads(conn.execute("SELECT detail_json FROM audit").fetchone()["detail_json"])
    assert detail["has_reason"] is False


def test_counts_use_latest_label_per_proposal() -> None:
    conn = open_db(":memory:")
    a = _outbox(conn)
    b = _outbox(conn)
    c = _outbox(conn, kind="slack_message", outcome="suggested")
    store = ReviewStore(conn, clock=lambda: NOW)
    assert store.counts_by_kind() == {}
    store.add(a, "useful", reviewer="maya")
    store.add(a, "wrong", reviewer="sam")
    store.add(b, "useful", reviewer="maya")
    store.add(c, "wrong", reviewer="maya")
    assert store.counts_by_kind() == {
        "internal_note": LabelCounts(useful=1, wrong=1),
        "slack_message": LabelCounts(useful=0, wrong=1),
    }
    assert LabelCounts(useful=1, wrong=1).total == 2
