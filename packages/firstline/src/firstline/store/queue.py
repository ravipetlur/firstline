"""Durable job queue with leases and fencing tokens.

Every claim bumps `fence`. `ack`/`fail`/`defer` act only while the job's fence is still the
row's fence, so a stale worker (lease expired, job reclaimed) can never move or finish a job
another worker now holds.

A queued job with `not_before` in the future is not claimed until then (`defer`, or `enqueue`
with `not_before`): a refusal that cannot succeed sooner waits instead of spinning through its
attempts, and a drain returns when only such jobs are left.

Whoever dead-letters a job (`fail`, or `claim` for a lease that expired at its last attempt)
may pass `on_dead`: it runs inside the same transaction, once per job that died, so what the
caller records about a dead job (the fix lane fails its spec) commits with the dead-letter. A
hook that raises an `Exception` is rolled back to a savepoint, logged and audited
(`queue.on_dead_failed`, the error's type only): the dead-letter still commits, so a broken
hook can never stop the queue from claiming. Anything else (the process dying) rolls the
whole transaction back.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta

from firstline.clock import utcnow
from firstline.store.audit import audit
from firstline.store.db import iso, transaction

log = logging.getLogger(__name__)


def _iso_aware(dt: datetime) -> str:
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError("a not-before time must be timezone-aware")
    return iso(dt)


@dataclass(frozen=True)
class Job:
    id: int
    source: str
    key: str
    revision: str
    stage: str
    attempts: int
    fence: int


OnDead = Callable[[Job], None]
"""Called inside the dead-letter's transaction for each job that died."""


def _job(row: sqlite3.Row) -> Job:
    return Job(
        id=row["id"],
        source=row["source"],
        key=row["key"],
        revision=row["revision"],
        stage=row["stage"],
        attempts=row["attempts"],
        fence=row["fence"],
    )


