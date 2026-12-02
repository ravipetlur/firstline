"""Connection setup, migrations and small time/transaction helpers."""

from __future__ import annotations

import re
import sqlite3
import time
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from importlib import resources
from pathlib import Path


def iso(dt: datetime) -> str:
    """Fixed-width UTC ISO-8601 string; lexicographic order equals time order."""
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


@contextmanager
def transaction(conn: sqlite3.Connection) -> Generator[sqlite3.Connection]:
    """BEGIN IMMEDIATE ... COMMIT (ROLLBACK on error). Joins an open transaction."""
    if conn.in_transaction:
        yield conn
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def _migrations() -> list[tuple[int, str]]:
    found: list[tuple[int, str]] = []
    for entry in resources.files("firstline.store").joinpath("migrations").iterdir():
        match = re.fullmatch(r"(\d+)_.*\.sql", entry.name)
        if match:
            found.append((int(match.group(1)), entry.read_text(encoding="utf-8")))
    return sorted(found)


def _enable_wal(conn: sqlite3.Connection) -> None:
    """Switching a fresh file to WAL can fail with 'locked' under concurrent opens without
    consulting the busy handler, so retry briefly."""
    deadline = time.monotonic() + 5.0
    while True:
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            return
        except sqlite3.OperationalError:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.01)


def open_db(path: Path | str) -> sqlite3.Connection:
    """Open the database (WAL, busy_timeout, foreign keys) and apply pending migrations.

    The connection is in autocommit mode; callers use `transaction()` for multi-statement
    atomicity.
    """
    conn = sqlite3.connect(str(path), isolation_level=None, timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")
    _enable_wal(conn)
    conn.execute("PRAGMA foreign_keys=ON")
    for version, sql in _migrations():
        _apply(conn, version, sql)
    return conn


def _statements(sql: str) -> Iterator[str]:
    buf = ""
    for line in sql.splitlines(keepends=True):
        buf += line
        if sqlite3.complete_statement(buf):
            yield buf
            buf = ""
    if buf.strip():
        yield buf


def _apply(conn: sqlite3.Connection, version: int, sql: str) -> None:
    """Apply one migration atomically; the version is re-read under the write lock so two
    processes opening a fresh file cannot both apply it. Rolls back on any failure.

    Foreign keys are off while a migration runs (SQLite ignores that pragma inside a
    transaction) so tables can be rebuilt; they are re-checked before commit."""
    conn.execute("PRAGMA foreign_keys=OFF")
    try:
        _apply_locked(conn, version, sql)
    finally:
        conn.execute("PRAGMA foreign_keys=ON")


def _apply_locked(conn: sqlite3.Connection, version: int, sql: str) -> None:
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER PRIMARY KEY)")
        row = conn.execute("SELECT MAX(version) AS v FROM schema_version").fetchone()
        if version > (row["v"] or 0):
            for stmt in _statements(sql):
                conn.execute(stmt)
            conn.execute("INSERT INTO schema_version VALUES (?)", (version,))
            if conn.execute("PRAGMA foreign_key_check").fetchall():
                raise sqlite3.IntegrityError(f"migration {version} left dangling foreign keys")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")
