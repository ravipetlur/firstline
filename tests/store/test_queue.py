import json
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from firstline.store import JobQueue, open_db
from firstline.store.db import iso


class FakeClock:
    def __init__(self) -> None:
        self.now = datetime(2026, 1, 1, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: int) -> None:
        self.now += timedelta(seconds=seconds)


def make(max_attempts: int = 5) -> tuple[JobQueue, FakeClock]:
    clock = FakeClock()
    return JobQueue(open_db(":memory:"), max_attempts=max_attempts, clock=clock), clock


def test_enqueue_dedupes_same_revision() -> None:
    q, _ = make()
    assert q.enqueue("jira", "ACME-1", "r1") is True
    assert q.enqueue("jira", "ACME-1", "r1") is False
    assert q.enqueue("jira", "ACME-1", "r2") is True


def test_claim_increments_fence_and_attempts() -> None:
    q, _ = make()
    q.enqueue("jira", "ACME-1", "r1")
    job = q.claim("w1")
    assert job is not None
    assert (job.attempts, job.fence, job.key) == (1, 1, "ACME-1")
    assert q.is_current(job)
    assert q.claim("w2") is None


def test_expired_lease_is_reclaimed_and_old_fence_not_current() -> None:
    q, clock = make()
    q.enqueue("jira", "ACME-1", "r1")
    old = q.claim("w1", lease_seconds=60)
    assert old is not None
    clock.advance(61)
    assert not q.is_current(old)
    new = q.claim("w2")
    assert new is not None and new.id == old.id and new.fence == old.fence + 1
    assert q.is_current(new) and not q.is_current(old)
    # stale worker cannot ack or fail the job the new worker holds
    assert q.ack(old) is False
    assert q.fail(old, "boom", retryable=False) is False
    assert q.is_current(new)
    assert q.ack(new) is True
    assert q.claim("w3") is None


def test_fail_retryable_requeues_then_dead_letters_after_max() -> None:
    q, _ = make(max_attempts=2)
    q.enqueue("jira", "ACME-1", "r1")
    job = q.claim("w")
    assert job is not None and q.fail(job, "e1", retryable=True) is True
    job = q.claim("w")
    assert job is not None and job.attempts == 2
    assert q.fail(job, "e2", retryable=True) is True
    assert q.claim("w") is None  # dead


def test_fail_permanent_dead_letters_immediately() -> None:
    q, _ = make()
    q.enqueue("jira", "ACME-1", "r1")
    job = q.claim("w")
    assert job is not None
    assert q.fail(job, "bad", retryable=False) is True
    assert q.claim("w") is None


def test_requeue_dead() -> None:
    q, _ = make()
    q.enqueue("jira", "ACME-1", "r1")
    job = q.claim("w")
    assert job is not None
    q.fail(job, "bad", retryable=False)
    assert q.requeue_dead() == 1
    again = q.claim("w")
    assert again is not None and again.attempts == 1 and again.fence == 2
    assert q.requeue_dead() == 0


def test_poison_job_dead_letters_after_max_lease_expiries() -> None:
    q, clock = make(max_attempts=2)
    q.enqueue("jira", "ACME-1", "r1")
    for _ in range(2):
        assert q.claim("w", lease_seconds=10) is not None
        clock.advance(11)
    assert q.claim("w") is None


def test_concurrent_claims_never_double_lease(tmp_path: Path) -> None:
    db = tmp_path / "q.db"
    setup = open_db(db)
    q0 = JobQueue(setup)
    for i in range(50):
        q0.enqueue("jira", f"ACME-{i}", "r1")
    claimed: list[int] = []
    lock = threading.Lock()

    def worker(n: int) -> None:
        # one connection per thread; sqlite3 connections are not shared across threads
        q = JobQueue(open_db(db))
        while (job := q.claim(f"w{n}")) is not None:
            with lock:
                claimed.append(job.id)

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(claimed) == sorted(set(claimed))
    assert len(claimed) == 50


def test_enqueue_raises_on_non_dedupe_constraint_violation() -> None:
    import sqlite3

    import pytest

    q, _ = make()
    with pytest.raises(sqlite3.IntegrityError):
        q.enqueue("jira", "ACME-1", None)  # type: ignore[arg-type]  # NOT NULL, not a dedupe hit


def test_claim_reads_clock_inside_transaction() -> None:
    q, clock = make()
    q.enqueue("jira", "ACME-1", "r1")
    seen: list[bool] = []
    conn = q._conn  # noqa: SLF001
    orig = q._clock  # noqa: SLF001

    def probe() -> datetime:
        seen.append(conn.in_transaction)
        return orig()

    q._clock = probe  # noqa: SLF001
    assert q.claim("w") is not None
    assert seen and all(seen)


def test_renew_extends_lease_while_fence_current() -> None:
    q, clock = make()
    q.enqueue("jira", "ACME-1", "r1")
    job = q.claim("w1", lease_seconds=60)
    assert job is not None
    clock.advance(90)  # lease lapsed, but nobody reclaimed it
    assert not q.is_current(job)
    assert q.renew(job, lease_seconds=300) is True
    assert q.is_current(job)
    clock.advance(299)
    assert q.is_current(job)


