"""The investigate stage: one bounded, read-only code investigation after triage.

The worker claims an investigate-stage job, re-fetches the case, re-checks its revision and
builds its Redactor exactly as for triage, then calls `InvestigateJob.run(job, case, redactor)`.
The worker acks the job when `run` returns (with the fix_spec enqueue, after a DONE run, in the
same transaction). An exception fails the job as for any other stage,
except that a failure after the agent was called is never retried (a retry would pay for a
second investigation of the same revision).

`run`, in order:
1. Extends the lease to LEASE_SECONDS, never reviving a lapsed one (another worker may hold the
   stage's concurrency slot by then); a lost lease before the start is a retryable error.
2. Loads the stored triage verdict for (source, key, revision). The verdict is never recomputed
   (no model call here). No successful triage run, an output withheld by the scrub, a route
   no longer in `on_routes`, or a source whose finding nobody could see (no internal notes and
   no Slack path, `has_visible_output`): SKIPPED.
3. Checks the kill switch (the config's `safety.kill_switch` or the settings switch), then
   `max_per_day` (runs that reached a reservation today, whatever their outcome, except runs
   that ended because the agent provider was unavailable and spent nothing): SKIPPED.
4. Reserves `max_usd_per_run` as this run's own per-run cap (day and month caps still apply);
   BudgetExceeded is REFUSED with its scope.
5. Exports a snapshot of each selected repo through the code reader's `SnapshotExporter` into
   a fresh temporary directory (a retry never reuses one), removed afterwards. A repo whose
   mirror is unavailable is skipped and recorded; the run goes on with the others (or logs
   only). After each repo the lease is extended again (never revived) and the kill switch
   re-read, so every export, and then the agent, starts with a full lease: a lapsed lease is
   a retryable error and the kill switch makes the run SKIPPED, both with the reservation
   released.
6. Builds the request: the redacted case rendered as triage and assist see it (title, body,
   status, fields and comments, escaped), minus Firstline's own notes, and the stored verdict.
   Its checkpoint extends the lease (again never reviving it) and returns False, stopping the
   agent, once the lease is lost or the kill switch is on.
7. Calls the agent. A result with `started=False` (the agent proved it made no model request:
   it was never launched, or never handed the prompt) releases the reservation and ends the
   run SKIPPED (`agent_not_started`, the agent's reason stored behind the scrub). With
   `retryable` too (the provider was unavailable) the job is deferred a few minutes instead,
   no attempt used, with a warning logged; after PROVIDER_DEFERRAL_LIMIT such deferrals in a
   row (about an hour) it is no longer deferred and uses its attempts
   (`agent_spend.provider_unavailable`).
8. Otherwise settles the ledger (`agent_spend.settle_agent_run`), one rule for every
   terminal: pricing.toml applied to the SDK's per-model usage when it reported any; else the
   SDK's own total cost when it reported one; else (no usage report at all, or the agent
   raised) the full reservation. Spend over the reservation is recorded as is (never capped),
   audited as `budget.overrun` and raised as a run-scope `budget.alert`.
9. Re-checks the revision: a newer one makes the run SUPERSEDED (result stored, not written).
10. Validates the finding (evidence checked against the snapshots, the log queries that
    answered and the shas `recent_changes` returned), then submits the investigation note and,
    unless Writeback's scrub refused the note, the Slack message.
11. Stores the run output: engine facts (spend, terminal, repos, snapshot counts, whether the
    agent's sandbox was on, outcomes) as they are; the model's finding (stored as soon as it
    arrives, then replaced by the checked one), the tool-call audit and the tools' own errors
    each behind the worker's output scrub.

Only steps 7 onwards spend money. Unfinished terminals (max_turns, max_budget, no_output, error,
aborted) end FAILED with their spend settled and nothing proposed.

Wiring: the worker attaches itself when constructed (`attach`), lending what it owns: readers,
the redaction originals Writeback reads (`originals(run_id)`), Writeback and the output scrub.
"""

from __future__ import annotations

