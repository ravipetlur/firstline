from datetime import UTC, datetime

from firstline.store import open_db
from firstline.store.cases import CaseSnapshotStore

NOW = datetime(2026, 12, 2, 10, 0, tzinfo=UTC)


def test_record_upserts_snapshot() -> None:
    conn = open_db(":memory:")
    store = CaseSnapshotStore(conn, clock=lambda: NOW)
    store.record(source="jira", key="ACME-1", revision="r1", title="Old", excerpt="e1")
    store.record(
        source="jira", key="ACME-1", revision="r1", title="New", excerpt="e2", withheld="pii"
    )
    rows = conn.execute("SELECT * FROM case_snapshots").fetchall()
    assert len(rows) == 1
    assert rows[0]["title"] == "New"
    assert rows[0]["excerpt"] == "e2"
    assert rows[0]["withheld"] == "pii"