def test_renew_refused_after_reclaim_or_finish() -> None:
    q, clock = make()
    q.enqueue("jira", "ACME-1", "r1")
    job = q.claim("w1", lease_seconds=60)
    assert job is not None
    clock.advance(90)
    newer = q.claim("w2")
    assert newer is not None
    assert q.renew(job) is False
    assert q.is_current(newer)
    assert q.ack(newer)
    assert q.renew(newer) is False


def test_rearm_requeues_only_a_finished_job() -> None:
    q, _ = make()
    args = ("jira", "ACME-1", "r1")
    assert q.rearm(*args, stage="fix_pr") is False  # no such job
    q.enqueue(*args, stage="fix_pr")
    assert q.rearm(*args, stage="fix_pr") is False  # still queued
    job = q.claim("w1")
    assert job is not None
    assert q.rearm(*args, stage="fix_pr") is False  # leased
    assert q.ack(job)
    assert q.rearm(*args, stage="triage") is False  # another stage
    assert q.rearm(*args, stage="fix_pr") is True
    again = q.claim("w1")
    assert again is not None
    assert (again.id, again.attempts, again.fence) == (job.id, 1, job.fence + 1)
    assert not q.ack(job)  # the old fence is stale
    assert q.fail(again, "gone", retryable=False)
    assert q.rearm(*args, stage="fix_pr") is True  # dead jobs too
    row = q._conn.execute(  # pyright: ignore[reportPrivateUsage]
        "SELECT state, attempts, last_error, lease_owner FROM jobs WHERE id=?", (job.id,)
    ).fetchone()
    assert (row["state"], row["attempts"], row["last_error"], row["lease_owner"]) == (
        "queued",
        0,
        None,
        None,
    )


def _row(q: JobQueue, job_id: int) -> Any:
    return q._conn.execute(  # pyright: ignore[reportPrivateUsage]
        "SELECT state, attempts, last_error, not_before, lease_owner FROM jobs WHERE id=?",
        (job_id,),
    ).fetchone()


def test_jobs_have_a_not_before_column() -> None:
    q, _ = make()
    cols = {
        r["name"]
        for r in q._conn.execute("PRAGMA table_info(jobs)")  # pyright: ignore[reportPrivateUsage]
    }
    assert "not_before" in cols


def test_defer_requeues_without_using_an_attempt_until_the_time() -> None:
    q, clock = make()
    q.enqueue("jira", "ACME-1", "r1", stage="fix_build")
    job = q.claim("w1")
    assert job is not None and job.attempts == 1
    until = clock.now + timedelta(minutes=5)
    assert q.defer(job, until, "fix_build not admitted: kill_switch") is True
    row = _row(q, job.id)
    assert (row["state"], row["attempts"], row["lease_owner"]) == ("queued", 0, None)
    assert row["last_error"] == "fix_build not admitted: kill_switch"
    assert row["not_before"] is not None
    assert q.claim("w1") is None  # not yet
    clock.advance(299)
    assert q.claim("w1") is None
    clock.advance(1)
    again = q.claim("w1")
    assert again is not None
    assert (again.id, again.attempts, again.fence) == (job.id, 1, job.fence + 1)
    assert _row(q, job.id)["not_before"] is None
    assert q.defer(job, until, "stale") is False  # fence-checked
    assert _row(q, job.id)["state"] == "leased"


def test_deferring_many_times_never_dead_letters() -> None:
    q, clock = make(max_attempts=2)
    q.enqueue("jira", "ACME-1", "r1", stage="fix_build")
    for _ in range(5):
        job = q.claim("w1")
        assert job is not None and job.attempts == 1
        assert q.defer(job, clock.now + timedelta(seconds=10), "later")
        clock.advance(10)
    assert _row(q, 1)["state"] == "queued"


def test_defer_refuses_a_naive_time() -> None:
    q, clock = make()
    q.enqueue("jira", "ACME-1", "r1")
    job = q.claim("w1")
    assert job is not None
    with pytest.raises(ValueError, match="timezone"):
        q.defer(job, clock.now.replace(tzinfo=None), "later")


def test_a_deferred_job_does_not_hold_up_others() -> None:
    q, clock = make()
    q.enqueue("jira", "ACME-1", "r1")
    q.enqueue("jira", "ACME-2", "r1")
    first = q.claim("w1")
    assert first is not None and first.key == "ACME-1"
    q.defer(first, clock.now + timedelta(hours=1), "later")
    second = q.claim("w1")
    assert second is not None and second.key == "ACME-2"


def test_enqueue_with_not_before_waits() -> None:
    q, clock = make()
    assert q.enqueue("jira", "ACME-1", "r1", stage="fix_pr", not_before=clock.now + timedelta(1))
    assert q.claim("w1") is None
    clock.advance(86400)
    assert q.claim("w1") is not None


