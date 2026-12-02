"""Small helpers shared by the UI query modules: tolerant JSON/text readers and the spend rule."""

from __future__ import annotations

import json
import sqlite3
from decimal import Decimal, InvalidOperation
from typing import Any, cast

from firstline.autonomy import ActionKind
from firstline.store.reviews import REVIEWABLE_OUTCOMES

_KINDS: tuple[str, ...] = tuple(kind.value for kind in ActionKind)
PENDING = (
    f"o.outcome IN ({', '.join('?' for _ in REVIEWABLE_OUTCOMES)})"
    f" AND o.kind IN ({', '.join('?' for _ in _KINDS)})"
    " AND NOT EXISTS (SELECT 1 FROM reviews v WHERE v.outbox_id = o.id)"
)
"""The inbox's rule for a pending proposal (outbox alias `o`); the status strip counts with it."""
PENDING_ARGS: tuple[str, ...] = (*REVIEWABLE_OUTCOMES, *_KINDS)


def pending_count(conn: sqlite3.Connection) -> int:
    row = conn.execute(f"SELECT COUNT(*) FROM outbox o WHERE {PENDING}", PENDING_ARGS).fetchone()
    return int(row[0]) if row is not None else 0


def to_decimal(value: object) -> Decimal:
    """A TEXT amount as an exact Decimal (empty or unreadable counts as zero)."""
    if value is None:
        return Decimal(0)
    try:
        return Decimal(str(value))
    except InvalidOperation:
        return Decimal(0)


def row_spend(status: object, est_usd: object, actual_usd: object) -> Decimal:
    """The spend rule, in one place (the one `Ledger.spent` uses): a settled row counts what it
    cost (`actual_usd`), an open reservation its estimate (`est_usd`), a released one nothing."""
    if status == "settled":
        return to_decimal(actual_usd)
    if status == "reserved":
        return to_decimal(est_usd)
    return Decimal(0)


def load_json(text: object) -> dict[str, Any]:
    """A JSON object stored as text; anything else reads as `{}`."""
    if not isinstance(text, str | bytes):
        return {}
    try:
        return as_dict(json.loads(text))
    except ValueError:
        return {}


def as_dict(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    return {str(k): v for k, v in cast("dict[object, Any]", value).items()}


def as_list(value: object) -> list[object]:
    return list(cast("list[object]", value)) if isinstance(value, list) else []


def as_text(value: object) -> str:
    return "" if value is None else str(value)


def as_lines(value: object) -> list[str]:
    if isinstance(value, list):
        return [as_text(item) for item in cast("list[object]", value) if item is not None]
    return [] if value is None else [as_text(value)]
