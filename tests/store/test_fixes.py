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
        FixStatus.WITHDRAWN,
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


def test_transition_records_reasons_only_when_given() -> None:
    conn, store, _ = _store()
    sid = _add(store, FixStatus.BUILDING)
    assert store.transition(
        sid, FixStatus.FAILED, expect={FixStatus.BUILDING}, reasons=["no_change"]
    )
    row = store.get(sid)
    assert row is not None
    assert (row.status, row.reasons) == (FixStatus.FAILED, ["no_change"])
    other = _add(store, FixStatus.APPROVED, rev="r2")
    assert store.transition(other, FixStatus.BUILDING, expect={FixStatus.APPROVED})
    kept = store.get(other)
    assert kept is not None and kept.reasons == ["why"]


def _built_and_approved(final: str) -> tuple[sqlite3.Connection, FixStore, JobQueue, int]:
    """A built spec whose suggested row was approved, and whose fix_pr job then ended
    (`done`: acked without opening; `dead`: failed for good)."""
    conn, store, queue = _store()
    sid = _add(store)
    oid = _outbox(conn)
    store.set_outbox(sid, oid)
    store.transition(sid, FixStatus.BUILT, expect={FixStatus.PENDING})
    store.approve_pr(oid, "maya", queue)
    job = queue.claim("w1")
    assert job is not None and job.stage == "fix_pr"
    if final == "done":
        assert queue.ack(job)
    else:
        assert queue.fail(job, "base commit not in mirror", retryable=False)
    return conn, store, queue, oid


@pytest.mark.parametrize("final", ["done", "dead"])
def test_approve_pr_again_after_the_pr_job_ended_rearms_it(final: str) -> None:
    conn, store, queue, oid = _built_and_approved(final)
    store.approve_pr(oid, "omar", queue)
    assert store.pr_approver(oid) == "omar"
    row = conn.execute(
        "SELECT state, attempts, last_error FROM jobs WHERE stage='fix_pr'"
    ).fetchone()
    assert (row["state"], row["attempts"], row["last_error"]) == ("queued", 0, None)
    assert _jobs(conn, "fix_pr") == 1
    audits = _audits(conn, "fix.pr_approved")
    assert [json.loads(a["detail_json"])["approver"] for a in audits] == ["maya", "omar"]
    assert audits[1]["actor"] == "ui:omar"
    # While that job waits, a further click is refused and changes nothing.
    with pytest.raises(FixStateError, match="already approved"):
        store.approve_pr(oid, "maya", queue)
    assert store.pr_approver(oid) == "omar"
    assert len(_audits(conn, "fix.pr_approved")) == 2


def test_approve_pr_again_refused_while_the_pr_job_runs() -> None:
    conn, store, queue = _store()
    sid = _add(store)
    oid = _outbox(conn)
    store.set_outbox(sid, oid)
    store.transition(sid, FixStatus.BUILT, expect={FixStatus.PENDING})
    store.approve_pr(oid, "maya", queue)
    assert queue.claim("w1") is not None  # leased: the resubmission is in flight
    with pytest.raises(FixStateError, match="already approved"):
        store.approve_pr(oid, "omar", queue)
    assert store.pr_approver(oid) == "maya"


def test_approve_pr_again_refused_once_the_pr_opened() -> None:
    conn, store, queue, oid = _built_and_approved("done")
    sid = conn.execute("SELECT id FROM fix_specs").fetchone()["id"]
    store.transition(sid, FixStatus.OPENED, expect={FixStatus.BUILT})
    with pytest.raises(FixStateError, match="not built"):
        store.approve_pr(oid, "omar", queue)
    assert store.pr_approver(oid) == "maya"


# -- withdraw: an approver frees a ticket whose fix cannot go on ------------------------------


def _built_with_row(
    conn: sqlite3.Connection, store: FixStore, outcome: str, rev: str = "r1"
) -> tuple[int, int]:
    sid = _add(store, rev=rev)
    cur = conn.execute(
        "INSERT INTO outbox (kind, outcome, created_at, updated_at) VALUES ('draft_pr', ?, ?, ?)",
        (outcome, iso(NOW), iso(NOW)),
    )
    assert cur.lastrowid is not None
    store.set_outbox(sid, cur.lastrowid)
    store.transition(sid, FixStatus.BUILT, expect={FixStatus.PENDING})
    return sid, cur.lastrowid