import logging
import re
import sqlite3
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from firstline import prompts
from firstline.actions.models import ActionProposal
from firstline.actions.writeback import WriteOutcome
from firstline.autonomy import ActionKind
from firstline.case import Case, is_firstline_note
from firstline.clock import utcnow
from firstline.config import InvestigateConfig
from firstline.connectors.base import (
    SOURCES_WITHOUT_INTERNAL_NOTES,
    PermanentError,
    RetryableError,
)
from firstline.engine.agent_spend import (
    PROVIDER_DEFERRED,
    PROVIDER_UNAVAILABLE,
    SDK_BUDGET_SHARE,
    provider_unavailable,
    release_quietly,
    settle_agent_run,
)
from firstline.lanes._prompting import render_case
from firstline.lanes.investigate import RepoEntry, proposals, select_repos, validate_finding
from firstline.lanes.triage import TriageVerdict
from firstline.llm.ledger import Ledger
from firstline.llm.pricing import Pricing
from firstline.llm.types import BudgetExceeded, LLMRetryable
from firstline.ports.agent import (
    AgentLimits,
    AgentResult,
    AgentTools,
    CodeAgent,
    InvestigationRequest,
    ToolError,
)
from firstline.ports.code import RepoUnavailableError, SnapshotExporter, SnapshotInfo
from firstline.safety.redact import Redactor
from firstline.store import Job, JobQueue, RunStatus, RunStore, SettingsStore

__all__ = [
    "LANE",
    "LEASE_SECONDS",
    "SDK_BUDGET_SHARE",
    "STAGE",
    "InvestigateJob",
    "RecordingTools",
    "StageHooks",
    "snapshot_meta",
    "stored_verdict",
    "triage_summary",
    "without_own_notes",
]

log = logging.getLogger(__name__)

STAGE = "investigate"
LANE = "investigate"
TRIAGE_STAGE = "triage"
TRIAGE_LANE = "triage"
LEASE_SECONDS = 900
PROMPT_TAG = "investigate@1"
_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")


@dataclass(frozen=True)
class StageHooks:
    """What the worker lends an investigate run."""

    # Serve `originals(run_id)` (read by Writeback's scrub) until the job finishes.
    hold: Callable[[str, Redactor], None]
    # Bind the proposal to the job (source, key, revision, stage) and hand it to Writeback.
    submit: Callable[[ActionProposal, Job], WriteOutcome]
    # Re-fetch the case now and return its revision hash.
    revision: Callable[[Job], str]
    # The value as {"output": value} when it passes the output scrub, else what was withheld.
    stored: Callable[[Any, Redactor], dict[str, Any]]
    # Error text fit to store.
    safe_error: Callable[[BaseException, Redactor], str]


class RecordingTools:
    """AgentTools wrapper: remembers the log queries that answered and the shas returned by
    `recent_changes` in this run, the only log and change refs a finding may cite. A call that
    failed (`ToolError`) is never citable; it is noted in `errors` with its safe message and
    whether it was retryable.

    `recent_changes` answers only for `repos`, the repos this run snapshotted (the ones the
    agent is told about): any other catalog repo is refused before the port is asked, so a sha
    from it never becomes citable. The MCP schema's enum is advisory, and the guard checks
    only the name's shape."""

    def __init__(self, inner: AgentTools, repos: Sequence[str]) -> None:
        self._inner = inner
        self._repos = tuple(repos)
        self.called_queries: set[str] = set()
        self.shas: set[str] = set()
        self.errors: list[dict[str, Any]] = []

    def _failed(self, tool: str, exc: ToolError) -> None:
        self.errors.append({"tool": tool, "error": str(exc), "retryable": exc.retryable})

    def summarize_logs(self, query_name: str, args: dict[str, str], window_hours: int) -> str:
        try:
            out = self._inner.summarize_logs(query_name, args, window_hours)
        except ToolError as exc:
            self._failed("logs_summarize", exc)
            raise
        self.called_queries.add(query_name)  # only once it answered: the agent saw the output
        return out

    def recent_changes(
        self, repo: str, path: str | None, since_days: int
    ) -> list[tuple[str, str, str]]:
        if repo not in self._repos:
            # Fixed text and config values only: never the model's own argument.
            refused = ToolError(
                "repo is not part of this investigation"
                f" (repos: {', '.join(self._repos) or 'none'})"
            )
            self._failed("recent_changes", refused)
            raise refused
        try:
            out = self._inner.recent_changes(repo, path, since_days)
        except ToolError as exc:
            self._failed("recent_changes", exc)
            raise
        self.shas.update(sha for sha, _, _ in out)
        return out

    def kb_search(self, query: str) -> str:
        return self._inner.kb_search(query)

    def similar_tickets(self) -> str:
        return self._inner.similar_tickets()


