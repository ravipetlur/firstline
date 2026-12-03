"""Human useful/wrong labels on proposals recorded in the outbox."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from firstline.clock import utcnow
from firstline.store.audit import audit
from firstline.store.db import iso, transaction

REVIEWABLE_OUTCOMES: tuple[str, ...] = ("shadowed", "suggested")
LABELS = ("useful", "wrong")
MAX_REVIEWER = 64
MAX_REASON = 500


@dataclass(frozen=True)
class LabelCounts:
    useful: int
    wrong: int

    @property
    def total(self) -> int:
        return self.useful + self.wrong


class ReviewStore:
    def __init__(self, conn: sqlite3.Connection, *, clock: Callable[[], datetime] = utcnow) -> None:
        self._conn = conn
        self._clock = clock

    def add(
        self,
        outbox_id: int,
        label: str,
        *,
        reviewer: str,
        reason: str | None = None,
        actor: str | None = None,
    ) -> int:
        if label not in LABELS:
            raise ValueError(f"label must be one of {LABELS}, got {label!r}")
        if not reviewer or len(reviewer) > MAX_REVIEWER:
            raise ValueError(f"reviewer must be 1-{MAX_REVIEWER} characters")
        cleaned = reason.strip() if reason is not None else ""
        if len(cleaned) > MAX_REASON:
            raise ValueError(f"reason must be at most {MAX_REASON} characters")
        with transaction(self._conn):
            row = self._conn.execute(
                "SELECT kind, outcome FROM outbox WHERE id=?", (outbox_id,)
            ).fetchone()
            if row is None:
                raise LookupError(f"no outbox row {outbox_id}")
            if row["outcome"] not in REVIEWABLE_OUTCOMES:
                raise ValueError(f"outbox row {outbox_id} is not reviewable")
            kind = str(row["kind"])
            cur = self._conn.execute(
                "INSERT INTO reviews (outbox_id, kind, label, reason, reviewer, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (outbox_id, kind, label, cleaned or None, reviewer, iso(self._clock())),
            )
            audit(
                self._conn,
                actor=actor or reviewer,
                event="review.label",
                detail={
                    "outbox_id": outbox_id,
                    "kind": kind,
                    "label": label,
                    "has_reason": bool(cleaned),
                },
                clock=self._clock,
            )
        assert cur.lastrowid is not None
        return cur.lastrowid

    def counts_by_kind(self) -> dict[str, LabelCounts]:
        """Counts of the latest label per proposal, grouped by proposal kind. A `draft_pr`
        proposal is its ticket revision's pull request: rows a resubmission left for the same
        (source, key, revision) count once, with the latest label among them."""
        rows = self._conn.execute(
            "SELECT kind, SUM(label='useful') AS useful, SUM(label='wrong') AS wrong"
            " FROM reviews WHERE id IN (SELECT MAX(v.id) FROM reviews v"
            " LEFT JOIN outbox o ON o.id = v.outbox_id GROUP BY CASE"
            " WHEN v.kind = 'draft_pr' AND json_extract(o.payload_json, '$.revision') IS NOT NULL"
            " THEN json_array(o.source, o.key, json_extract(o.payload_json, '$.revision'))"
            " ELSE json_array(v.outbox_id) END)"
            " GROUP BY kind"
        ).fetchall()
        return {
            str(r["kind"]): LabelCounts(useful=int(r["useful"]), wrong=int(r["wrong"]))
            for r in rows
        }