class JobQueue:
    def __init__(
        self,
        conn: sqlite3.Connection,
        *,
        max_attempts: int = 5,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self._conn = conn
        self._max_attempts = max_attempts
        self._clock = clock

    def enqueue(
        self,
        source: str,
        key: str,
        revision: str,
        stage: str = "triage",
        *,
        not_before: datetime | None = None,
    ) -> bool:
        """Add a job (not claimable before `not_before` when given); returns False if
        (source, key, revision, stage) already exists."""
        cur = self._conn.execute(
            "INSERT INTO jobs (source, key, revision, stage, created_at, not_before)"
            " VALUES (?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(source, key, revision, stage) DO NOTHING",
            (
                source,
                key,
                revision,
                stage,
                iso(self._clock()),
                None if not_before is None else _iso_aware(not_before),
            ),
        )
        return cur.rowcount == 1

    def claim(
        self,
        worker_id: str,
        lease_seconds: int = 300,
        *,
        stage_limits: Mapping[str, int] | None = None,
        stages: Collection[str] | None = None,
        on_dead: OnDead | None = None,
    ) -> Job | None:
        """Lease the oldest queued (or lease-expired) job, or return None.

        `stage_limits` caps concurrency per stage: a stage already holding that many live
        (unexpired) leases is skipped, so later jobs of other stages can still be claimed.
        `stages`, when given, limits the claim to jobs of those stages (none: nothing).
        `on_dead` runs, in this claim's transaction, for each expired lease it dead-letters.
        """
        with transaction(self._conn):
            now = self._clock()
            now_s = iso(now)
            expires = iso(now + timedelta(seconds=lease_seconds))
            # A job whose lease expired after exhausting its attempts is dead-lettered
            # rather than reclaimed forever (e.g. a poison job that crashes its worker).
            dead = self._conn.execute(
                "UPDATE jobs SET state='dead', lease_owner=NULL,"
                " last_error='lease expired after max attempts'"
                " WHERE state='leased' AND lease_expires_at < ? AND attempts >= ?"
                " RETURNING id, source, key, revision, stage, attempts, fence",
                (now_s, self._max_attempts),
            ).fetchall()
            if on_dead is not None:
                for r in dead:
                    self._on_dead(on_dead, _job(r))
            capped = ""
            capped_args: list[object] = []
            for stage, limit in (stage_limits or {}).items():
                capped += (
                    " AND NOT (stage = ? AND (SELECT COUNT(*) FROM jobs WHERE state='leased'"
                    " AND stage = ? AND lease_expires_at > ?) >= ?)"
                )
                capped_args += [stage, stage, now_s, limit]
            if stages is not None:
                names = sorted(set(stages))
                capped += f" AND stage IN ({','.join('?' for _ in names)})" if names else " AND 0"
                capped_args += names
            row = self._conn.execute(
                "UPDATE jobs SET state='leased', attempts=attempts+1, fence=fence+1,"
                " lease_owner=?, lease_expires_at=?, not_before=NULL"
                " WHERE id = (SELECT id FROM jobs WHERE ((state='queued'"
                " AND (not_before IS NULL OR not_before <= ?))"
                " OR (state='leased' AND lease_expires_at < ?))" + capped + " ORDER BY id LIMIT 1)"
                " RETURNING id, source, key, revision, stage, attempts, fence",
                (worker_id, expires, now_s, now_s, *capped_args),
            ).fetchone()
        return None if row is None else _job(row)

    def ack(self, job: Job) -> bool:
        """Mark done. No-op (False) unless the job's fence is still current in the row."""
        cur = self._conn.execute(
            "UPDATE jobs SET state='done', lease_owner=NULL, lease_expires_at=NULL"
            " WHERE id=? AND fence=? AND state='leased'",
            (job.id, job.fence),
        )
        return cur.rowcount == 1

    def fail(self, job: Job, error: str, *, retryable: bool, on_dead: OnDead | None = None) -> bool:
        """Release a failed job: queued again while retryable and attempts remain, else dead.
        No-op (False) unless the fence is still current. `on_dead` runs in the same
        transaction when the job died."""
        with transaction(self._conn):
            row = self._conn.execute(
                "UPDATE jobs SET state = CASE WHEN ? AND attempts < ? THEN 'queued'"
                " ELSE 'dead' END, last_error=?, lease_owner=NULL, lease_expires_at=NULL"
                " WHERE id=? AND fence=? AND state='leased' RETURNING state",
                (1 if retryable else 0, self._max_attempts, error, job.id, job.fence),
            ).fetchone()
            if row is not None and row["state"] == "dead" and on_dead is not None:
                self._on_dead(on_dead, job)
        return row is not None

    def _on_dead(self, on_dead: OnDead, job: Job) -> None:
        """Run the hook inside the open transaction, behind a savepoint: its failure undoes
        only its own writes and is recorded (type name only: messages can carry ticket
        text), and the dead-letter commits all the same."""
        self._conn.execute("SAVEPOINT on_dead")
        try:
            on_dead(job)
        except Exception as exc:
            self._conn.execute("ROLLBACK TO on_dead")
            self._conn.execute("RELEASE on_dead")
            log.error("dead-letter hook failed for job %s (%s)", job.id, type(exc).__name__)
            audit(
                self._conn,
                actor="queue",
                event="queue.on_dead_failed",
                detail={"job_id": job.id, "stage": job.stage, "error": type(exc).__name__},
                clock=self._clock,
            )
            return
        self._conn.execute("RELEASE on_dead")

    def defer(self, job: Job, until: datetime, reason: str) -> bool:
        """Queue the job again, not claimable before `until`, giving back the attempt its claim
        used: a refusal that cannot succeed sooner (a kill switch, a daily cap) never runs the
        job out of attempts. No-op (False) unless the fence is still current."""
        cur = self._conn.execute(
            "UPDATE jobs SET state='queued', attempts=MAX(attempts - 1, 0), last_error=?,"
            " lease_owner=NULL, lease_expires_at=NULL, not_before=?"
            " WHERE id=? AND fence=? AND state='leased'",
            (reason, _iso_aware(until), job.id, job.fence),
        )
        return cur.rowcount == 1

    def renew(self, job: Job, lease_seconds: int = 300) -> bool:
        """Extend the lease from now. No-op (False) unless the job is still leased with this
        fence; a lapsed lease nobody reclaimed can still be renewed."""
        cur = self._conn.execute(
            "UPDATE jobs SET lease_expires_at=? WHERE id=? AND fence=? AND state='leased'",
            (iso(self._clock() + timedelta(seconds=lease_seconds)), job.id, job.fence),
        )
        return cur.rowcount == 1

    def is_current(self, job: Job) -> bool:
        """True only while the job is leased with this fence and the lease has not expired."""
        row = self._conn.execute(
            "SELECT 1 FROM jobs WHERE id=? AND state='leased' AND fence=? AND lease_expires_at > ?",
            (job.id, job.fence, iso(self._clock())),
        ).fetchone()
        return row is not None

    def rearm(self, source: str, key: str, revision: str, stage: str) -> bool:
        """Queue a finished (`done` or `dead`) job again with a fresh attempt budget; False when
        there is no such job or it is still queued or leased."""
        cur = self._conn.execute(
            "UPDATE jobs SET state='queued', attempts=0, last_error=NULL, lease_owner=NULL,"
            " lease_expires_at=NULL, not_before=NULL"
            " WHERE source=? AND key=? AND revision=? AND stage=? AND state IN ('done', 'dead')",
            (source, key, revision, stage),
        )
        return cur.rowcount == 1

    def requeue_dead(self) -> int:
        """Return every dead job to the queue with a fresh attempt budget."""
        cur = self._conn.execute(
            "UPDATE jobs SET state='queued', attempts=0, last_error=NULL, not_before=NULL"
            " WHERE state='dead'"
        )
        return cur.rowcount
