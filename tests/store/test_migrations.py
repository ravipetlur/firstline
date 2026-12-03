import sqlite3
from importlib import resources
from pathlib import Path

import pytest

from firstline.store import db, open_db


def test_migration_versions_are_unique() -> None:
    versions: list[int] = []
    for entry in resources.files("firstline.store").joinpath("migrations").iterdir():
        prefix, _, _ = entry.name.partition("_")
        if entry.name.endswith(".sql") and prefix.isdigit():
            versions.append(int(prefix))
    assert len(versions) == len(set(versions))


def test_fresh_db_has_ui_tables() -> None:
    conn = open_db(":memory:")
    names = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"reviews", "case_snapshots"} <= names
    # 001 initial, 002 stages, 003 UI reviews, 004 fix lane
    assert conn.execute("SELECT MAX(version) AS v FROM schema_version").fetchone()["v"] == 4


def _fk(conn: sqlite3.Connection) -> int:
    return conn.execute("PRAGMA foreign_keys").fetchone()[0]


def _tables(conn: sqlite3.Connection) -> set[str]:
    return {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _version(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT MAX(version) AS v FROM schema_version").fetchone()["v"]


def test_foreign_keys_on_after_open_db(tmp_path: Path) -> None:
    # Migrations run with foreign keys off; the runner must turn them back on.
    conn = open_db(tmp_path / "f.db")
    assert _fk(conn) == 1
    conn.close()
    reopened = open_db(tmp_path / "f.db")  # nothing pending: still on
    assert _fk(reopened) == 1


@pytest.mark.parametrize(
    ("sql", "error"),
    [
        # fails part way: the table it created must not survive
        ("CREATE TABLE half_done (id INTEGER);\nSELECT * FROM no_such_table;\n", "no such table"),
        # leaves a dangling foreign key: refused before commit
        (
            "CREATE TABLE parent_t (id INTEGER PRIMARY KEY);\n"
            "CREATE TABLE child_t (pid INTEGER REFERENCES parent_t(id));\n"
            "INSERT INTO child_t VALUES (5);\n",
            "dangling foreign keys",
        ),
    ],
)
def test_failed_migration_rolls_back_and_foreign_keys_stay_on(
    tmp_path: Path, sql: str, error: str
) -> None:
    conn = open_db(tmp_path / "f.db")
    before_tables, before_version = _tables(conn), _version(conn)
    with pytest.raises(sqlite3.DatabaseError, match=error):
        db._apply(conn, 999, sql)  # pyright: ignore[reportPrivateUsage]
    assert _fk(conn) == 1
    assert not conn.in_transaction
    assert _tables(conn) == before_tables
    assert _version(conn) == before_version
