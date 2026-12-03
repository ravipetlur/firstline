"""The skeleton the fix stages share around one agent run.

`AgentStage` holds what `fix_spec` and `fix_build` do the same way, the investigate stage's
rules (investigate keeps its own copy):

- `run`: extends the lease to the stage's lease, never reviving a lapsed one (a lost lease
  before the start is a retryable error), records the run, lends the Redactor to the worker,
  and stores the outcome. A failure after the agent was called (`Progress.spent`) is never
  retried: a retry would pay for a second run of the same job.
- `admit`: the kill switch (the config's `safety.kill_switch` or the settings switch), then
  the stage's daily cap (runs that reached a reservation today, whatever their outcome), then
  the reservation of the stage's own per-run cap (day and month caps still apply).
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

import logging
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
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

__all__ = ["MIRROR_RETRY", "AgentStage", "Progress", "Refusal"]

log = logging.getLogger(__name__)

# A mirror that is not available (mid-sync, say) is tried again after this, not at once.
MIRROR_RETRY = timedelta(minutes=3)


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
            progress.output["error"] = hooks.safe_error(exc, redactor)
            self._runs.finish(run_id, RunStatus.FAILED, progress.output)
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
        if self._ledger.runs_reserved(lane=self.lane) >= max_per_day:
            return Refusal(RunStatus.SKIPPED, {"reason": cap, cap: max_per_day})
        try:
            return self._ledger.reserve(run_id, usd, essential=False, per_run_cap=usd)
        except BudgetExceeded as exc:
            return Refusal(RunStatus.REFUSED, {"reason": "budget", "scope": exc.scope})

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
