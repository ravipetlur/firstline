"""The fix_build and fix_pr stages: build an approved fix spec, and resubmit a built change.

The worker claims a `fix_build` job (queued by an approval), re-fetches and redacts the case
(without the revision check: a ticket edit after approval does not cancel the build), then
calls `FixBuildJob.run(job, case, redactor)` and acks the job when it returns. A failure after
the agent was called is never retried. `fix_pr` jobs (an approver's "Open draft PR" click in
`suggest` mode) go to `run_pr`.

`run`, in order (the shared steps are `agent_stage.AgentStage`'s):
1. Extends the lease to LEASE_SECONDS, never reviving a lapsed one.
2. A spec still `building`, or `built` without a `draft_pr` row, means the previous holder of
   this job died: the spec is `failed` (`interrupted`) and the run SKIPPED, with no second
   agent run or charge. Otherwise the spec must be `approved` (else SKIPPED, `not_approved`).
   A spec that no longer parses, or whose repo lost its `fix:` block, is `failed`.
3. A ticket whose status is in `closed_statuses` makes the spec `failed` (`ticket_closed`)
   and the run SKIPPED.
4. The kill switch, `max_builds_per_day` (runs that spent or still hold a reservation today),
   then the reservation of `max_usd_per_build`. A refusal leaves the spec `approved` and is a
   `RetryableError` with `retry_at`, so the worker defers the job without using an attempt
   (the run is SKIPPED, `deferred: <why>`): the kill switch five minutes on, doubling per
   consecutive kill-switch deferral of the job up to an hour; the daily cap and the day budget
   the next UTC day; the month budget the next month.
5. A fresh snapshot of the repo, the real tree's paths at its commit, the clean-line map and
   a scratch copy (`Workspace`) under one temporary directory, removed afterwards (leftovers a
   container user made are tolerated); then the lease is extended again (never revived: lost,
   it is a retryable error). A mirror that is not available is deferred a few minutes, as is
   the kill switch coming on meanwhile; the reservation is released and the spec stays
   `approved`.
6. The spec moves `approved -> building`. From here any exception makes it `failed` (reason
   `error:<type>`) before it goes on.
7. The agent gets the approved spec, the finding's code evidence refs (never ticket text and
   never the investigate agent's prose) and the repo; its tools are `BuildTools` with the
   wall-clock deadline `max_wall_seconds` from now. The checkpoint wrapper sets the tools'
   `stop` event when the checkpoint says stop (lost lease, kill switch), which kills a running
   test container; `stop` is also set when the agent returns or raises. The SDK gets 0.8x the
   reservation. The spend is settled; `started=False` (nothing booked; also
   `retryable`, the provider being unavailable) is released, puts the spec back to `approved`
   and defers the job a few minutes without using an attempt (a provider outage logs a
   warning each time, and an approved build keeps waiting however long it lasts).
8. A terminal other than `completed` fails the spec (`terminal:<state>`), as does no report
   (`no_output`). The change is the snapshot against the scratch tree: none fails the spec
   (`no_change`); `check_change` on the whole change fails it with its reasons.
9. The test runs (their output redacted here, on the job's own thread), the report, the
   redacted diff and any reasons are stored in the run's output, each behind the output scrub.
10. The draft PR's title, body and branch pass the same output scrub while the spec is still
    `building` (Writeback refuses such text before it links the spec); else the spec fails.
11. The spec moves `building -> built` (with this run as `build_run_id`), then `draft_pr` is
    proposed (stage `fix_build`). A permanent not-sent error (a change that no longer splices,
    the path policy, a base commit gone from the fork) fails the spec. A retryable one (an
    outage, a token or permission an operator must fix, the host refusing the request), the
    daily PR cap or a stale fence keeps the paid-for build: the revision's `fix_pr` job is
    queued to open it later (the next UTC day for the cap, the error's `retry_at` when it
    names one, an hour for an operator-fixable refusal, a few minutes otherwise). A refusal
    that left the spec unlinked to a `draft_pr` row fails it (`draft PR <outcome>`). Any
    other error leaves it `built` (the request may have reached the host; Writeback asks the
    host on the next resubmission).

`run_pr`: the spec must be `built` with an `outbox_id` (else SKIPPED, `not_built`). While
nothing may be written (either kill switch, or `draft_pr` off or in shadow, the settings
override beating the configured mode) the job waits: a `RetryableError` with `retry_at`, five
minutes on and doubling per consecutive wait of the job up to an hour (SKIPPED,
`deferred: kill_switch` or `deferred: draft_pr_<mode>`). Shadowing it and acking would leave a
change built in auto on its capped, error or uncertain row with nothing to click. Otherwise
the spec's outbox row's proposal is resubmitted as is, with this run's id, stage `fix_pr` and
`payload["suggested_outbox_id"]`; Writeback checks the approval itself. A mirror that no
longer holds the base commit is `PermanentError("base commit not in mirror")` and the spec stays
`built`. The daily PR cap defers the job to the next UTC day and a retryable not-sent error to
its `retry_at` (an hour for a refusal an operator must fix), else a few minutes. A permanent
error fails the spec; any other outcome leaves it `built` for a fresh click, which re-arms the
finished job.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import tempfile
import threading
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from firstline import prompts
from firstline.actions.models import ActionProposal
from firstline.actions.writeback import WriteOutcome
from firstline.autonomy import ActionKind, Mode, effective_mode
from firstline.case import RUN_MARKER_PREFIX, Case
from firstline.clock import utcnow
from firstline.config import FixConfig
from firstline.connectors.base import PermanentError, RetryableError
from firstline.connectors.code.catalog import FixRepoSpec, RepoSpec
from firstline.connectors.code.guarded import DEFAULT_LIMITS
from firstline.engine.agent_spend import (
    NOT_STARTED_RETRY,
    PROVIDER_UNAVAILABLE,
    SDK_BUDGET_SHARE,
    provider_unavailable,
)
from firstline.engine.agent_stage import (
    AgentStage,
    Progress,
    Refusal,
    next_utc_day,
)
from firstline.engine.fix_rules import PathRules, branch_name, check_change
from firstline.engine.fix_spec_job import stored_finding
from firstline.engine.fix_tools import BuildTools
from firstline.engine.fix_workspace import CleanMap, Workspace
from firstline.engine.investigate_job import StageHooks, snapshot_meta
from firstline.lanes.fix import (
    NO_CODE_EVIDENCE,
    neutralize_mentions,
    pr_body,
    render_evidence,
    render_spec,
)
from firstline.llm.ledger import Ledger
from firstline.llm.pricing import Pricing
from firstline.ports.agent import (
    AgentLimits,
    BuildReport,
    BuildRequest,
    BuildResult,
    CodeAgent,
    FixSpec,
)
from firstline.ports.code import RealCodeReader, RepoUnavailableError, SnapshotExporter
from firstline.ports.codehost import Change, PullRequestDraft
from firstline.ports.tests import TestRun, TestRunner
from firstline.safety.dumps import withhold_dumps
from firstline.safety.redact import Redactor
from firstline.store import Job, JobQueue, RunStatus, RunStore, SettingsStore
from firstline.store.db import iso
from firstline.store.fixes import FixSpecRow, FixStatus, FixStore

__all__ = [
    "BUILD_STAGE",
    "LANE",
    "LEASE_SECONDS",
    "PROMPT_TAG",
    "PR_STAGE",
    "FixBuildJob",
]

log = logging.getLogger(__name__)

BUILD_STAGE = "fix_build"
PR_STAGE = "fix_pr"
LANE = "fix_build"
PROMPT_TAG = "fix_build@1"
LEASE_SECONDS = 900
# The adapter keeps the head of a tool result: room for the test answer's first line and more,
# so the end of the output tail (where a test runner prints its summary) is never cut off.
TEST_ANSWER_HEADROOM = 2000
MAX_TITLE = 72
WITHHELD_REASONS = "the change fails the final checks (reasons withheld by the scrub)"
PR_TEXT_WITHHELD = "draft PR text fails the scrub"
NOT_SENT = "draft PR not sent"
INTERRUPTED = "interrupted"
PR_RETRY = timedelta(minutes=2)  # a draft PR refused for a passing reason (fence, host)
# The draft_pr outcomes after which a fix_pr job opens the PR later instead.
_PR_LATER = frozenset({WriteOutcome.REFUSED_CAP, WriteOutcome.REFUSED_STALE_FENCE})


@dataclass(frozen=True)
class _Workspace:
    """What a build works in: the scratch copy and what its final check needs."""

    workspace: Workspace
    clean: CleanMap
    rules: PathRules
    real_paths: frozenset[str]
    snapshot: dict[str, Any]


def _pr_title(title: str) -> str:
    """The spec's title with GitHub mentions neutralized (the code host also makes it the
    commit message), cut to the PR title limit."""
    text = neutralize_mentions(title)
    return text if len(text) <= MAX_TITLE else text[: MAX_TITLE - 1] + "…"


def _stamp(at: datetime) -> str:
    return at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class FixBuildJob:
    def __init__(
        self,
        *,
        queue: JobQueue,
        runs: RunStore,
        ledger: Ledger,
        pricing: Pricing,
        agent: CodeAgent,
        exporter: SnapshotExporter,
        real: RealCodeReader,
        runner: TestRunner,
        repos: Mapping[str, RepoSpec],
        cfg: FixConfig,
        fixes: FixStore,
        settings_conn: sqlite3.Connection,
        draft_pr_mode: Mode,
        clock: Callable[[], datetime] = utcnow,
        config_kill_switch: bool = False,
        max_binary_bytes: int = DEFAULT_LIMITS.max_file_bytes,
    ) -> None:
        """`exporter` and `real` are the code reader's (redacted snapshot, real tree); test
        trees get real binary files up to `max_binary_bytes` (the reader's `max_file_bytes`).
        `repos` is the catalog by name (a fix repo has a `fix:` block; its tracked branch is
        the PR's base). `settings_conn` serves kill switch reads, overrun audit rows and the
        read of a suggested `draft_pr` row. `draft_pr_mode` is the configured
        `autonomy.draft_pr` (the settings override beats it, as Writeback reads it): a `fix_pr`
        job waits while it is off or in shadow. `config_kill_switch` is `safety.kill_switch`."""
        self._queue = queue
        self._runs = runs
        self._agent = agent
        self._exporter = exporter
        self._real = real
        self._runner = runner
        self._repos = dict(repos)
        self._cfg = cfg
        self._fixes = fixes
        self._conn = settings_conn
        self._settings = SettingsStore(settings_conn, clock=clock)
        self._draft_pr_mode = draft_pr_mode
        self._clock = clock
        self._max_binary_bytes = max_binary_bytes
        prompt_sha = prompts.load(PROMPT_TAG).sha256  # ties ledger rows to the prompt

        def stage(lane: str) -> AgentStage:
            return AgentStage(
                lane=lane,
                lease_seconds=LEASE_SECONDS,
                queue=queue,
                runs=runs,
                ledger=ledger,
                pricing=pricing,
                settings_conn=settings_conn,
                prompt_tag=PROMPT_TAG,
                prompt_sha=prompt_sha,
                model=cfg.model,
                clock=clock,
                config_kill_switch=config_kill_switch,
            )

        self._stage = stage(LANE)
        self._pr_stage = stage(PR_STAGE)  # its runs are `fix_pr` runs; it never calls an agent
        self._hooks: StageHooks | None = None

    @property
    def cfg(self) -> FixConfig:
        return self._cfg

    def attach(self, hooks: StageHooks) -> None:
        """Called by the worker that runs these stages."""
        self._hooks = hooks

    def kill_switch_on(self) -> bool:
        return self._stage.kill_switch_on()

    def _attached(self) -> StageHooks:
        if self._hooks is None:
            raise RuntimeError("FixBuildJob is not attached to a worker")
        return self._hooks

    # -- entry points ----------------------------------------------------------------------

    def run(self, job: Job, case: Case, redactor: Redactor) -> None:
        """Build the approved spec for the job's (source, key, revision)."""
        hooks = self._attached()
        self._stage.run(
            job,
            redactor,
            hooks,
            lambda run_id, progress: self._build(job, case, redactor, run_id, hooks, progress),
        )

    def run_pr(self, job: Job, case: Case, redactor: Redactor) -> None:
        """Resubmit the built change after an approver's "Open draft PR" click."""
        hooks = self._attached()
        self._pr_stage.run(
            job,
            redactor,
            hooks,
            lambda run_id, progress: self._resubmit(job, redactor, run_id, hooks, progress),
        )

    # -- spec status -------------------------------------------------------------------------

    def _fail(
        self,
        spec_id: int,
        reasons: Sequence[str],
        expect: Collection[FixStatus],
        out: dict[str, Any],
    ) -> None:
        if self._fixes.transition(spec_id, FixStatus.FAILED, expect=expect, reasons=reasons):
            out["spec_status"] = FixStatus.FAILED.value

    def _fail_quietly(
        self,
        spec_id: int,
        reasons: Sequence[str],
        expect: Collection[FixStatus],
        out: dict[str, Any],
    ) -> None:
        """`_fail` while an error is being handled: never masks it."""
        try:
            self._fail(spec_id, reasons, expect, out)
        except Exception as exc:
            log.warning("could not mark fix spec %s failed (%s)", spec_id, type(exc).__name__)

    # -- fix_build -----------------------------------------------------------------------------

    def _build(
        self,
        job: Job,
        case: Case,
        redactor: Redactor,
        run_id: str,
        hooks: StageHooks,
        progress: Progress,
    ) -> RunStatus:
        out = progress.output
        cfg = self._cfg
        row = self._fixes.for_revision(job.source, job.key, job.revision)
        if row is not None and (
            row.status is FixStatus.BUILDING
            or (row.status is FixStatus.BUILT and row.outbox_id is None)
        ):
            # The previous holder of this job died mid-build (or before its draft_pr row):
            # never build or charge twice; free the ticket instead.
            out.update(spec_id=row.id, reason=INTERRUPTED)
            self._fail(row.id, [INTERRUPTED], {row.status}, out)
            return RunStatus.SKIPPED
        if row is None or row.status is not FixStatus.APPROVED:
            out["reason"] = "not_approved"
            return RunStatus.SKIPPED
        out.update(spec_id=row.id, repo=row.repo)
        repo_spec = self._repos.get(row.repo)
        fix = repo_spec.fix if repo_spec is not None else None
        try:
            spec = FixSpec.model_validate(row.spec)
        except ValidationError:
            spec = None
        closed = {status.casefold() for status in cfg.closed_statuses}
        why: str | None = None
        if fix is None:
            why = "repo_not_fixable"
        elif spec is None:
            why = "spec_unreadable"
        elif case.status.casefold() in closed:
            why = "ticket_closed"
        if why is not None:
            self._fail(row.id, [why], {FixStatus.APPROVED}, out)
            out["reason"] = why
            return RunStatus.SKIPPED
        assert repo_spec is not None and fix is not None and spec is not None

        admitted = self._stage.admit(
            run_id,
            cap="max_builds_per_day",
            max_per_day=cfg.max_builds_per_day,
            usd=cfg.max_usd_per_build,
        )
        if isinstance(admitted, Refusal):
            # Deferred, never acked: an approved spec without a job would block the ticket.
            out.update(admitted.detail)
            raise RetryableError(
                f"{LANE} not admitted: {admitted.detail['reason']}",
                retry_at=self._stage.refusal_retry(job, run_id, admitted.detail),
            )
        rid, reserved = admitted, cfg.max_usd_per_build
        out["reserved_usd"] = str(reserved)
        out.update(backend=self._agent.backend, provider=self._agent.provider)

        try:
            # Files a container user left in a test tree may resist removal (Linux): never fail
            # a finished build for that; such leftovers stay in the temp directory.
            run_dir = tempfile.TemporaryDirectory(
                prefix="firstline-fix-build-", ignore_cleanup_errors=True
            )
        except BaseException:
            self._stage.release_quietly(rid)  # the agent never ran: nothing was spent
            raise
        with run_dir as tmp:
            root = Path(tmp)
            try:
                ready = self._prepare(job, row.repo, fix, root, redactor)
                evidence = self._evidence(job, row.repo)
                # The clean-line map of a big repo can take minutes: the agent starts with a
                # full lease, or not at all.
                if ready is not None and not self._stage.hold_lease(job):
                    raise RetryableError(f"{LANE} lease lost while preparing the workspace")
            except BaseException:
                self._stage.release_quietly(rid)
                raise
            if ready is None:
                self._stage.release(rid)
                out["reason"] = "kill_switch"
                raise RetryableError(
                    f"{LANE} not admitted: kill_switch",
                    retry_at=self._stage.kill_switch_retry(job, run_id),
                )
            out["snapshot"] = ready.snapshot
            try:
                building = self._fixes.transition(
                    row.id, FixStatus.BUILDING, expect={FixStatus.APPROVED}
                )
            except BaseException:
                self._stage.release_quietly(rid)
                raise
            if not building:
                self._stage.release(rid)  # approved no more (a second worker took it)
                out["reason"] = "not_approved"
                return RunStatus.SKIPPED
            out["spec_status"] = FixStatus.BUILDING.value
            try:
                return self._run_agent(
                    job,
                    redactor,
                    run_id,
                    hooks,
                    progress,
                    row,
                    spec,
                    repo_spec,
                    ready,
                    evidence,
                    rid,
                    root / "tests",
                )
            except BaseException as exc:
                self._fail_quietly(
                    row.id, [f"error:{type(exc).__name__}"], {FixStatus.BUILDING}, out
                )
                raise

    def _prepare(
        self, job: Job, repo: str, fix: FixRepoSpec, root: Path, redactor: Redactor
    ) -> _Workspace | None:
        """Snapshot, real paths, clean-line map and scratch copy; None when the kill switch
        came on while exporting. A mirror that is not available is a retryable error."""
        info = self._stage.export(self._exporter, job, repo, root / "snapshot")
        if info is None:
            return None
        real_paths = self._stage.real_paths(self._real, repo, info.commit)
        try:
            clean = CleanMap.build(info, self._real)
        except RepoUnavailableError as exc:
            raise self._stage.mirror_unavailable(repo) from exc
        rules = PathRules(paths=fix.paths, allow_manifests=fix.allow_manifests)
        workspace = Workspace.create(
            info,
            root / "scratch",
            clean=clean,
            rules=rules,
            real_paths=real_paths,
            max_files=self._cfg.max_files,
            max_changed_lines=self._cfg.max_changed_lines,
            originals=redactor.originals,
            max_binary_bytes=self._max_binary_bytes,
        )
        return _Workspace(workspace, clean, rules, real_paths, snapshot_meta(info))

    def _evidence(self, job: Job, repo: str) -> str:
        """The finding's code evidence refs in `repo` (never its prose, never ticket text)."""
        found = stored_finding(self._runs, job.source, job.key, job.revision)
        return render_evidence(found, repo) if found is not None else NO_CODE_EVIDENCE

    def _limits(self, reserved: Decimal) -> AgentLimits:
        cfg = self._cfg
        default_cap: int = AgentLimits.model_fields["max_tool_result_chars"].default
        return AgentLimits(
            model=cfg.model,
            effort=cfg.effort,
            max_turns=cfg.max_turns,
            max_tool_calls=cfg.max_tool_calls,
            max_budget_usd=reserved * SDK_BUDGET_SHARE,
            max_spend_usd=reserved,
            max_tool_result_chars=max(
                default_cap, cfg.max_test_output_chars + TEST_ANSWER_HEADROOM
            ),
            max_wall_seconds=cfg.max_wall_seconds,
        )

    def _run_agent(
        self,
        job: Job,
        redactor: Redactor,
        run_id: str,
        hooks: StageHooks,
        progress: Progress,
        row: FixSpecRow,
        spec: FixSpec,
        repo_spec: RepoSpec,
        ready: _Workspace,
        evidence: str,
        rid: int,
        test_root: Path,
    ) -> RunStatus:
        out = progress.output
        cfg = self._cfg
        reserved = cfg.max_usd_per_build
        stop = threading.Event()

        def checkpoint() -> bool:
            # On the job thread only (the adapter's event loop): sqlite stays on its thread.
            keep_going = self._stage.checkpoint(job)
            if not keep_going:
                stop.set()  # kills a test container that is still running
            return keep_going

        try:
            tools = BuildTools(
                ready.workspace,
                self._runner,
                self._real,
                repo=row.repo,
                timeout_s=cfg.test_timeout_seconds,
                max_runs=cfg.max_test_runs,
                max_output_chars=cfg.max_test_output_chars,
                deadline=time.monotonic() + cfg.max_wall_seconds,
                stop=stop,
                test_root=test_root,
            )
            req = BuildRequest(
                run_id=run_id,
                case_key=job.key,
                spec_text=render_spec(spec),
                evidence_text=evidence,
                scratch_root=ready.workspace.scratch_root,
                repo=row.repo,
                redactor=redactor,
                tools=tools,
                limits=self._limits(reserved),
                checkpoint=checkpoint,
            )
        except BaseException:
            self._stage.release_quietly(rid)  # the agent never ran: nothing was spent
            raise
        progress.spent = True
        try:
            result = self._stage.run_agent(
                lambda: self._agent.build_fix(req),
                rid=rid,
                run_id=run_id,
                reserved=reserved,
                out=out,
            )
        finally:
            stop.set()  # the run is over: nothing may keep a container going
        out["sandbox_active"] = result.sandbox_active
        runs = list(tools.runs)
        out["test_runs"] = hooks.stored([self._stored_run(r, redactor) for r in runs], redactor)
        if not result.started:
            # The agent proved no model request was made: nothing was booked, so the spec goes
            # back to approved and the job is tried again a little later (no attempt used).
            # `retryable`: the provider was unavailable, a cause kept apart in the reason.
            reason = PROVIDER_UNAVAILABLE if result.retryable else "agent_not_started"
            out.update(reason=reason, terminal=result.terminal)
            out["agent"] = hooks.stored({"report": None, "error": result.error}, redactor)
            if self._fixes.transition(row.id, FixStatus.APPROVED, expect={FixStatus.BUILDING}):
                out["spec_status"] = FixStatus.APPROVED.value
            progress.spent = False
            if result.retryable:
                # An outage never uses up an approved build's attempts: no limit here.
                raise provider_unavailable(
                    self._runs, job, run_id, LANE, self._clock(), stop_after=None
                )
            raise RetryableError(
                f"{LANE}: agent_not_started", retry_at=self._clock() + NOT_STARTED_RETRY
            )
        return self._conclude(
            job, redactor, run_id, hooks, row, spec, repo_spec, ready, result, runs, out
        )

    def _stored_run(self, run: TestRun, redactor: Redactor) -> dict[str, Any]:
        """A test run for the run output, its tail redacted here (after the agent ended, on
        the job's own thread: the Redactor is not thread-safe). Byte dumps are held back on
        the whole tail first, then it is cut, then redacted."""
        try:
            output, _ = withhold_dumps(run.output_tail)
            tail: str | None = redactor.redact(output[-self._cfg.max_test_output_chars :])
        except Exception:
            tail = None  # cannot be redacted safely: never stored raw
        return {
            "exit_code": run.exit_code,
            # Rounded: the output scrub reads numbers as text, and a raw float's digit run can
            # pass the card check, which would withhold every stored run.
            "duration_s": round(run.duration_s, 2),
            "timed_out": run.timed_out,
            "stopped": run.stopped,
            "error": run.error,
            "passed": run.passed,
            "output_tail": tail,
        }

    def _conclude(
        self,
        job: Job,
        redactor: Redactor,
        run_id: str,
        hooks: StageHooks,
        row: FixSpecRow,
        spec: FixSpec,
        repo_spec: RepoSpec,
        ready: _Workspace,
        result: BuildResult,
        runs: list[TestRun],
        out: dict[str, Any],
    ) -> RunStatus:
        out.update(terminal=result.terminal, turns=result.turns)
        out["tool_calls"] = hooks.stored(
            [c.model_dump(mode="json") for c in result.tool_calls], redactor
        )
        report = result.report
        if report is not None:
            out["report"] = hooks.stored(report.model_dump(mode="json"), redactor)
        if result.terminal != "completed" or report is None:
            done = result.terminal == "completed"
            reason = "no_output" if done else f"terminal:{result.terminal}"
            self._fail(row.id, [reason], {FixStatus.BUILDING}, out)
            return RunStatus.FAILED

        # The change is computed here, from the snapshot and the scratch tree: the agent's
        # account of it is not trusted, and the whole change is checked again.
        workspace = ready.workspace
        change = workspace.change()
        if not change.files:
            self._fail(row.id, ["no_change"], {FixStatus.BUILDING}, out)
            return RunStatus.FAILED
        out["diff"] = hooks.stored(workspace.view_diff(), redactor)
        reasons = check_change(
            change,
            protected=ready.clean.is_protected,
            rules=ready.rules,
            real_paths=ready.real_paths,
            max_files=self._cfg.max_files,
            max_changed_lines=self._cfg.max_changed_lines,
            originals=redactor.originals,
        )
        if reasons:
            stored = hooks.stored(reasons, redactor)
            out["reasons"] = stored
            self._fail(
                row.id,
                reasons if "output" in stored else [WITHHELD_REASONS],
                {FixStatus.BUILDING},
                out,
            )
            return RunStatus.FAILED
        proposal = self._proposal(job, run_id, row, spec, repo_spec, report, runs, change)
        draft = proposal.pr
        assert draft is not None
        # Writeback scrubs this text before it links the spec: a refusal there would leave a
        # built spec no click can reach. The same scrub now, while the spec is building.
        checked = hooks.stored([draft.title, draft.body, draft.branch], redactor)
        if "output" not in checked:
            out["pr_text"] = checked
            self._fail(row.id, [PR_TEXT_WITHHELD], {FixStatus.BUILDING}, out)
            return RunStatus.FAILED
        if not self._fixes.transition(
            row.id, FixStatus.BUILT, expect={FixStatus.BUILDING}, build_run_id=run_id
        ):
            log.error("fix spec %s was not building when its build finished", row.id)
            out["reason"] = "spec_changed"
            return RunStatus.FAILED
        out["spec_status"] = FixStatus.BUILT.value

        self._stage.renew(job)
        retry_at: datetime | None = None
        try:
            outcome = hooks.submit(proposal, job)
        except RetryableError as exc:
            # Not sent, for a passing reason (rate limit, host down, a token not set yet): keep
            # the paid-for build and open the PR from a fix_pr job when the error says, or
            # shortly.
            out["outcomes"] = ["error"]
            retry_at = exc.retry_at or self._clock() + PR_RETRY
        except PermanentError as exc:
            # Not sent and never will be: free the ticket. Any other error may mean the PR
            # exists, so the spec stays built.
            why = f"{NOT_SENT}: {hooks.safe_error(exc, redactor)}"
            self._fail_quietly(row.id, [why], {FixStatus.BUILT}, out)
            raise
        else:
            out["outcomes"] = [outcome.value]
            if outcome in _PR_LATER:
                at_cap = outcome is WriteOutcome.REFUSED_CAP
                retry_at = next_utc_day(self._clock()) if at_cap else self._clock() + PR_RETRY
        built = self._fixes.get(row.id)
        if built is not None and built.status is FixStatus.BUILT and built.outbox_id is None:
            # Refused before Writeback linked the spec: nothing can open this build any more.
            self._fail(row.id, [f"draft PR {out['outcomes'][0]}"], {FixStatus.BUILT}, out)
            return RunStatus.FAILED
        if retry_at is not None:
            self._open_later(job, retry_at, out)
        return RunStatus.DONE

    def _open_later(self, job: Job, at: datetime, out: dict[str, Any]) -> None:
        """Queue the revision's fix_pr job, not before `at`, to open the built change."""
        args = (job.source, job.key, job.revision)
        if not self._queue.enqueue(*args, stage=PR_STAGE, not_before=at):
            self._queue.rearm(*args, stage=PR_STAGE)  # a finished one; a waiting one stays
        out["pr_retry_at"] = iso(at)

    def _proposal(
        self,
        job: Job,
        run_id: str,
        row: FixSpecRow,
        spec: FixSpec,
        repo_spec: RepoSpec,
        report: BuildReport,
        runs: Sequence[TestRun],
        change: Change,
    ) -> ActionProposal:
        fix = repo_spec.fix
        assert fix is not None  # checked before the build
        marker = f"{RUN_MARKER_PREFIX}{run_id}"
        draft = PullRequestDraft(
            repo=row.repo,
            upstream=fix.github,
            fork=fix.fork,
            base_branch=repo_spec.default_branch,  # the branch the mirror tracks
            branch=branch_name(job.key, run_id),
            title=_pr_title(spec.title),
            body=pr_body(spec, report, runs, row.decided_by or "an approver", job.key, marker),
            change=change,
            marker=marker,
        )
        return ActionProposal(
            kind=ActionKind.DRAFT_PR,
            run_id=run_id,
            source=job.source,
            key=job.key,
            revision=job.revision,
            stage=BUILD_STAGE,
            pr=draft,
        )

    # -- fix_pr ------------------------------------------------------------------------------

    def _suggested(self, outbox_id: int, job: Job) -> ActionProposal | None:
        """The proposal stored on the spec's `draft_pr` row, if it is this ticket's."""
        r = self._conn.execute(
            "SELECT payload_json FROM outbox WHERE id=? AND kind=? AND source=? AND key=?",
            (outbox_id, ActionKind.DRAFT_PR.value, job.source, job.key),
        ).fetchone()
        if r is None:
            return None
        try:
            proposal = ActionProposal.model_validate(json.loads(r["payload_json"]))
        except (ValueError, ValidationError):
            return None
        return proposal if proposal.pr is not None else None

    def _pr_wait(self) -> str | None:
        """Why a `fix_pr` job cannot write now (either kill switch, or `draft_pr` off or in
        shadow, the settings override beating the configured mode), else None."""
        if self._pr_stage.kill_switch_on():
            return "kill_switch"
        mode = effective_mode(
            ActionKind.DRAFT_PR,
            self._settings.autonomy_mode(ActionKind.DRAFT_PR, self._draft_pr_mode),
            kill_switch=False,
        )
        return f"draft_pr_{mode.value}" if mode in (Mode.OFF, Mode.SHADOW) else None

    def _resubmit(
        self, job: Job, redactor: Redactor, run_id: str, hooks: StageHooks, progress: Progress
    ) -> RunStatus:
        out = progress.output
        row = self._fixes.for_revision(job.source, job.key, job.revision)
        if row is None or row.status is not FixStatus.BUILT or row.outbox_id is None:
            out["reason"] = "not_built"
            return RunStatus.SKIPPED
        out.update(spec_id=row.id, outbox_id=row.outbox_id)
        wait = self._pr_wait()
        if wait is not None:
            # Nothing may be written now: wait, never shadow and ack the change away.
            out["reason"] = wait
            raise RetryableError(
                f"{PR_STAGE} waits: {wait}",
                retry_at=self._pr_stage.kill_switch_retry(job, run_id, reason=wait),
            )
        stored = self._suggested(row.outbox_id, job)
        if stored is None or stored.pr is None:
            out["reason"] = "no_proposal"
            return RunStatus.SKIPPED
        # The PR's parent is the snapshot commit and its real content is read there.
        try:
            self._real.real_paths(row.repo, stored.pr.change.base_commit)
        except RepoUnavailableError:
            raise PermanentError("base commit not in mirror") from None
        proposal = stored.model_copy(
            update={
                "run_id": run_id,
                "stage": PR_STAGE,
                "payload": {**stored.payload, "suggested_outbox_id": str(row.outbox_id)},
            }
        )
        try:
            outcome = hooks.submit(proposal, job)
        except RetryableError as exc:
            # Not sent, for a passing reason: try again shortly, not at once.
            raise RetryableError(
                str(exc), retry_at=exc.retry_at or self._clock() + PR_RETRY
            ) from exc
        except PermanentError as exc:
            why = f"{NOT_SENT}: {hooks.safe_error(exc, redactor)}"
            self._fail_quietly(row.id, [why], {FixStatus.BUILT}, out)
            raise
        out["outcomes"] = [outcome.value]
        if outcome is WriteOutcome.REFUSED_CAP:
            tomorrow = next_utc_day(self._clock())
            raise RetryableError(
                f"draft PR daily cap reached for {row.repo}; retry after {_stamp(tomorrow)}",
                retry_at=tomorrow,
            )
        return RunStatus.DONE
