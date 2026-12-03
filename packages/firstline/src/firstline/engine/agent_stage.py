"""The skeleton the fix stages share around one agent run.

`AgentStage` holds what `fix_spec` and `fix_build` do the same way, the investigate stage's
rules (investigate keeps its own copy):

- `run`: extends the lease to the stage's lease, never reviving a lapsed one (a lost lease
  before the start is a retryable error), records the run, lends the Redactor to the worker,
  and stores the outcome. A failure after the agent was called (`Progress.spent`) is never
  retried: a retry would pay for a second run of the same job. A deferral where nothing was
  spent (a retryable error naming its `retry_at`) is recorded SKIPPED, reason
  `deferred: <why>`, not FAILED.
- `admit`: the kill switch (the config's `safety.kill_switch` or the settings switch), then
  the stage's daily cap (runs with a settled or open reservation today: a released one, a
  deferral that spent nothing, uses no slot), then the reservation of the stage's own per-run
  cap (day and month caps still apply).
- `refusal_retry`: when a refused run can next succeed: the kill switch KILL_SWITCH_RETRY on,
  doubling for each consecutive kill-switch deferral of the same job up to
  KILL_SWITCH_MAX_RETRY (`kill_switch_retry`, which other waits with nothing to do but wait,
  such as `draft_pr` in shadow for a `fix_pr` job, use under their own reason); the daily cap
  and the day budget the next UTC day; the month budget the next month.
- `export`: a snapshot of one repo; then the lease is extended again (never revived) and the
  kill switch re-read, so the agent starts with a full lease. A mirror that is not available
  is a retryable error (the agent never ran), here and in `real_paths`, deferred by
  MIRROR_RETRY.
- `checkpoint`: for the agent loop, keeps the lease and says stop once it is lost or the kill
  switch is on.
- `run_agent`: calls the agent and settles its spend (`agent_spend.settle_agent_run`); a
  result that proves no model request was made is released instead.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from firstline.clock import utcnow
from firstline.connectors.base import PermanentError, RetryableError
from firstline.engine.agent_spend import release_quietly, settle_agent_run
from firstline.engine.investigate_job import StageHooks
from firstline.llm.ledger import Ledger
from firstline.llm.pricing import Pricing
from firstline.llm.types import BudgetExceeded, LLMRetryable
from firstline.ports.agent import AgentRunInfo
from firstline.ports.code import (
    RealCodeReader,
    RepoUnavailableError,
    SnapshotExporter,
    SnapshotInfo,
)
from firstline.safety.redact import Redactor
from firstline.store import Job, JobQueue, RunStatus, RunStore, SettingsStore

__all__ = [
    "KILL_SWITCH_MAX_RETRY",
    "KILL_SWITCH_RETRY",
    "MIRROR_RETRY",
    "AgentStage",
    "Progress",
    "Refusal",
    "next_utc_day",
    "next_utc_month",
]

log = logging.getLogger(__name__)

# A mirror that is not available (mid-sync, say) is tried again after this, not at once.
MIRROR_RETRY = timedelta(minutes=3)
# The kill switch: the first deferral waits this long, each consecutive one twice as long, up
# to the cap (a switch left on for a day costs a run record an hour, not every five minutes).
KILL_SWITCH_RETRY = timedelta(minutes=5)
KILL_SWITCH_MAX_RETRY = timedelta(hours=1)


def next_utc_day(now: datetime) -> datetime:
    start = now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    return start + timedelta(days=1)


def next_utc_month(now: datetime) -> datetime:
    utc = now.astimezone(UTC)
    year, month = (utc.year + 1, 1) if utc.month == 12 else (utc.year, utc.month + 1)
    return datetime(year, month, 1, tzinfo=UTC)


@dataclass
class Progress:
    output: dict[str, Any] = field(default_factory=lambda: dict[str, Any]())
    spent: bool = False  # the agent was called: a failure from here on is never retried


@dataclass(frozen=True)
class Refusal:
    """Why `admit` turned a run away: its status and what goes into the run output."""

    status: RunStatus
    detail: dict[str, Any]


class AgentStage:
    def __init__(
        self,
        *,
        lane: str,
        lease_seconds: int,
        queue: JobQueue,
        runs: RunStore,
        ledger: Ledger,
        pricing: Pricing,
        settings_conn: sqlite3.Connection,
        prompt_tag: str,
        prompt_sha: str,
        model: str,
        clock: Callable[[], datetime] = utcnow,
        config_kill_switch: bool = False,
    ) -> None:
        """`model` names the ledger row when the agent reported no usage. `settings_conn`
        serves kill switch reads and the overrun audit rows."""
        self.lane = lane
        self._lease_seconds = lease_seconds
        self._queue = queue
        self._runs = runs
        self._ledger = ledger
        self._pricing = pricing
        self._conn = settings_conn
        self._settings = SettingsStore(settings_conn, clock=clock)
        self._prompt_tag = prompt_tag
        self._prompt_sha = prompt_sha
        self._model = model
        self._clock = clock
        self.config_kill_switch = config_kill_switch

    # -- the run record ----------------------------------------------------------------------

    def run(
        self,
        job: Job,
        redactor: Redactor,
        hooks: StageHooks,
        body: Callable[[str, Progress], RunStatus],
    ) -> None:
        """Hold the lease, record the run and run `body(run_id, progress)` inside it."""
        if not self.hold_lease(job):
            raise RetryableError(f"{self.lane} lease lost before the run started")
        run_id = self._runs.start(job, self.lane)
        hooks.hold(run_id, redactor)
        progress = Progress()
        try:
            status = body(run_id, progress)
        except BaseException as exc:
            out = progress.output
            out["error"] = hooks.safe_error(exc, redactor)
            if not progress.spent and isinstance(exc, RetryableError) and exc.retry_at is not None:
                # Deferred, nothing spent: a skip until `retry_at`, not a failure.
                why = out.get("reason")
                out["reason"] = f"deferred: {why if isinstance(why, str) and why else out['error']}"
                self._runs.finish(run_id, RunStatus.SKIPPED, out)
                raise
            self._runs.finish(run_id, RunStatus.FAILED, out)
            if progress.spent and isinstance(exc, RetryableError | LLMRetryable):
                raise PermanentError(
                    f"{self.lane} failed after the agent ran: {type(exc).__name__}"
                ) from exc
            raise
        self._runs.finish(run_id, status, progress.output)

    # -- gates -------------------------------------------------------------------------------

    def kill_switch_on(self) -> bool:
        """The config switch (`safety.kill_switch`) or the settings switch (`firstline kill`,
        the UI): either one stops the stage."""
        return self.config_kill_switch or self._settings.kill_switch()

    def hold_lease(self, job: Job) -> bool:
        """Extend the lease, but never revive a lapsed one: once it lapsed, another worker may
        hold this stage's concurrency slot (or the job itself)."""
        return self._queue.is_current(job) and self._queue.renew(job, self._lease_seconds)

    def renew(self, job: Job) -> None:
        """Before writing, after the agent: renew the lease (fence-checked). No agent runs any
        more, so this cannot add to the stage's concurrency; if the job was reclaimed,
        Writeback's own fence check refuses every write."""
        if not self._queue.renew(job, self._lease_seconds):
            log.warning("%s job %s lease could not be renewed (reclaimed?)", self.lane, job.id)

    def checkpoint(self, job: Job) -> bool:
        """For the agent loop: keep the lease, and say stop once it is lost or the kill switch
        is on. Any failure here reads as stop."""
        try:
            return self.hold_lease(job) and not self.kill_switch_on()
        except Exception as exc:
            log.warning("%s checkpoint failed (%s); stopping", self.lane, type(exc).__name__)
            return False

    def admit(self, run_id: str, *, cap: str, max_per_day: int, usd: Decimal) -> int | Refusal:
        """The kill switch, the daily cap (named `cap` in the output) and the reservation of
        `usd` as this run's own cap, in that order: the reservation id, or why not."""
        if self.kill_switch_on():
            return Refusal(RunStatus.SKIPPED, {"reason": "kill_switch"})
        if self._ledger.runs_reserved(lane=self.lane, include_released=False) >= max_per_day:
            return Refusal(RunStatus.SKIPPED, {"reason": cap, cap: max_per_day})
        try:
            return self._ledger.reserve(run_id, usd, essential=False, per_run_cap=usd)
        except BudgetExceeded as exc:
            return Refusal(RunStatus.REFUSED, {"reason": "budget", "scope": exc.scope})

    def refusal_retry(self, job: Job, run_id: str, detail: Mapping[str, Any]) -> datetime:
        """When a run `admit` refused can next succeed: the kill switch `kill_switch_retry`;
        the daily cap and the day budget the next UTC day; the month budget the next month."""
        now = self._clock()
        if detail.get("reason") == "kill_switch":
            return self.kill_switch_retry(job, run_id)
        if detail.get("scope") == "month":
            return next_utc_month(now)
        return next_utc_day(now)

    def kill_switch_retry(self, job: Job, run_id: str, reason: str = "kill_switch") -> datetime:
        """KILL_SWITCH_RETRY from now, doubled for each run of this job just before this one
        that was deferred for the same `reason` too (the run's reason `deferred: <reason>`),
        capped at KILL_SWITCH_MAX_RETRY."""
        deferred = f"deferred: {reason}"
        rows = self._conn.execute(
            "SELECT status, output_json FROM runs WHERE job_id=? AND run_id != ?"
            " ORDER BY rowid DESC LIMIT 8",
            (job.id, run_id),
        ).fetchall()
        streak = 0
        for r in rows:
            try:
                seen = json.loads(r["output_json"] or "{}").get("reason")
            except (ValueError, AttributeError):
                seen = None
            if r["status"] != RunStatus.SKIPPED.value or seen != deferred:
                break
            streak += 1
        wait = min(KILL_SWITCH_RETRY * (2**streak), KILL_SWITCH_MAX_RETRY)
        return self._clock() + wait

    # -- snapshot and agent ------------------------------------------------------------------

    def export(
        self, exporter: SnapshotExporter, job: Job, repo: str, root: Path
    ) -> SnapshotInfo | None:
        """Snapshot `repo` under `root`; None when the kill switch came on meanwhile. A lapsed
        lease or a mirror that is not available raises a retryable error."""
        try:
            info = exporter.export_snapshot(repo, root=root)
        except RepoUnavailableError as exc:
            raise self.mirror_unavailable(repo) from exc
        if not self.hold_lease(job):
            raise RetryableError(f"{self.lane} lease lost while exporting the snapshot")
        if self.kill_switch_on():
            return None
        return info

    def real_paths(self, real: RealCodeReader, repo: str, commit: str) -> frozenset[str]:
        """Every entry of `repo`'s real tree at the snapshot's `commit`; a mirror that no
        longer holds it is a retryable error."""
        try:
            return real.real_paths(repo, commit)
        except RepoUnavailableError as exc:
            raise self.mirror_unavailable(repo) from exc

    def mirror_unavailable(self, repo: str) -> RetryableError:
        """The retryable error for a mirror that cannot serve the run, deferred a little."""
        return RetryableError(
            f"{self.lane}: repo {repo} is not available",
            retry_at=self._clock() + MIRROR_RETRY,
        )

    def release(self, rid: int) -> None:
        self._ledger.release(rid)

    def release_quietly(self, rid: int) -> None:
        release_quietly(self._ledger, rid, self.lane)

    def settle(
        self,
        rid: int,
        run_id: str,
        reserved: Decimal,
        result: AgentRunInfo | None,
        out: dict[str, Any],
    ) -> None:
        settle_agent_run(
            ledger=self._ledger,
            pricing=self._pricing,
            conn=self._conn,
            rid=rid,
            run_id=run_id,
            lane=self.lane,
            reserved=reserved,
            result=result,
            default_model=self._model,
            prompt_tag=self._prompt_tag,
            prompt_sha=self._prompt_sha,
            out=out,
            clock=self._clock,
        )

    def run_agent[R: AgentRunInfo](
        self,
        call: Callable[[], R],
        *,
        rid: int,
        run_id: str,
        reserved: Decimal,
        out: dict[str, Any],
    ) -> R:
        """Call the agent, then settle its spend. If it raises, the full reservation is settled
        (there is no usage report) before the error goes on; a result with `started=False`
        (the agent proved no model request was made) is released, not settled."""
        try:
            result = call()
        except BaseException:
            try:
                self.settle(rid, run_id, reserved, None, out)
            except Exception as settle_exc:
                # Never leave the reservation open (it would hold the caps until a restart);
                # the agent's error stays the cause of the failure.
                log.warning(
                    "%s: settling reservation %s failed (%s); releasing it",
                    self.lane,
                    rid,
                    type(settle_exc).__name__,
                )
                self.release_quietly(rid)
            raise
        if result.started:
            self.settle(rid, run_id, reserved, result, out)
        else:
            self._ledger.release(rid)
        return result
