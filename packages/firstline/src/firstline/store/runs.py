"""Run records: one row per job execution."""

from __future__ import annotations

import json
import secrets
import sqlite3
import string
from collections.abc import Callable
from datetime import datetime
from enum import StrEnum
from typing import Any, cast

from firstline.clock import utcnow
from firstline.store.db import iso
from firstline.store.queue import Job


def new_run_id() -> str:
    """26 random lowercase letters (~122 bits). Letters only, so the id inside a note's
    `firstline:run=<id>` footer can never form a digit run the PII scrub reads as a card number."""
    return "".join(secrets.choice(string.ascii_lowercase) for _ in range(26))


class RunStatus(StrEnum):
    DONE = "done"
    SUPERSEDED = "superseded"
    FAILED = "failed"
    REFUSED = "refused"
    SKIPPED = "skipped"  # a gate said no before any work (lane off, kill switch, daily limit)


class RunStore:
    def __init__(self, conn: sqlite3.Connection, *, clock: Callable[[], datetime] = utcnow) -> None:
        self._conn = conn
        self._clock = clock

    def start(self, job: Job, lane: str) -> str:
        run_id = new_run_id()
        self._conn.execute(
            "INSERT INTO runs (run_id, job_id, lane, status, started_at) VALUES (?, ?, ?, ?, ?)",
            (run_id, job.id, lane, "running", iso(self._clock())),
        )
        return run_id

    def finish(self, run_id: str, status: RunStatus, output: dict[str, Any]) -> None:
        self._conn.execute(
            "UPDATE runs SET status=?, output_json=?, finished_at=? WHERE run_id=?",
            (str(status), json.dumps(output, sort_keys=True), iso(self._clock()), run_id),
        )

    def deferral_streak(
        self, job: Job, lane: str, run_id: str, *, reason: str, gave_up: str
    ) -> int:
        """How many of `job`'s `lane` runs other than `run_id` were SKIPPED with the stored
        `reason` since its last run that ended any other way. A FAILED run with the stored
        reason `gave_up` (the job stopped waiting and used an attempt) neither counts nor ends
        the streak."""
        row = self._conn.execute(
            "WITH earlier AS (SELECT rowid AS n, status, COALESCE(CASE WHEN"
            " json_valid(output_json) THEN json_extract(output_json, '$.reason') END, '') AS why"
            " FROM runs WHERE job_id=? AND lane=? AND run_id != ?)"
            " SELECT COUNT(*) AS streak FROM earlier WHERE status=? AND why=?"
            " AND n > COALESCE((SELECT MAX(n) FROM earlier"
            " WHERE NOT ((status=? AND why=?) OR (status=? AND why=?))), 0)",
            (
                job.id,
                lane,
                run_id,
                str(RunStatus.SKIPPED),
                reason,
                str(RunStatus.SKIPPED),
                reason,
                str(RunStatus.FAILED),
                gave_up,
            ),
        ).fetchone()
        return int(row["streak"])

    def latest_output(
        self,
        source: str,
        key: str,
        revision: str,
        *,
        stage: str,
        lane: str,
        status: RunStatus = RunStatus.DONE,
    ) -> dict[str, Any] | None:
        """The stored output of the newest `lane` run with `status` on a job of
        (source, key, revision, stage), or None."""
        row = self._conn.execute(
            "SELECT r.output_json FROM runs r JOIN jobs j ON j.id = r.job_id"
            " WHERE j.source=? AND j.key=? AND j.revision=? AND j.stage=?"
            " AND r.lane=? AND r.status=? ORDER BY r.rowid DESC LIMIT 1",
            (source, key, revision, stage, lane, str(status)),
        ).fetchone()
        if row is None or row["output_json"] is None:
            return None
        value = json.loads(row["output_json"])
        return cast(dict[str, Any], value) if isinstance(value, dict) else None
