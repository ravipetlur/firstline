import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

from firstline.store import JobQueue, open_db
from firstline.store.db import _apply, _migrations, iso


class FakeClock:
    def __init__(self) -> None:
        self.now = datetime(2026, 1, 1, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: int) -> None:
        self.now += timedelta(seconds=seconds)


def make() -> tuple[JobQueue, FakeClock]:
    clock = FakeClock()
    return JobQueue(open_db(":memory:"), clock=clock), clock


def test_same_revision_two_stages_both_enqueue() -> None:
    q, _ = make()
    assert q.enqueue("jira", "SUP-5", "r1") is True
    assert q.enqueue("jira", "SUP-5", "r1", stage="investigate") is True
    assert q.enqueue("jira", "SUP-5", "r1", stage="investigate") is False
    assert q.enqueue("jira", "SUP-5", "r1") is False


def test_claim_returns_stage() -> None:
    q, _ = make()
    q.enqueue("jira", "SUP-5", "r1", stage="investigate")
    job = q.claim("w1")
    assert job is not None
    assert job.stage == "investigate"


def test_existing_rows_migrate_to_triage(tmp_path: Path) -> None:
    path = tmp_path / "fl.db"
    conn = sqlite3.connect(str(path), isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    version, sql = _migrations()[0]
    assert version == 1
    _apply(conn, version, sql)
    conn.execute(
        "INSERT INTO jobs (source, key, revision, created_at) VALUES (?, ?, ?, ?)",
        ("jira", "SUP-1", "r1", iso(datetime(2026, 1, 1, tzinfo=UTC))),
    )
    conn.execute("INSERT INTO runs (run_id, job_id) VALUES ('run-1', 1)")
    conn.execute("INSERT INTO outbox (run_id, kind) VALUES ('run-1', 'internal_note')")
    conn.close()

    db = open_db(path)
    assert db.execute("SELECT stage FROM jobs").fetchone()["stage"] == "triage"
    assert db.execute("SELECT stage FROM outbox").fetchone()["stage"] == "triage"
    assert db.execute("SELECT job_id FROM runs").fetchone()["job_id"] == 1
    assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    job = JobQueue(db).claim("w1")
    assert job is not None
    assert (job.key, job.stage) == ("SUP-1", "triage")


def test_stage_limit_blocks_claim() -> None:
    q, clock = make()
    q.enqueue("jira", "SUP-1", "r1", stage="investigate")
    q.enqueue("jira", "SUP-2", "r1", stage="investigate")
    q.enqueue("jira", "SUP-3", "r1")
    limits = {"investigate": 1}
    first = q.claim("w1", lease_seconds=60, stage_limits=limits)
    assert first is not None
    assert (first.key, first.stage) == ("SUP-1", "investigate")
    second = q.claim("w2", lease_seconds=60, stage_limits=limits)
    assert second is not None
    assert (second.key, second.stage) == ("SUP-3", "triage")
    assert q.claim("w3", lease_seconds=60, stage_limits=limits) is None
    clock.advance(61)
    third = q.claim("w3", lease_seconds=60, stage_limits=limits)
    assert third is not None
    # The expired investigate lease is reclaimed first (oldest id), not blocked by itself.
    assert third.key == "SUP-1"


def test_expired_lease_frees_stage_slot() -> None:
    q, clock = make()
    q.enqueue("jira", "SUP-1", "r1", stage="investigate")
    q.enqueue("jira", "SUP-2", "r1", stage="investigate")
    limits = {"investigate": 1}
    q.claim("w1", lease_seconds=60, stage_limits=limits)
    assert q.claim("w2", lease_seconds=60, stage_limits=limits) is None
    clock.advance(61)
    job = q.claim("w2", lease_seconds=60, stage_limits=limits)
    assert job is not None
    assert job.stage == "investigate"


def test_no_limits_claims_any_stage() -> None:
    q, _ = make()
    q.enqueue("jira", "SUP-1", "r1", stage="investigate")
    q.enqueue("jira", "SUP-2", "r1", stage="investigate")
    assert q.claim("w1") is not None
    assert q.claim("w2") is not None


def test_outbox_stage_defaults_triage() -> None:
    db = open_db(":memory:")
    db.execute("INSERT INTO outbox (run_id, kind) VALUES ('r', 'internal_note')")
    assert db.execute("SELECT stage FROM outbox").fetchone()["stage"] == "triage"
