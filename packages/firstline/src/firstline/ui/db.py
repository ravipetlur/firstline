"""SQLite access for the UI: one short-lived connection per request, never migrating."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from firstline.store.db import open_db


def ensure_schema(path: Path) -> None:
    """Create or migrate the database once at startup (WAL, all migrations), then close."""
    open_db(path).close()


def connect(path: Path) -> sqlite3.Connection:
    """A plain autocommit connection: Row factory, 5 s busy timeout, foreign keys on.

    No migrations run here; `ensure_schema` did that before the server started.
    """
    conn = sqlite3.connect(str(path), isolation_level=None, timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn
