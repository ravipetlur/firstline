"""Small helpers shared by the UI query modules: tolerant JSON/text readers and the spend rule."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, cast

from firstline.autonomy import ActionKind
from firstline.store.reviews import REVIEWABLE_OUTCOMES

_KINDS: tuple[str, ...] = tuple(kind.value for kind in ActionKind)
_REVIEWABLE = (
    f"o.outcome IN ({', '.join('?' for _ in REVIEWABLE_OUTCOMES)})"
    f" AND o.kind IN ({', '.join('?' for _ in _KINDS)})"
    # A fix is reviewed on its spec's own draft_pr row (rows a resubmission left are not), and
    # not once an approver withdrew the fix.
    " AND (o.kind != 'draft_pr' OR EXISTS (SELECT 1 FROM fix_specs f WHERE f.outbox_id = o.id"
    " AND f.status != 'withdrawn'))"
)
_UNLABELLED = "NOT EXISTS (SELECT 1 FROM reviews v WHERE v.outbox_id = o.id)"
PENDING = f"{_REVIEWABLE} AND {_UNLABELLED}"
"""The inbox's rule for a proposal waiting for a label (outbox alias `o`); the status strip
counts with it."""
PENDING_ARGS: tuple[str, ...] = (*REVIEWABLE_OUTCOMES, *_KINDS)
QUEUED = (
    f"{_REVIEWABLE} AND ({_UNLABELLED} OR (? AND o.kind = 'draft_pr' AND o.outcome = 'suggested'"
    " AND EXISTS (SELECT 1 FROM fix_specs f WHERE f.outbox_id = o.id AND f.status = 'built')))"
)
"""What the inbox queue holds: every pending proposal and, when the bound flag is true
(`draft_pr` is in suggest), a labelled `suggested` built change that is not opened yet: it
stays until its draft PR opens (or the spec fails, expires or is withdrawn)."""


def queued_args(keep_openable: bool) -> tuple[object, ...]:
    return (*PENDING_ARGS, 1 if keep_openable else 0)


_SQL_CHUNK = 500  # stays under SQLite's bound-parameter limit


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


def spend_by_run(conn: sqlite3.Connection, run_ids: Iterable[str]) -> dict[str, Decimal]:
    """Ledger spend per run: settled rows count `actual_usd`, open reservations `est_usd`,
    released reservations nothing (the rule `Ledger.spent` and the status strip use)."""
    ids = sorted(set(run_ids))
    spent: dict[str, Decimal] = {}
    for start in range(0, len(ids), _SQL_CHUNK):
        chunk = ids[start : start + _SQL_CHUNK]
        marks = ", ".join("?" for _ in chunk)
        for row in conn.execute(
            f"SELECT run_id, status, est_usd, actual_usd FROM ledger WHERE run_id IN ({marks})"
            " AND status IN ('reserved', 'settled')",
            chunk,
        ):
            run_id = str(row["run_id"])
            spent[run_id] = spent.get(run_id, Decimal(0)) + row_spend(
                row["status"], row["est_usd"], row["actual_usd"]
            )
    return spent


@dataclass(frozen=True)
class SnapshotText:
    """The redacted ticket text kept for the UI: None when no snapshot was stored for the
    revision (or it was withheld by the leak check)."""

    title: str | None
    excerpt: str | None
    withheld: bool


def snapshot_text(conn: sqlite3.Connection, source: str, key: str, revision: str) -> SnapshotText:
    row = conn.execute(
        "SELECT title, excerpt, withheld FROM case_snapshots"
        " WHERE source = ? AND key = ? AND revision = ?",
        (source, key, revision),
    ).fetchone()
    if row is None:
        return SnapshotText(title=None, excerpt=None, withheld=False)
    if row["withheld"]:
        return SnapshotText(title=None, excerpt=None, withheld=True)
    return SnapshotText(
        title=as_text(row["title"]) or None, excerpt=as_text(row["excerpt"]), withheld=False
    )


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
