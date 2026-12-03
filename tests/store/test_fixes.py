import json
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from firstline.store import JobQueue, open_db
from firstline.store.db import iso
from firstline.store.fixes import BLOCKING, FixStateError, FixStatus, FixStore

NOW = datetime(2026, 12, 3, 10, 0, tzinfo=UTC)


def _store(
    now: datetime = NOW,
) -> tuple[sqlite3.Connection, FixStore, JobQueue]:
    conn = open_db(":memory:")
    return conn, FixStore(conn, clock=lambda: now), JobQueue(conn, clock=lambda: now)


def _add(store: FixStore, status: FixStatus = FixStatus.PENDING, rev: str = "r1") -> int:
    return store.add(
        source="jira",
        key="ACME-1",
        revision=rev,
        run_id="run-1",
        repo="acme/web",
        status=status,
        spec={"title": "fix it"},
        reasons=["why"],
    )


def _outbox(conn: sqlite3.Connection) -> int:
    cur = conn.execute("INSERT INTO outbox (kind, outcome) VALUES ('draft_pr', 'suggested')")
    assert cur.lastrowid is not None
    return cur.lastrowid


def _jobs(conn: sqlite3.Connection, stage: str) -> int:
    row = conn.execute("SELECT COUNT(*) AS n FROM jobs WHERE stage=?", (stage,)).fetchone()
    return int(row["n"])


def _audits(conn: sqlite3.Connection, event: str) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM audit WHERE event=?", (event,)).fetchall()


def test_migration_creates_tables_and_status_check() -> None:
    conn, store, _ = _store()
    names = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"fix_specs", "fix_approvals"} <= names
    sid = _add(store)
    row = store.get(sid)
    assert row is not None
    assert row.status is FixStatus.PENDING
    assert row.spec == {"title": "fix it"}
    assert row.reasons == ["why"]
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE fix_specs SET status='bogus' WHERE id=?", (sid,))


@pytest.mark.parametrize("status", list(FixStatus))
def test_blocking_statuses(status: FixStatus) -> None:
    _, store, _ = _store()
    _add(store, status)
    found = store.blocking("jira", "ACME-1")
    if status in BLOCKING:
        assert found is not None
        assert found.status is status
    else:
        assert found is None
    assert status in BLOCKING or status in {
        FixStatus.INVALID,
        FixStatus.SUPERSEDED,
        FixStatus.EXPIRED,
        FixStatus.FAILED,
    }


def test_for_revision_returns_newest() -> None:
    _, store, _ = _store()
    first = _add(store, FixStatus.SUPERSEDED)
    second = _add(store)
    assert first != second
    row = store.for_revision("jira", "ACME-1", "r1")
    assert row is not None
    assert row.id == second
    assert store.for_revision("jira", "ACME-1", "nope") is None


def test_transition_is_conditional() -> None:
    _, store, _ = _store()
    sid = _add(store)
    assert not store.transition(sid, FixStatus.BUILDING, expect={FixStatus.APPROVED})
    assert store.transition(sid, FixStatus.APPROVED, expect={FixStatus.PENDING})
    assert store.transition(
        sid, FixStatus.BUILDING, expect={FixStatus.APPROVED}, build_run_id="b-1"
    )
    row = store.get(sid)
    assert row is not None
    assert row.status is FixStatus.BUILDING
    assert row.build_run_id == "b-1"


def test_set_outbox() -> None:
    conn, store, _ = _store()
    sid = _add(store)
    oid = _outbox(conn)
    store.set_outbox(sid, oid)
    row = store.get(sid)
    assert row is not None
    assert row.outbox_id == oid


def test_approve_enqueues_fix_build_once() -> None:
    conn, store, queue = _store()
    sid = _add(store)
    store.approve(sid, "maya", queue)
    row = store.get(sid)
    assert row is not None
    assert row.status is FixStatus.APPROVED
    assert row.decided_by == "maya"
    assert row.decided_at == iso(NOW)
    assert _jobs(conn, "fix_build") == 1
    audits = _audits(conn, "fix.approved")
    assert len(audits) == 1
    assert audits[0]["actor"] == "ui:maya"


def test_approve_actor_override() -> None:
    conn, store, queue = _store()
    sid = _add(store)
    store.approve(sid, "maya", queue, actor="replay")
    assert _audits(conn, "fix.approved")[0]["actor"] == "replay"


def test_double_approve_second_refused() -> None:
    conn, store, queue = _store()
    sid = _add(store)
    store.approve(sid, "maya", queue)
    with pytest.raises(FixStateError, match="spec is no longer pending"):
        store.approve(sid, "omar", queue)
    assert _jobs(conn, "fix_build") == 1
    assert len(_audits(conn, "fix.approved")) == 1
    row = store.get(sid)
    assert row is not None
    assert row.decided_by == "maya"


def test_approve_unknown_spec_refused() -> None:
    _, store, queue = _store()
    with pytest.raises(FixStateError):
        store.approve(999, "maya", queue)


def test_reject_records_reason_and_audits() -> None:
    conn, store, queue = _store()
    sid = _add(store)
    store.reject(sid, "maya", "wrong approach")
    row = store.get(sid)
    assert row is not None
    assert row.status is FixStatus.REJECTED
    assert row.reason == "wrong approach"
    assert row.decided_by == "maya"
    audits = _audits(conn, "fix.rejected")
    assert len(audits) == 1
    assert audits[0]["actor"] == "ui:maya"
    with pytest.raises(FixStateError):
        store.reject(sid, "maya", None)
    with pytest.raises(FixStateError):
        store.approve(sid, "maya", queue)
    assert _jobs(conn, "fix_build") == 0


def test_expire_pending_after_ttl() -> None:
    conn, store, _ = _store(NOW)
    sid = _add(store)
    ttl = timedelta(days=7)
    early = FixStore(conn, clock=lambda: NOW + timedelta(days=6, hours=23))
    assert early.expire_pending(ttl) == 0
    row = store.get(sid)
    assert row is not None
    assert row.status is FixStatus.PENDING
    late = FixStore(conn, clock=lambda: NOW + timedelta(days=7, minutes=1))
    assert late.expire_pending(ttl) == 1
    row = store.get(sid)
    assert row is not None
    assert row.status is FixStatus.EXPIRED
    detail = json.loads(_audits(conn, "fix.expired")[0]["detail_json"])
    assert detail["spec_id"] == sid


def test_approve_pr_requires_built_and_is_unique() -> None:
    conn, store, queue = _store()
    sid = _add(store)
    oid = _outbox(conn)
    store.set_outbox(sid, oid)
    with pytest.raises(FixStateError):
        store.approve_pr(oid, "maya", queue)
    assert store.pr_approver(oid) is None
    store.transition(sid, FixStatus.BUILT, expect={FixStatus.PENDING})
    store.approve_pr(oid, "maya", queue)
    assert store.pr_approver(oid) == "maya"
    assert _jobs(conn, "fix_pr") == 1
    audits = _audits(conn, "fix.pr_approved")
    assert len(audits) == 1
    assert audits[0]["actor"] == "ui:maya"
    with pytest.raises(FixStateError):
        store.approve_pr(oid, "omar", queue)
    assert store.pr_approver(oid) == "maya"
    assert _jobs(conn, "fix_pr") == 1


def test_set_outbox_reports_whether_a_row_changed() -> None:
    conn, store, _ = _store()
    sid = _add(store)
    assert store.set_outbox(sid, _outbox(conn)) is True
    assert store.set_outbox(sid + 100, _outbox(conn)) is False


def test_approve_rolls_back_when_a_build_job_already_exists() -> None:
    conn, store, queue = _store()
    sid = _add(store)
    assert queue.enqueue("jira", "ACME-1", "r1", stage="fix_build")
    with pytest.raises(FixStateError, match="job already exists"):
        store.approve(sid, "maya", queue)
    row = store.get(sid)
    assert row is not None
    assert row.status is FixStatus.PENDING
    assert row.decided_by is None
    assert _audits(conn, "fix.approved") == []


def test_approve_pr_rolls_back_when_a_pr_job_already_exists() -> None:
    conn, store, queue = _store()
    sid = _add(store)
    oid = _outbox(conn)
    store.set_outbox(sid, oid)
    store.transition(sid, FixStatus.BUILT, expect={FixStatus.PENDING})
    assert queue.enqueue("jira", "ACME-1", "r1", stage="fix_pr")
    with pytest.raises(FixStateError, match="job already exists"):
        store.approve_pr(oid, "maya", queue)
    assert store.pr_approver(oid) is None
    assert _audits(conn, "fix.pr_approved") == []