@dataclass
class _Progress:
    output: dict[str, Any] = field(default_factory=lambda: dict[str, Any]())
    spent: bool = False  # the agent was called: a failure from here on is never retried


def snapshot_meta(info: SnapshotInfo) -> dict[str, Any]:
    """Counts and flags only: file lists and skipped paths stay out of the run output."""
    return {
        "repo": info.repo,
        "commit": info.commit,
        "file_count": info.file_count,
        "skipped_total": info.skipped_total,
        "truncated": info.truncated,
        "truncated_reason": info.truncated_reason,
    }


def without_own_notes(case: Case, redacted: Case, bots: frozenset[str]) -> Case:
    """The redacted case without Firstline's own notes, judged on the raw comments (redaction
    keeps their order)."""
    kept = [
        shown
        for raw, shown in zip(case.comments, redacted.comments, strict=True)
        if not is_firstline_note(raw, bots)
    ]
    return redacted.model_copy(update={"comments": kept})


def triage_summary(verdict: TriageVerdict) -> str:
    # route and priority are closed literals; labels come from rules or are pattern-checked by
    # triage, and anything unusual is dropped here rather than shown to the agent.
    labels = [lb for lb in verdict.labels if _LABEL.fullmatch(lb)]
    return f"route={verdict.route} priority={verdict.priority} labels={','.join(labels) or 'none'}"


def stored_verdict(runs: RunStore, job: Job) -> TriageVerdict | None:
    """The triage verdict stored for the job's (source, key, revision); never recomputed."""
    stored = runs.latest_output(
        job.source, job.key, job.revision, stage=TRIAGE_STAGE, lane=TRIAGE_LANE
    )
    raw = None if stored is None else stored.get("output")
    if not isinstance(raw, dict):  # missing, or withheld by the output scrub
        return None
    try:
        return TriageVerdict.model_validate(raw)
    except ValidationError:
        return None


