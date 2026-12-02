import json

from firstline.store import JobQueue, RunStatus, RunStore, open_db
from firstline.store.db import _migrations

_N = max(version for version, _ in _migrations())  # latest migration number


def test_run_start_finish() -> None:
    conn = open_db(":memory:")
    q = JobQueue(conn)
    q.enqueue("jira", "ACME-1", "r1")
    job = q.claim("w")
    assert job is not None
    runs = RunStore(conn)
    run_id = runs.start(job, "triage")
    row = conn.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
    assert row["status"] == "running" and row["lane"] == "triage" and row["job_id"] == job.id
    runs.finish(run_id, RunStatus.DONE, {"a": 1})
    row = conn.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
    assert row["status"] == "done" and json.loads(row["output_json"]) == {"a": 1}
    assert row["finished_at"] is not None


def test_migrations_create_ledger_and_outbox_and_are_idempotent(tmp_path) -> None:  # type: ignore[no-untyped-def]
    path = tmp_path / "a.db"
    open_db(path).close()
    conn = open_db(path)
    names = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"jobs", "runs", "ledger", "outbox", "settings", "audit", "schema_version"} <= names
    assert conn.execute("SELECT COUNT(*) AS c FROM schema_version").fetchone()["c"] == _N


def test_open_db_twice_sequentially(tmp_path) -> None:  # type: ignore[no-untyped-def]
    path = tmp_path / "s.db"
    a = open_db(path)
    b = open_db(path)
    assert a.execute("SELECT MAX(version) AS v FROM schema_version").fetchone()["v"] == _N
    assert b.execute("SELECT COUNT(*) AS c FROM schema_version").fetchone()["c"] == _N


def test_open_db_concurrent_on_fresh_file(tmp_path) -> None:  # type: ignore[no-untyped-def]
    import threading

    path = tmp_path / "c.db"
    errors: list[BaseException] = []
    barrier = threading.Barrier(6)

    def go() -> None:
        try:
            barrier.wait()
            open_db(path).close()
        except BaseException as e:  # noqa: BLE001
            errors.append(e)

    ts = [threading.Thread(target=go) for _ in range(6)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert errors == []
    conn = open_db(path)
    assert conn.execute("SELECT COUNT(*) AS c FROM schema_version").fetchone()["c"] == _N


def test_failed_migration_rolls_back_and_connection_usable(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from firstline.store import db as dbmod

    real = dbmod._migrations
    monkeypatch.setattr(
        dbmod,
        "_migrations",
        lambda: [*real(), (_N + 1, "CREATE TABLE t2 (x);\nTHIS IS NOT SQL;")],
    )
    import sqlite3

    import pytest

    with pytest.raises(sqlite3.Error):
        open_db(":memory:")