@pytest.mark.parametrize(
    "status",
    [
        FixStatus.PENDING,
        FixStatus.APPROVED,
        FixStatus.BUILDING,
        FixStatus.BUILT,
        FixStatus.REJECTED,
    ],
)
def test_withdraw_frees_every_blocking_status_but_opened(status: FixStatus) -> None:
    conn, store, _ = _store()
    sid = _add(store, status)
    store.withdraw(sid, "maya")
    row = store.get(sid)
    assert row is not None
    assert row.status is FixStatus.WITHDRAWN
    assert FixStatus.WITHDRAWN not in BLOCKING
    assert store.blocking("jira", "ACME-1") is None
    [audit_row] = _audits(conn, "fix.withdrawn")
    assert audit_row["actor"] == "ui:maya"
    assert json.loads(audit_row["detail_json"]) == {
        "approver": "maya",
        "from": status.value,
        "has_reason": False,
        "spec_id": sid,
    }
    withdrawal = store.withdrawal(sid)
    assert withdrawal is not None
    assert (withdrawal.approver, withdrawal.from_status, withdrawal.at) == (
        "maya",
        status,
        iso(NOW),
    )


@pytest.mark.parametrize(
    "status",
    [
        FixStatus.OPENED,
        FixStatus.WITHDRAWN,
        FixStatus.FAILED,
        FixStatus.EXPIRED,
        FixStatus.INVALID,
        FixStatus.SUPERSEDED,
    ],
)
def test_withdraw_refused_outside_the_withdrawable_statuses(status: FixStatus) -> None:
    conn, store, _ = _store()
    sid = _add(store, status)
    with pytest.raises(FixStateError, match="cannot be withdrawn"):
        store.withdraw(sid, "maya")
    row = store.get(sid)
    assert row is not None and row.status is status
    assert _audits(conn, "fix.withdrawn") == []


def test_withdraw_unknown_spec_refused() -> None:
    _, store, _ = _store()
    with pytest.raises(FixStateError, match="no such spec"):
        store.withdraw(999, "maya")


def test_withdraw_refused_while_the_build_holds_a_live_lease() -> None:
    conn, store, queue = _store()
    sid = _add(store, FixStatus.BUILDING)
    queue.enqueue("jira", "ACME-1", "r1", stage="fix_build")
    assert queue.claim("w1", lease_seconds=900) is not None
    with pytest.raises(FixStateError, match="build is running"):
        store.withdraw(sid, "maya")
    # Once the lease lapsed (the worker died) the spec can be withdrawn.
    later = FixStore(conn, clock=lambda: NOW + timedelta(seconds=901))
    later.withdraw(sid, "maya")
    row = store.get(sid)
    assert row is not None and row.status is FixStatus.WITHDRAWN


def test_withdraw_refused_while_a_pr_job_holds_a_live_lease() -> None:
    conn, store, queue = _store()
    sid, oid = _built_with_row(conn, store, "suggested")
    store.approve_pr(oid, "maya", queue)
    assert queue.claim("w1") is not None  # the PR may be opening right now
    with pytest.raises(FixStateError, match="pull request is being opened"):
        store.withdraw(sid, "maya")
    row = store.get(sid)
    assert row is not None and row.status is FixStatus.BUILT


def test_withdraw_is_conditional_on_the_status_read() -> None:
    """Two approvers withdrawing at once: exactly one wins."""
    conn, store, _ = _store()
    sid = _add(store, FixStatus.BUILT)
    store.withdraw(sid, "maya")
    with pytest.raises(FixStateError):
        store.withdraw(sid, "omar")
    assert len(_audits(conn, "fix.withdrawn")) == 1


# -- built specs that nobody opens expire -------------------------------------------------------


@pytest.mark.parametrize("outcome", ["shadowed", "off", "suggested"])
def test_expire_built_unopened_after_ttl(outcome: str) -> None:
    conn, store, _ = _store()
    sid, _ = _built_with_row(conn, store, outcome)
    ttl = timedelta(days=7)
    early = FixStore(conn, clock=lambda: NOW + timedelta(days=6, hours=23))
    assert early.expire_built(ttl) == 0
    late = FixStore(conn, clock=lambda: NOW + timedelta(days=7, minutes=1))
    assert late.expire_built(ttl) == 1
    row = store.get(sid)
    assert row is not None and row.status is FixStatus.EXPIRED
    assert store.blocking("jira", "ACME-1") is None
    [audit_row] = _audits(conn, "fix.expired")
    assert audit_row["actor"] == "system"
    assert json.loads(audit_row["detail_json"]) == {"from": "built", "spec_id": sid}