class InvestigateJob:
    def __init__(
        self,
        *,
        queue: JobQueue,
        runs: RunStore,
        ledger: Ledger,
        pricing: Pricing,
        agent: CodeAgent,
        exporter: SnapshotExporter | None,
        tools_factory: Callable[[Case, Redactor], AgentTools],
        repos: list[RepoEntry],
        cfg: InvestigateConfig,
        settings_conn: sqlite3.Connection,
        clock: Callable[[], datetime] = utcnow,
        log_query_names: Sequence[str] = (),
        config_kill_switch: bool = False,
        bot_account_ids: frozenset[str] = frozenset(),
        slack_configured: bool = False,
    ) -> None:
        """`exporter` is the code reader's snapshot exporter (None: no repos.yaml, so no
        repos). `tools_factory` gets the redacted case and its Redactor. `settings_conn` serves
        kill switch reads and audit rows. `log_query_names` are the configured log queries the
        agent may call (names from config, never from ticket text). `config_kill_switch` is
        `safety.kill_switch`: either it or the settings switch stops investigations.
        `bot_account_ids` (as the worker's) mark Firstline's own notes, which the agent is not
        shown. `slack_configured`: Writeback has a Slack notifier and channel."""
        self._queue = queue
        self._runs = runs
        self._ledger = ledger
        self._pricing = pricing
        self._agent = agent
        self._exporter = exporter
        self._tools_factory = tools_factory
        self._repos = list(repos) if exporter is not None else []
        self._cfg = cfg
        self._conn = settings_conn
        self._settings = SettingsStore(settings_conn, clock=clock)
        self._clock = clock
        self._log_queries = list(log_query_names)
        self._config_kill_switch = config_kill_switch
        self._bots = bot_account_ids
        self._slack_configured = slack_configured
        self._prompt_sha = prompts.load(PROMPT_TAG).sha256  # ties ledger rows to the prompt
        self._hooks: StageHooks | None = None

    @property
    def cfg(self) -> InvestigateConfig:
        return self._cfg

    def attach(self, hooks: StageHooks) -> None:
        """Called by the worker that runs this stage."""
        self._hooks = hooks

    def has_visible_output(self, source: str) -> bool:
        """Whether a finding for a case from `source` can reach anyone.

        The investigation note can, except on a source without internal notes (GitHub
        comments are public, and Writeback refuses the note there in every mode). For such a
        source only the Slack message can carry it: a Slack notifier must be configured and
        `slack_when` must not be "never" (Ruling AD). The worker enqueues no investigate job
        otherwise, and a job already queued is skipped before anything is reserved.
        """
        if source not in SOURCES_WITHOUT_INTERNAL_NOTES:
            return True
        return self._slack_configured and self._cfg.slack_when != "never"

    def kill_switch_on(self) -> bool:
        """The config switch (`safety.kill_switch`) or the settings switch (`firstline kill`,
        the UI): either one stops an investigation, before the reservation, after each export
        and at every agent checkpoint."""
        return self._config_kill_switch or self._settings.kill_switch()

    # -- entry point -----------------------------------------------------------------------

    def run(self, job: Job, case: Case, redactor: Redactor) -> RunStatus:
        """Run the stage; returns how the run ended (the worker queues a fix spec only after
        a DONE run)."""
        hooks = self._hooks
        if hooks is None:
            raise RuntimeError("InvestigateJob is not attached to a worker")
        if not self._hold_lease(job):
            raise RetryableError("investigate lease lost before the run started")
        run_id = self._runs.start(job, LANE)
        hooks.hold(run_id, redactor)
        progress = _Progress()
        try:
            status = self._execute(job, case, redactor, run_id, hooks, progress)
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
                    f"investigation failed after the agent ran: {type(exc).__name__}"
                ) from exc
            raise
        self._runs.finish(run_id, status, progress.output)
        return status

    # -- steps -----------------------------------------------------------------------------

    def _execute(
        self,
        job: Job,
        case: Case,
        redactor: Redactor,
        run_id: str,
        hooks: StageHooks,
        progress: _Progress,
    ) -> RunStatus:
        out = progress.output
        cfg = self._cfg
        verdict = stored_verdict(self._runs, job)
        if verdict is None:
            out["reason"] = "no_triage_verdict"
            return RunStatus.SKIPPED
        if verdict.route not in cfg.on_routes:
            out.update(reason="route", route=verdict.route)
            return RunStatus.SKIPPED
        if not self.has_visible_output(job.source):
            out["reason"] = "no_visible_output"
            return RunStatus.SKIPPED
        if self.kill_switch_on():
            out["reason"] = "kill_switch"
            return RunStatus.SKIPPED
        # A run that ended because the agent provider was unavailable (deferred, or past the
        # deferral limit an attempt used) spent nothing: it uses no slot, so a long outage
        # cannot fill the cap. Every other run that reached a reservation counts.
        if (
            self._ledger.runs_reserved(
                lane=LANE, except_run_reasons=(PROVIDER_DEFERRED, PROVIDER_UNAVAILABLE)
            )
            >= cfg.max_per_day
        ):
            out.update(reason="max_per_day", max_per_day=cfg.max_per_day)
            return RunStatus.SKIPPED

        redacted = redactor.redact_case(case)  # the worker already proved this succeeds
        reserved = cfg.max_usd_per_run
        try:
            rid = self._ledger.reserve(run_id, reserved, essential=False, per_run_cap=reserved)
        except BudgetExceeded as exc:
            out.update(reason="budget", scope=exc.scope)
            return RunStatus.REFUSED
        out["reserved_usd"] = str(reserved)
        out.update(backend=self._agent.backend, provider=self._agent.provider)

        try:
            selected = select_repos(self._repos, redacted, verdict, cfg.max_repos)
            out["repos"] = [r.name for r in selected]
            # A fresh directory per run: the exporter refuses an existing <root>/<repo>.
            run_dir = tempfile.TemporaryDirectory(prefix="firstline-investigate-")
        except BaseException:
            release_quietly(self._ledger, rid, LANE)  # the agent never ran: nothing was spent
            raise
        with run_dir as tmp:
            root = Path(tmp)
            try:
                infos = self._export(job, selected, root, out)
                if infos is None:  # the kill switch came on while exporting
                    self._ledger.release(rid)
                    out["reason"] = "kill_switch"
                    return RunStatus.SKIPPED
                tools = RecordingTools(
                    self._tools_factory(redacted, redactor), [i.repo for i in infos]
                )
                req = InvestigationRequest(
                    run_id=run_id,
                    case_key=job.key,
                    case_text=render_case(without_own_notes(case, redacted, self._bots)),
                    triage_summary=triage_summary(verdict),
                    snapshot_root=root,
                    repos=[i.repo for i in infos],
                    log_queries=list(self._log_queries),
                    redactor=redactor,
                    tools=tools,
                    limits=AgentLimits(
                        model=cfg.model,
                        effort=cfg.effort,
                        max_turns=cfg.max_turns,
                        max_tool_calls=cfg.max_tool_calls,
                        max_budget_usd=reserved * SDK_BUDGET_SHARE,
                        max_spend_usd=reserved,
                    ),
                    checkpoint=lambda: self._checkpoint(job),
                )
            except BaseException:
                release_quietly(self._ledger, rid, LANE)  # the agent never ran: nothing was spent
                raise
            out["snapshots"] = [snapshot_meta(i) for i in infos]
            snapshots = {i.repo: i.repo_dir for i in infos}
            progress.spent = True
            try:
                result = self._agent.investigate(req)
            except BaseException:
                try:
                    self._settle(rid, run_id, reserved, None, out)  # no usage report: conservative
                except Exception as settle_exc:
                    # Never leave the reservation open (it would hold the caps until a
                    # restart); the agent's error stays the cause of the failure.
                    log.warning(
                        "investigate: settling reservation %s failed (%s); releasing it",
                        rid,
                        type(settle_exc).__name__,
                    )
                    release_quietly(self._ledger, rid, LANE)
                raise
            out["sandbox_active"] = result.sandbox_active
            if not result.started:
                # The agent proved no model request was made (it was never launched, or never
                # handed the prompt): nothing was spent, so nothing is booked.
                self._ledger.release(rid)
                if result.retryable:
                    # The provider was unavailable: nothing was billed, so try again later.
                    # The job waits a few minutes (no attempt used) and tries again, up to
                    # PROVIDER_DEFERRAL_LIMIT times in a row; then it uses its attempts.
                    out.update(reason=PROVIDER_UNAVAILABLE, terminal=result.terminal)
                    out["agent"] = hooks.stored({"finding": None, "error": result.error}, redactor)
                    progress.spent = False
                    raise provider_unavailable(self._runs, job, run_id, LANE, self._clock())
                out.update(reason="agent_not_started", terminal=result.terminal)
                out["agent"] = hooks.stored({"finding": None, "error": result.error}, redactor)
                return RunStatus.SKIPPED
            self._settle(rid, run_id, reserved, result, out)
            # Validation reads the snapshot files, so it runs before the directory goes.
            return self._conclude(job, run_id, redactor, result, snapshots, tools, hooks, out)

    def _conclude(
        self,
        job: Job,
        run_id: str,
        redactor: Redactor,
        result: AgentResult,
        snapshots: dict[str, Path],
        tools: RecordingTools,
        hooks: StageHooks,
        out: dict[str, Any],
    ) -> RunStatus:
        out.update(terminal=result.terminal, turns=result.turns)
        out["tool_calls"] = hooks.stored(
            [c.model_dump(mode="json") for c in result.tool_calls], redactor
        )
        if tools.errors:
            out["tool_errors"] = hooks.stored(tools.errors, redactor)
        if result.terminal != "completed" or result.finding is None:
            out["agent"] = hooks.stored({"finding": None, "error": result.error}, redactor)
            return RunStatus.FAILED
        # Stored before the revision check, which reads the source and may fail: the finding
        # was paid for. Replaced by the checked finding below.
        raw = result.finding.model_dump(mode="json")
        out["agent"] = hooks.stored({"finding": raw, "error": result.error}, redactor)
        if hooks.revision(job) != job.revision:
            return RunStatus.SUPERSEDED

        checked, dropped = validate_finding(
            result.finding, snapshots, tools.called_queries, tools.shas
        )
        out["agent"] = hooks.stored(
            {"finding": checked.model_dump(mode="json"), "dropped": dropped}, redactor
        )
        # As in triage: the run may have outlived the lease, so renew it (fence-checked) before
        # writing. No agent is running any more, so this cannot add to the stage's concurrency;
        # if the job was reclaimed, Writeback's own fence check refuses every write.
        if not self._queue.renew(job, LEASE_SECONDS):
            log.warning("investigate job %s lease could not be renewed (reclaimed?)", job.id)
        outcomes: list[str] = []
        out["outcomes"] = outcomes
        for proposal in proposals(checked, run_id, self._cfg, key=job.key):
            outcome = hooks.submit(proposal, job)
            outcomes.append(outcome.value)
            if (
                proposal.kind == ActionKind.INVESTIGATION_NOTE
                and outcome == WriteOutcome.REFUSED_SCRUB
            ):
                break  # a finding whose note failed the scrub is not announced in Slack
        return RunStatus.DONE

    # -- helpers ---------------------------------------------------------------------------

    def _export(
        self, job: Job, selected: list[RepoEntry], root: Path, out: dict[str, Any]
    ) -> list[SnapshotInfo] | None:
        """Snapshot each selected repo under `root`; None if the kill switch came on.

        A repo whose mirror is missing or unreadable is skipped and listed in
        `snapshot_skips`; any other failure raises. One export may take the code reader's
        whole export budget, so after each repo the lease is extended again (never revived)
        and the kill switch re-read: the next export, or the agent, starts with a full lease.
        A lapsed lease raises a retryable error before anything else runs.
        """
        if self._exporter is None:
            return []
        infos: list[SnapshotInfo] = []
        for entry in selected:
            try:
                infos.append(self._exporter.export_snapshot(entry.name, root=root))
            except RepoUnavailableError:
                log.warning("investigate: repo %s unavailable; skipped", entry.name)
                skips: list[dict[str, str]] = out.setdefault("snapshot_skips", [])
                skips.append({"repo": entry.name, "reason": "repo_unavailable"})
            if not self._hold_lease(job):
                raise RetryableError("investigate lease lost while exporting snapshots")
            if self.kill_switch_on():
                return None
        return infos

    def _hold_lease(self, job: Job) -> bool:
        """Extend the lease, but never revive a lapsed one: once it lapsed, another worker may
        hold this stage's concurrency slot (or the job itself)."""
        return self._queue.is_current(job) and self._queue.renew(job, LEASE_SECONDS)

    def _checkpoint(self, job: Job) -> bool:
        """For the agent loop: keep the lease, and say stop once it is lost or the kill switch is
        on. Any failure here reads as stop."""
        try:
            return self._hold_lease(job) and not self.kill_switch_on()
        except Exception as exc:
            log.warning("investigate checkpoint failed (%s); stopping", type(exc).__name__)
            return False

    def _settle(
        self,
        rid: int,
        run_id: str,
        reserved: Decimal,
        result: AgentResult | None,
        out: dict[str, Any],
    ) -> None:
        settle_agent_run(
            ledger=self._ledger,
            pricing=self._pricing,
            conn=self._conn,
            rid=rid,
            run_id=run_id,
            lane=LANE,
            reserved=reserved,
            result=result,
            default_model=self._cfg.model,
            prompt_tag=PROMPT_TAG,
            prompt_sha=self._prompt_sha,
            out=out,
            clock=self._clock,
        )
