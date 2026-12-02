"""Redacted ticket snapshots shown next to proposals in the UI."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from datetime import datetime

from firstline.clock import utcnow
from firstline.store.db import iso, transaction


class CaseSnapshotStore:
    def __init__(self, conn: sqlite3.Connection, *, clock: Callable[[], datetime] = utcnow) -> None:
        self._conn = conn
        self._clock = clock

    def record(
        self,
        *,
        source: str,
        key: str,
        revision: str,
        title: str,
        excerpt: str,
        withheld: str | None = None,
    ) -> None:
        with transaction(self._conn):
            self._conn.execute(
                "INSERT INTO case_snapshots"
                " (source, key, revision, title, excerpt, withheld, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(source, key, revision) DO UPDATE SET title=excluded.title,"
                " excerpt=excluded.excerpt, withheld=excluded.withheld,"
                " created_at=excluded.created_at",
                (source, key, revision, title, excerpt, withheld, iso(self._clock())),
            )
