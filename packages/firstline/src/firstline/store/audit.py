"""Append-only audit trail."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from datetime import datetime
from typing import Any

from firstline.clock import utcnow
from firstline.store.db import iso


def audit(
    conn: sqlite3.Connection,
    *,
    actor: str,
    event: str,
    detail: dict[str, Any],
    clock: Callable[[], datetime] = utcnow,
) -> None:
    conn.execute(
        "INSERT INTO audit (at, actor, event, detail_json) VALUES (?, ?, ?, ?)",
        (iso(clock()), actor, event, json.dumps(detail, sort_keys=True)),
    )