@pytest.mark.parametrize("outcome", ["written", "posting", "uncertain", "error", "refused_cap"])
def test_expire_built_keeps_a_change_that_may_be_opening(outcome: str) -> None:
    conn, store, _ = _store()
    sid, _ = _built_with_row(conn, store, outcome)
    late = FixStore(conn, clock=lambda: NOW + timedelta(days=30))
    assert late.expire_built(timedelta(days=7)) == 0
    row = store.get(sid)
    assert row is not None and row.status is FixStatus.BUILT


@pytest.mark.parametrize("state", ["queued", "leased"])
def test_expire_built_keeps_a_change_whose_pr_job_waits(state: str) -> None:
    conn, store, queue = _store()
    sid, oid = _built_with_row(conn, store, "suggested")
    store.approve_pr(oid, "maya", queue)
    if state == "leased":
        assert queue.claim("w1", lease_seconds=60) is not None
    late = FixStore(conn, clock=lambda: NOW + timedelta(days=30))
    assert late.expire_built(timedelta(days=7)) == 0
    row = store.get(sid)
    assert row is not None and row.status is FixStatus.BUILT


def test_expire_built_counts_from_the_last_click() -> None:
    """A click whose job ended without opening restarts the clock."""
    conn, store, queue = _store()
    sid, oid = _built_with_row(conn, store, "suggested")
    clicked = FixStore(conn, clock=lambda: NOW + timedelta(days=6))
    clicked.approve_pr(oid, "maya", JobQueue(conn, clock=lambda: NOW + timedelta(days=6)))
    conn.execute("UPDATE jobs SET state='done' WHERE stage='fix_pr'")
    at_ttl = FixStore(conn, clock=lambda: NOW + timedelta(days=7, minutes=1))
    assert at_ttl.expire_built(timedelta(days=7)) == 0
    later = FixStore(conn, clock=lambda: NOW + timedelta(days=13, minutes=1))
    assert later.expire_built(timedelta(days=7)) == 1
    row = store.get(sid)
    assert row is not None and row.status is FixStatus.EXPIRED


def test_withdrawn_is_in_the_status_check() -> None:
    conn, store, _ = _store()
    sid = _add(store)
    conn.execute("UPDATE fix_specs SET status='withdrawn' WHERE id=?", (sid,))
    row = store.get(sid)
    assert row is not None and row.status is FixStatus.WITHDRAWN


@pytest.mark.parametrize("status", [FixStatus.APPROVED, FixStatus.BUILDING, FixStatus.BUILT])
def test_withdraw_refused_while_the_build_job_holds_a_live_lease(status: FixStatus) -> None:
    """In auto the fix_build job itself moves the spec to built and opens the PR under its
    own lease: a withdrawal then would leave an open PR with no blocking spec."""
    conn, store, queue = _store()
    sid = _add(store, status)
    queue.enqueue("jira", "ACME-1", "r1", stage="fix_build")
    assert queue.claim("w1", lease_seconds=900) is not None
    with pytest.raises(FixStateError, match="build is running"):
        store.withdraw(sid, "maya")
    row = store.get(sid)
    assert row is not None and row.status is status
    assert _audits(conn, "fix.withdrawn") == []


def _unsettled_row(conn: sqlite3.Connection, outcome: str) -> None:
    """Another draft_pr row of the spec's revision that may have reached the host."""
    conn.execute(
        "INSERT INTO outbox (kind, source, key, outcome, payload_json, created_at, updated_at)"
        " VALUES ('draft_pr', 'jira', 'ACME-1', ?, json_object('revision', 'r1'), ?, ?)",
        (outcome, iso(NOW), iso(NOW)),
    )


@pytest.mark.parametrize("outcome", ["uncertain", "posting"])
def test_expire_built_keeps_a_change_whose_pr_may_exist(outcome: str) -> None:
    conn, store, _ = _store()
    sid, _ = _built_with_row(conn, store, "suggested")
    _unsettled_row(conn, outcome)
    late = FixStore(conn, clock=lambda: NOW + timedelta(days=30))
    assert late.expire_built(timedelta(days=7)) == 0
    row = store.get(sid)
    assert row is not None and row.status is FixStatus.BUILT