def test_rearm_and_requeue_dead_clear_not_before() -> None:
    q, clock = make()
    for key in ("ACME-1", "ACME-2"):
        q.enqueue("jira", key, "r1", stage="fix_pr")
    later = iso(clock.now + timedelta(days=3))
    q._conn.execute(  # pyright: ignore[reportPrivateUsage]
        "UPDATE jobs SET state = CASE key WHEN 'ACME-1' THEN 'done' ELSE 'dead' END, not_before=?",
        (later,),
    )
    assert q.rearm("jira", "ACME-1", "r1", stage="fix_pr")
    assert q.requeue_dead() == 1
    assert [_row(q, i)["not_before"] for i in (1, 2)] == [None, None]
    assert q.claim("w1") is not None and q.claim("w1") is not None


# -- the dead-letter hook: whoever dead-letters a job runs it in the same transaction --------


def test_fail_runs_on_dead_only_when_the_job_dies() -> None:
    q, _ = make(max_attempts=2)
    seen: list[tuple[int, str, bool]] = []
    conn = q._conn  # pyright: ignore[reportPrivateUsage]

    def on_dead(job: Any) -> None:
        seen.append((job.id, job.stage, conn.in_transaction))

    q.enqueue("jira", "ACME-1", "r1", stage="fix_build")
    job = q.claim("w")
    assert job is not None
    assert q.fail(job, "e1", retryable=True, on_dead=on_dead) is True
    assert seen == []  # queued again, not dead
    job = q.claim("w")
    assert job is not None
    assert q.fail(job, "e2", retryable=True, on_dead=on_dead) is True
    assert seen == [(job.id, "fix_build", True)]
    assert q.fail(job, "e3", retryable=False, on_dead=on_dead) is False  # fenced: no second call
    assert len(seen) == 1


def _broken_hook(conn: Any) -> Any:
    """A dead-letter hook that writes, then fails (its write must not survive)."""

    def hook(job: Any) -> None:
        conn.execute("INSERT INTO settings (key, value, updated_at) VALUES ('hook', 'x', 't')")
        raise RuntimeError("disk full near jane.doe@acme.example")

    return hook


def _hook_failures(conn: Any) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT actor, detail_json FROM audit WHERE event='queue.on_dead_failed' ORDER BY id"
    ).fetchall()
    return [{"actor": r["actor"], **json.loads(r["detail_json"])} for r in rows]


def test_a_failing_hook_never_stops_the_dead_letter() -> None:
    """A hook that raises is logged and audited (its type only); the job dies all the same
    and the hook's own writes are rolled back."""
    q, _ = make()
    conn = q._conn  # pyright: ignore[reportPrivateUsage]
    q.enqueue("jira", "ACME-1", "r1", stage="fix_build")
    job = q.claim("w")
    assert job is not None
    assert q.fail(job, "bad", retryable=False, on_dead=_broken_hook(conn)) is True
    assert conn.execute("SELECT state FROM jobs").fetchone()["state"] == "dead"
    assert conn.execute("SELECT COUNT(*) FROM settings WHERE key='hook'").fetchone()[0] == 0
    assert _hook_failures(conn) == [
        {"actor": "queue", "error": "RuntimeError", "job_id": job.id, "stage": "fix_build"}
    ]
    assert "jane.doe" not in json.dumps(_hook_failures(conn))


def test_a_failing_hook_never_stops_the_claim() -> None:
    """A persistent hook failure at claim time must not roll the claim back on every pass
    (no job could ever be claimed again)."""
    q, clock = make(max_attempts=1)
    conn = q._conn  # pyright: ignore[reportPrivateUsage]
    q.enqueue("jira", "ACME-1", "r1", stage="fix_build")
    assert q.claim("w", lease_seconds=10) is not None
    q.enqueue("jira", "ACME-2", "r1", stage="triage")
    clock.advance(11)
    hook = _broken_hook(conn)
    claimed = q.claim("w", on_dead=hook)
    assert claimed is not None and claimed.key == "ACME-2"
    states = dict(conn.execute("SELECT key, state FROM jobs").fetchall())
    assert states == {"ACME-1": "dead", "ACME-2": "leased"}
    assert [f["job_id"] for f in _hook_failures(conn)] == [1]
    assert q.claim("w", on_dead=hook) is None  # the dead job is not dead-lettered again
    assert len(_hook_failures(conn)) == 1


def test_claim_runs_on_dead_for_each_lease_it_dead_letters() -> None:
    q, clock = make(max_attempts=1)
    seen: list[tuple[str, str]] = []
    q.enqueue("jira", "ACME-1", "r1", stage="fix_build")
    q.enqueue("jira", "ACME-2", "r1", stage="fix_pr")
    for _ in range(2):
        assert q.claim("w", lease_seconds=10) is not None
    clock.advance(11)
    assert q.claim("w", on_dead=lambda job: seen.append((job.key, job.stage))) is None
    assert sorted(seen) == [("ACME-1", "fix_build"), ("ACME-2", "fix_pr")]
