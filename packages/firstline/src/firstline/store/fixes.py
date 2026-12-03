"""Fix specs: status tracking, approvals and the one-open-fix-per-ticket rule.

No spec stays in a blocking status with no way forward: a pending spec nobody decides, and a
built change nobody can or does open, expire after the TTL (`expire_pending`, `expire_built`);
an approver can withdraw any blocking spec but an opened one (`withdraw`); and the worker
fails an approved spec whose build job is dead-lettered (`engine.worker`).
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any

from firstline.clock import utcnow
from firstline.store.audit import audit
from firstline.store.db import iso, transaction
from firstline.store.queue import JobQueue


class FixStatus(StrEnum):
    PENDING = "pending"
    INVALID = "invalid"
    APPROVED = "approved"
    REJECTED = "rejected"
    SUPERSEDED = "superseded"
    EXPIRED = "expired"
    BUILDING = "building"
    BUILT = "built"
    FAILED = "failed"
    OPENED = "opened"
    WITHDRAWN = "withdrawn"


# A spec in one of these statuses blocks drafting another for the same ticket.
BLOCKING: frozenset[FixStatus] = frozenset(
    {
        FixStatus.PENDING,
        FixStatus.APPROVED,
        FixStatus.BUILDING,
        FixStatus.BUILT,
        FixStatus.OPENED,
        FixStatus.REJECTED,
    }
)


# What an approver may withdraw: every blocking status but opened (a pull request exists).
WITHDRAWABLE: frozenset[FixStatus] = BLOCKING - {FixStatus.OPENED}
# The `draft_pr` outcomes of a built change that nothing will ever open by itself: never sent
# (shadow, off) or waiting for a click (suggest).
UNOPENED_OUTCOMES: tuple[str, ...] = ("shadowed", "off", "suggested")


class FixStateError(Exception):
    """The spec is not in a state that allows the requested change."""


@dataclass(frozen=True)
class Withdrawal:
    approver: str
    from_status: FixStatus
    at: str
    reason: str | None = None


@dataclass(frozen=True)
class FixSpecRow:
    id: int
    source: str
    key: str
    revision: str
    run_id: str
    repo: str
    status: FixStatus
    spec: dict[str, Any]
    reasons: list[str]
    decided_by: str | None
    decided_at: str | None
    reason: str | None
    build_run_id: str | None
    outbox_id: int | None
    created_at: str
    updated_at: str


def _row(r: sqlite3.Row) -> FixSpecRow:
    return FixSpecRow(
        id=r["id"],
        source=r["source"],
        key=r["key"],
        revision=r["revision"],
        run_id=r["run_id"],
        repo=r["repo"],
        status=FixStatus(r["status"]),
        spec=json.loads(r["spec_json"]),
        reasons=json.loads(r["reasons_json"]),
        decided_by=r["decided_by"],
        decided_at=r["decided_at"],
        reason=r["reason"],
        build_run_id=r["build_run_id"],
        outbox_id=r["outbox_id"],
        created_at=r["created_at"],
        updated_at=r["updated_at"],
    )


def _marks(items: Collection[FixStatus]) -> str:
    return ",".join("?" for _ in items)


class FixStore:
    def __init__(self, conn: sqlite3.Connection, *, clock: Callable[[], datetime] = utcnow) -> None:
        self._conn = conn
        self._clock = clock

    def add(
        self,
        *,
        source: str,
        key: str,
        revision: str,
        run_id: str,
        repo: str,
        status: FixStatus,
        spec: dict[str, Any],
        reasons: Sequence[str] = (),
    ) -> int:
        now = iso(self._clock())
        cur = self._conn.execute(
            "INSERT INTO fix_specs (source, key, revision, run_id, repo, status, spec_json,"
            " reasons_json, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                source,
                key,
                revision,
                run_id,
                repo,
                status.value,
                json.dumps(spec, sort_keys=True),
                json.dumps(list(reasons)),
                now,
                now,
            ),
        )
        assert cur.lastrowid is not None
        return cur.lastrowid

    def get(self, spec_id: int) -> FixSpecRow | None:
        r = self._conn.execute("SELECT * FROM fix_specs WHERE id=?", (spec_id,)).fetchone()
        return _row(r) if r is not None else None

    def for_revision(self, source: str, key: str, revision: str) -> FixSpecRow | None:
        r = self._conn.execute(
            "SELECT * FROM fix_specs WHERE source=? AND key=? AND revision=?"
            " ORDER BY id DESC LIMIT 1",
            (source, key, revision),
        ).fetchone()
        return _row(r) if r is not None else None

    def blocking(self, source: str, key: str) -> FixSpecRow | None:
        r = self._conn.execute(
            "SELECT * FROM fix_specs WHERE source=? AND key=?"
            f" AND status IN ({_marks(BLOCKING)}) ORDER BY id DESC LIMIT 1",
            (source, key, *(s.value for s in BLOCKING)),
        ).fetchone()
        return _row(r) if r is not None else None

    def transition(
        self,
        spec_id: int,
        to: FixStatus,
        *,
        expect: Collection[FixStatus],
        build_run_id: str | None = None,
        outbox_id: int | None = None,
        reasons: Sequence[str] | None = None,
    ) -> bool:
        """Move to `to` only while the status is in `expect`; False if it was not. `reasons`,
        when given, replace the stored ones (why a build failed, say)."""
        if not expect:
            return False
        cur = self._conn.execute(
            "UPDATE fix_specs SET status=?, updated_at=?,"
            " build_run_id=COALESCE(?, build_run_id), outbox_id=COALESCE(?, outbox_id),"
            " reasons_json=COALESCE(?, reasons_json)"
            f" WHERE id=? AND status IN ({_marks(expect)})",
            (
                to.value,
                iso(self._clock()),
                build_run_id,
                outbox_id,
                None if reasons is None else json.dumps(list(reasons)),
                spec_id,
                *(s.value for s in expect),
            ),
        )
        return cur.rowcount == 1

    def set_outbox(self, spec_id: int, outbox_id: int) -> bool:
        """Point the spec at its `draft_pr` outbox row; True when exactly one row changed."""
        cur = self._conn.execute(
            "UPDATE fix_specs SET outbox_id=?, updated_at=? WHERE id=?",
            (outbox_id, iso(self._clock()), spec_id),
        )
        return cur.rowcount == 1

    def _decide(
        self, spec_id: int, to: FixStatus, approver: str, reason: str | None
    ) -> sqlite3.Row:
        """Move a pending spec to `to`, recording who decided; raises if not pending."""
        now = iso(self._clock())
        row = self._conn.execute(
            "UPDATE fix_specs SET status=?, decided_by=?, decided_at=?, reason=?, updated_at=?"
            " WHERE id=? AND status='pending' RETURNING source, key, revision, repo",
            (to.value, approver, now, reason, now, spec_id),
        ).fetchone()
        if row is None:
            raise FixStateError("spec is no longer pending")
        return row

    def approve(
        self, spec_id: int, approver: str, queue: JobQueue, *, actor: str | None = None
    ) -> None:
        with transaction(self._conn):
            row = self._decide(spec_id, FixStatus.APPROVED, approver, None)
            if not queue.enqueue(row["source"], row["key"], row["revision"], stage="fix_build"):
                raise FixStateError("a build job already exists for this spec")
            audit(
                self._conn,
                actor=actor or f"ui:{approver}",
                event="fix.approved",
                detail={"spec_id": spec_id, "approver": approver, "repo": row["repo"]},
                clock=self._clock,
            )

    def reject(self, spec_id: int, approver: str, reason: str | None) -> None:
        with transaction(self._conn):
            self._decide(spec_id, FixStatus.REJECTED, approver, reason)
            audit(
                self._conn,
                actor=f"ui:{approver}",
                event="fix.rejected",
                detail={"spec_id": spec_id, "approver": approver, "has_reason": bool(reason)},
                clock=self._clock,
            )

    def expire_pending(self, ttl: timedelta) -> int:
        cutoff = iso(self._clock() - ttl)
        with transaction(self._conn):
            rows = self._conn.execute(
                "UPDATE fix_specs SET status='expired', updated_at=?"
                " WHERE status='pending' AND created_at < ? RETURNING id",
                (iso(self._clock()), cutoff),
            ).fetchall()
            for r in rows:
                audit(
                    self._conn,
                    actor="system",
                    event="fix.expired",
                    detail={"spec_id": r["id"]},
                    clock=self._clock,
                )
        return len(rows)

    def expire_built(self, ttl: timedelta) -> int:
        """Expire built changes nobody opened within `ttl`: the spec's `draft_pr` row was
        never sent (shadow, off) or waits for a click (suggest), and no `fix_pr` job is
        queued or running, and no `draft_pr` row of the revision may have reached the host
        (`uncertain`, `posting`: only a write attempt's `find_pr` settles those). The clock
        starts at the later of the spec's last change and the last "Open draft PR" click (a
        click whose job ended unopened restarts it)."""
        now = iso(self._clock())
        cutoff = iso(self._clock() - ttl)
        marks = ",".join("?" for _ in UNOPENED_OUTCOMES)
        with transaction(self._conn):
            rows = self._conn.execute(
                "UPDATE fix_specs SET status='expired', updated_at=? WHERE id IN ("
                " SELECT f.id FROM fix_specs f JOIN outbox o ON o.id = f.outbox_id"
                f" WHERE f.status='built' AND o.outcome IN ({marks})"
                " AND MAX(f.updated_at, COALESCE((SELECT a.created_at FROM fix_approvals a"
                "   WHERE a.outbox_id = f.outbox_id), '')) < ?"
                " AND NOT EXISTS (SELECT 1 FROM jobs j WHERE j.source = f.source"
                "   AND j.key = f.key AND j.revision = f.revision AND j.stage = 'fix_pr'"
                "   AND j.state IN ('queued', 'leased'))"
                " AND NOT EXISTS (SELECT 1 FROM outbox u WHERE u.kind = 'draft_pr'"
                "   AND u.source = f.source AND u.key = f.key"
                "   AND json_extract(u.payload_json, '$.revision') = f.revision"
                "   AND u.outcome IN ('uncertain', 'posting'))"
                ") AND status='built' RETURNING id",
                (now, *UNOPENED_OUTCOMES, cutoff),
            ).fetchall()
            for r in rows:
                audit(
                    self._conn,
                    actor="system",
                    event="fix.expired",
                    detail={"spec_id": r["id"], "from": FixStatus.BUILT.value},
                    clock=self._clock,
                )
        return len(rows)

    def _live_job(self, row: sqlite3.Row, stage: str) -> bool:
        """A job of `stage` for the spec's revision holds an unexpired lease right now."""
        found = self._conn.execute(
            "SELECT 1 FROM jobs WHERE source=? AND key=? AND revision=? AND stage=?"
            " AND state='leased' AND lease_expires_at > ?",
            (row["source"], row["key"], row["revision"], stage, iso(self._clock())),
        ).fetchone()
        return found is not None

    def withdraw(
        self,
        spec_id: int,
        approver: str,
        *,
        reason: str | None = None,
        actor: str | None = None,
    ) -> FixStatus:
        """An approver withdraws a spec that cannot or should not go on: any blocking status
        but `opened` becomes `withdrawn` (not blocking), recorded in `fix_withdrawals` (with
        the optional `reason`) and audited as `fix.withdrawn`. Refused, whatever the status,
        while the revision's `fix_build` job holds a live lease (it builds, and in auto it
        opens the PR itself under that lease) or its `fix_pr` job does (a pull request may be
        opening). Returns the status the spec left."""
        with transaction(self._conn):
            row = self._conn.execute(
                "SELECT id, source, key, revision, status FROM fix_specs WHERE id=?", (spec_id,)
            ).fetchone()
            if row is None:
                raise FixStateError("no such spec")
            status = FixStatus(row["status"])
            if status not in WITHDRAWABLE:
                raise FixStateError(f"a spec that is {status.value} cannot be withdrawn")
            if self._live_job(row, "fix_build"):
                raise FixStateError("the build is running; withdraw it once it ends")
            if self._live_job(row, "fix_pr"):
                raise FixStateError("the pull request is being opened")
            now = iso(self._clock())
            cur = self._conn.execute(
                "UPDATE fix_specs SET status='withdrawn', updated_at=? WHERE id=? AND status=?",
                (now, spec_id, status.value),
            )
            if cur.rowcount != 1:
                raise FixStateError("that spec changed meanwhile")
            self._conn.execute(
                "INSERT INTO fix_withdrawals (spec_id, from_status, approver, reason, created_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (spec_id, status.value, approver, reason, now),
            )
            audit(
                self._conn,
                actor=actor or f"ui:{approver}",
                event="fix.withdrawn",
                detail={
                    "spec_id": spec_id,
                    "approver": approver,
                    "from": status.value,
                    "has_reason": bool(reason),
                },
                clock=self._clock,
            )
        return status

    def withdrawal(self, spec_id: int) -> Withdrawal | None:
        r = self._conn.execute(
            "SELECT approver, from_status, reason, created_at FROM fix_withdrawals WHERE spec_id=?",
            (spec_id,),
        ).fetchone()
        if r is None:
            return None
        return Withdrawal(
            approver=str(r["approver"]),
            from_status=FixStatus(r["from_status"]),
            at=str(r["created_at"]),
            reason=None if r["reason"] is None else str(r["reason"]),
        )

    def approve_pr(self, outbox_id: int, approver: str, queue: JobQueue) -> None:
        """Record the "Open draft PR" click on a built spec's suggested row and queue `fix_pr`.

        A click after an earlier `fix_pr` job ended without opening the PR (the spec is still
        built: the approver was removed, the mirror lost the base commit, the job died) takes
        that job's place: the approval names the new approver and the finished job is queued
        again. While the job waits or runs, a further click is refused."""
        with transaction(self._conn):
            r = self._conn.execute(
                "SELECT id, source, key, revision FROM fix_specs"
                " WHERE outbox_id=? AND status='built' ORDER BY id DESC LIMIT 1",
                (outbox_id,),
            ).fetchone()
            if r is None:
                raise FixStateError("spec is not built")
            args: tuple[str, str, str] = (r["source"], r["key"], r["revision"])
            now = iso(self._clock())
            if self.pr_approver(outbox_id) is None:
                try:
                    self._conn.execute(
                        "INSERT INTO fix_approvals (outbox_id, approver, created_at)"
                        " VALUES (?, ?, ?)",
                        (outbox_id, approver, now),
                    )
                except sqlite3.IntegrityError as exc:
                    raise FixStateError("pull request already approved") from exc
                if not (queue.enqueue(*args, stage="fix_pr") or queue.rearm(*args, stage="fix_pr")):
                    raise FixStateError("a pull request job already exists for this spec")
            else:
                if not queue.rearm(*args, stage="fix_pr"):
                    raise FixStateError("pull request already approved")
                self._conn.execute(
                    "UPDATE fix_approvals SET approver=?, created_at=? WHERE outbox_id=?",
                    (approver, now, outbox_id),
                )
            audit(
                self._conn,
                actor=f"ui:{approver}",
                event="fix.pr_approved",
                detail={"spec_id": r["id"], "outbox_id": outbox_id, "approver": approver},
                clock=self._clock,
            )

    def pr_approver(self, outbox_id: int) -> str | None:
        r = self._conn.execute(
            "SELECT approver FROM fix_approvals WHERE outbox_id=?", (outbox_id,)
        ).fetchone()
        return str(r["approver"]) if r is not None else None
