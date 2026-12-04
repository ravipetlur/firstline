"""The fix_spec stage: one read-only agent run drafts a fix spec for a high-confidence finding.

The worker claims a fix_spec-stage job (queued by a finished investigation), re-fetches the
case, re-checks its revision and builds its Redactor as for investigate, then calls
`FixSpecJob.run(job, case, redactor)` and acks the job when it returns. A failure after the
agent was called is never retried.

`run`, in order (the shared steps are `agent_stage.AgentStage`'s):
1. Extends the lease to LEASE_SECONDS, never reviving a lapsed one; a lost lease before the
   start is a retryable error.
2. Loads the checked finding the investigate run stored for (source, key, revision) (never
   recomputed): none, or one withheld by the output scrub, is SKIPPED (`no_finding`).
3. `wants` again, short of the kill switch: the lane on, `draft_pr` not off (the settings
   override beats the configured mode, as Writeback reads it), the candidate rules
   (`lanes.fix.fix_candidate`) and no blocking spec for the ticket; else SKIPPED.
4. The kill switch: SKIPPED (no spec is drafted while it is on; the investigation's handoff
   checks it too). Then `max_specs_per_day` (runs that spent or still hold a reservation
   today) and the reservation of `max_usd_per_spec` as the run's own cap: a refusal is a
   `RetryableError` with `retry_at` (the next UTC day; the next month for the month budget),
   so the worker defers the candidate without using an attempt and the run is SKIPPED
   (`deferred: <why>`).
5. Exports a snapshot of the one repo into a fresh temporary directory (removed afterwards);
   then the lease is extended and the kill switch re-read (SKIPPED, the reservation
   released). Reads the real tree's paths at the snapshot's commit. A mirror that is not
   available is a retryable error, the reservation released.
6. Builds the request: the redacted case as investigate shows it (minus Firstline's own
   notes), the stored triage verdict, the finding, the one repo (and only it for the tools),
   the configured log queries; the SDK gets 0.8x the reservation.
7. Calls the agent and settles the ledger (`agent_spend.settle_agent_run`). `started=False`
   is released and SKIPPED (`agent_not_started`); with `retryable` (the provider was
   unavailable) the job is deferred a few minutes, no attempt used, with a warning logged;
   after PROVIDER_DEFERRAL_LIMIT such deferrals in a row (about an hour) it is no longer
   deferred and uses its attempts.
8. A terminal other than `completed`, or no spec, stores an `invalid` spec row (reason
   `terminal:<state>` or `no_output`); the run is FAILED and proposes nothing.
9. Re-checks the revision: a newer one stores a `superseded` spec row (run SUPERSEDED).
10. `validate_spec` (paths against the snapshot, the real tree and the repo's path rules,
    `max_files`, copied ticket text, the scrub): reasons store an `invalid` row (run FAILED).
    Otherwise the spec is stored `pending`, unless a blocking spec for the ticket appeared
    meanwhile (then `invalid`), and, when Slack is configured, "Fix spec ready for review"
    is proposed as a `slack_message`.

The spec stored on a row is the model's spec only when it passes the output scrub; otherwise
the row holds what was withheld. Reasons never echo model text that failed a check.
"""

from __future__ import annotations

import sqlite3
import tempfile
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any, cast

from pydantic import ValidationError

from firstline import prompts
from firstline.actions.models import ActionProposal
from firstline.autonomy import ActionKind, Mode, effective_mode
from firstline.case import Case
from firstline.clock import utcnow
from firstline.config import FixConfig
from firstline.connectors.base import RetryableError
from firstline.connectors.code.catalog import RepoSpec
from firstline.engine import investigate_job as investigate
from firstline.engine.agent_spend import (
    PROVIDER_UNAVAILABLE,
    SDK_BUDGET_SHARE,
    provider_unavailable,
)
from firstline.engine.agent_stage import AgentStage, Progress, Refusal
from firstline.engine.fix_rules import PathRules, validate_spec
from firstline.engine.investigate_job import (
    RecordingTools,
    StageHooks,
    snapshot_meta,
    stored_verdict,
    triage_summary,
    without_own_notes,
)
from firstline.lanes._prompting import render_case
from firstline.lanes.fix import fix_candidate, render_finding, spec_ready_message
from firstline.lanes.investigate import CheckedFinding
from firstline.llm.ledger import Ledger
from firstline.llm.pricing import Pricing
from firstline.ports.agent import AgentLimits, AgentTools, CodeAgent, SpecRequest, SpecResult
from firstline.ports.code import RealCodeReader, SnapshotExporter, SnapshotInfo
from firstline.safety.redact import Redactor
from firstline.store import Job, JobQueue, RunStatus, RunStore, SettingsStore
from firstline.store.fixes import FixStatus, FixStore

__all__ = [
    "LANE",
    "LEASE_SECONDS",
    "PROMPT_TAG",
    "STAGE",
    "FixSpecJob",
    "stored_finding",
]

STAGE = "fix_spec"
LANE = "fix_spec"
PROMPT_TAG = "fix_spec@1"
LEASE_SECONDS = 900
BLOCKED_REASON = "the ticket already has an open fix spec"
WITHHELD_REASON = "spec text fails the output scrub"


def _output(stored: dict[str, Any] | None, *path: str) -> Any:
    """`stored[path[0]][path[1]]...`, or None where a level is missing or not an object."""
    value: Any = stored
    for key in path:
        if not isinstance(value, dict):
            return None
        value = cast(dict[str, Any], value).get(key)
    return value


def stored_finding(runs: RunStore, source: str, key: str, revision: str) -> CheckedFinding | None:
    """The checked finding of the newest DONE investigate run for (source, key, revision);
    None when there is none or the output scrub withheld it."""
    stored = runs.latest_output(
        source, key, revision, stage=investigate.STAGE, lane=investigate.LANE
    )
    raw = _output(stored, "agent", "output", "finding")
    if not isinstance(raw, dict):
        return None
    try:
        return CheckedFinding.model_validate(raw)
    except ValidationError:
        return None


def _labels(case: Case) -> list[str]:
    """The ticket's labels: sources keep them comma-joined in `fields["labels"]`."""
    return [p.strip() for p in case.fields.get("labels", "").split(",") if p.strip()]


def _ticket_texts(shown: Case) -> list[str]:
    """What the agent was shown of the ticket, as prose the spec must not copy."""
    return [shown.title, shown.body, *(c.body for c in shown.comments)]


class FixSpecJob:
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
        tools_factory: Callable[[Case, Redactor], AgentTools],
        repos: Mapping[str, RepoSpec],
        cfg: FixConfig,
        fixes: FixStore,
        settings_conn: sqlite3.Connection,
        draft_pr_mode: Mode,
        clock: Callable[[], datetime] = utcnow,
        log_query_names: Sequence[str] = (),
        allowed_hosts: frozenset[str] = frozenset(),
        config_kill_switch: bool = False,
        bot_account_ids: frozenset[str] = frozenset(),
        slack_configured: bool = False,
    ) -> None:
        """`exporter` and `real` are the code reader's (redacted snapshot, real tree). `repos`
        is the catalog by name: a repo is a fix repo when it has a `fix:` block.
        `tools_factory` gets the redacted case and its Redactor. `draft_pr_mode` is the
        configured `autonomy.draft_pr`; the settings override is read on every check, as
        Writeback reads it. `log_query_names` are the configured log queries the agent may
        call. `allowed_hosts` are the scrub's (links to them are fine in a spec).
        `config_kill_switch` is `safety.kill_switch`. `bot_account_ids` mark Firstline's own
        notes, which the agent is not shown. `slack_configured`: Writeback has a Slack
        notifier and channel."""
        self._runs = runs
        self._agent = agent
        self._exporter = exporter
        self._real = real
        self._tools_factory = tools_factory
        self._repos = dict(repos)
        self._fix_repos = frozenset(n for n, spec in repos.items() if spec.fix is not None)
        self._cfg = cfg
        self._fixes = fixes
        self._settings = SettingsStore(settings_conn, clock=clock)
        self._clock = clock
        self._draft_pr_mode = draft_pr_mode
        self._log_queries = list(log_query_names)
        self._allowed_hosts = allowed_hosts
        self._bots = bot_account_ids
        self._slack_configured = slack_configured
        self._stage = AgentStage(
            lane=LANE,
            lease_seconds=LEASE_SECONDS,
            queue=queue,
            runs=runs,
            ledger=ledger,
            pricing=pricing,
            settings_conn=settings_conn,
            prompt_tag=PROMPT_TAG,
            prompt_sha=prompts.load(PROMPT_TAG).sha256,  # ties ledger rows to the prompt
            model=cfg.model,
            clock=clock,
            config_kill_switch=config_kill_switch,
        )
        self._hooks: StageHooks | None = None

    @property
    def cfg(self) -> FixConfig:
        return self._cfg

    def attach(self, hooks: StageHooks) -> None:
        """Called by the worker that runs this stage."""
        self._hooks = hooks

    def kill_switch_on(self) -> bool:
        return self._stage.kill_switch_on()

    def draft_pr_mode(self) -> Mode:
        """`draft_pr`'s mode right now, read as Writeback reads it: the settings override beats
        the configured mode (an unreadable one reads as at most shadow), then the caps and
        both kill switches apply."""
        return effective_mode(
            ActionKind.DRAFT_PR,
            self._settings.autonomy_mode(ActionKind.DRAFT_PR, self._draft_pr_mode),
            kill_switch=self.kill_switch_on(),
        )

    def wants(self, job: Job, case: Case, finding: CheckedFinding) -> bool:
        """Whether this ticket should get a fix spec now: every candidate rule, the kill
        switch included (the daily cap is the stage's own check)."""
        repo, _ = self._candidate(job, case, finding)
        return repo is not None and not self.kill_switch_on()

    def _candidate(self, job: Job, case: Case, finding: CheckedFinding) -> tuple[str | None, str]:
        """(repo, "") when the ticket is a fix candidate now, short of the kill switch; else
        (None, why)."""
        if not self._cfg.enabled:
            return None, "disabled"
        if self.draft_pr_mode() == Mode.OFF:
            return None, "draft_pr_off"
        repo = fix_candidate(
            finding,
            fix_repos=self._fix_repos,
            labels=_labels(case),
            skip_labels=self._cfg.skip_labels,
        )
        if repo is None:
            return None, "not_a_candidate"
        if self._fixes.blocking(job.source, job.key) is not None:
            return None, "blocking_fix"
        return repo, ""

    # -- entry point -----------------------------------------------------------------------

    def run(self, job: Job, case: Case, redactor: Redactor) -> None:
        hooks = self._hooks
        if hooks is None:
            raise RuntimeError("FixSpecJob is not attached to a worker")
        self._stage.run(
            job,
            redactor,
            hooks,
            lambda run_id, progress: self._execute(job, case, redactor, run_id, hooks, progress),
        )

    # -- steps -----------------------------------------------------------------------------

    def _execute(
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
        finding = stored_finding(self._runs, job.source, job.key, job.revision)
        if finding is None:
            out["reason"] = "no_finding"
            return RunStatus.SKIPPED
        repo, why = self._candidate(job, case, finding)
        if repo is None:
            out["reason"] = why
            return RunStatus.SKIPPED
        admitted = self._stage.admit(
            run_id,
            cap="max_specs_per_day",
            max_per_day=cfg.max_specs_per_day,
            usd=cfg.max_usd_per_spec,
        )
        if isinstance(admitted, Refusal):
            out.update(admitted.detail)
            if admitted.detail.get("reason") == "kill_switch":
                return admitted.status
            # The daily cap or the budget: the candidate waits for its slot, never dropped.
            raise RetryableError(
                f"{LANE} not admitted: {admitted.detail['reason']}",
                retry_at=self._stage.refusal_retry(job, run_id, admitted.detail),
            )
        rid, reserved = admitted, cfg.max_usd_per_spec
        out.update(reserved_usd=str(reserved), repo=repo)
        out.update(backend=self._agent.backend, provider=self._agent.provider)

        try:
            redacted = redactor.redact_case(case)  # the worker already proved this succeeds
            shown = without_own_notes(case, redacted, self._bots)
            verdict = stored_verdict(self._runs, job)
            # A fresh directory per run: the exporter refuses an existing <root>/<repo>.
            run_dir = tempfile.TemporaryDirectory(prefix="firstline-fix-spec-")
        except BaseException:
            self._stage.release_quietly(rid)  # the agent never ran: nothing was spent
            raise
        with run_dir as tmp:
            root = Path(tmp)
            try:
                info = self._stage.export(self._exporter, job, repo, root)
                if info is None:  # the kill switch came on while exporting
                    self._stage.release(rid)
                    out["reason"] = "kill_switch"
                    return RunStatus.SKIPPED
                real_paths = self._stage.real_paths(self._real, repo, info.commit)
                tools = RecordingTools(self._tools_factory(redacted, redactor), [repo])
                req = SpecRequest(
                    run_id=run_id,
                    case_key=job.key,
                    case_text=render_case(shown),
                    triage_summary="unavailable" if verdict is None else triage_summary(verdict),
                    finding_text=render_finding(finding),
                    snapshot_root=root,
                    repo=repo,
                    repos=[repo],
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
                    checkpoint=lambda: self._stage.checkpoint(job),
                )
            except BaseException:
                self._stage.release_quietly(rid)  # the agent never ran: nothing was spent
                raise
            out["snapshot"] = snapshot_meta(info)
            progress.spent = True
            result = self._stage.run_agent(
                lambda: self._agent.draft_spec(req),
                rid=rid,
                run_id=run_id,
                reserved=reserved,
                out=out,
            )
            out["sandbox_active"] = result.sandbox_active
            if not result.started:
                if result.retryable:
                    # The provider was unavailable: nothing was billed, so the job waits a
                    # few minutes (no attempt used) and tries again, up to
                    # PROVIDER_DEFERRAL_LIMIT times in a row; then it uses its attempts.
                    out.update(reason=PROVIDER_UNAVAILABLE, terminal=result.terminal)
                    out["agent"] = hooks.stored({"spec": None, "error": result.error}, redactor)
                    progress.spent = False
                    raise provider_unavailable(self._runs, job, run_id, LANE, self._clock())
                # The agent proved no model request was made: nothing was booked.
                out.update(reason="agent_not_started", terminal=result.terminal)
                out["agent"] = hooks.stored({"spec": None, "error": result.error}, redactor)
                return RunStatus.SKIPPED
            return self._conclude(
                job, run_id, redactor, shown, repo, result, info, real_paths, tools, hooks, out
            )

    def _conclude(
        self,
        job: Job,
        run_id: str,
        redactor: Redactor,
        shown: Case,
        repo: str,
        result: SpecResult,
        info: SnapshotInfo,
        real_paths: frozenset[str],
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
        spec = result.spec
        dumped = spec.model_dump(mode="json") if spec is not None else None
        out["agent"] = hooks.stored({"spec": dumped, "error": result.error}, redactor)
        # The spec as a row keeps it: the model's text only when it passes the output scrub.
        stored_spec: dict[str, Any] = (
            hooks.stored(dumped, redactor) if dumped is not None else {"output": {}}
        )
        row_spec = cast(dict[str, Any], stored_spec.get("output", stored_spec))

        def store(status: FixStatus, reasons: Sequence[str] = ()) -> None:
            spec_id = self._fixes.add(
                source=job.source,
                key=job.key,
                revision=job.revision,
                run_id=run_id,
                repo=repo,
                status=status,
                spec=row_spec,
                reasons=reasons,
            )
            out.update(spec_id=spec_id, spec_status=status.value)
            if reasons:
                out["reasons"] = list(reasons)

        if result.terminal != "completed" or spec is None:
            store(
                FixStatus.INVALID,
                [f"terminal:{result.terminal}" if result.terminal != "completed" else "no_output"],
            )
            return RunStatus.FAILED
        if hooks.revision(job) != job.revision:
            store(FixStatus.SUPERSEDED)
            return RunStatus.SUPERSEDED

        fix = self._repos[repo].fix
        assert fix is not None  # a candidate repo has a fix block
        reasons = validate_spec(
            spec,
            snapshot_files=frozenset(info.files),
            real_paths=real_paths,
            rules=PathRules(paths=fix.paths, allow_manifests=fix.allow_manifests),
            max_files=self._cfg.max_files,
            ticket_texts=_ticket_texts(shown),
            originals=redactor.originals,
            allowed_hosts=self._allowed_hosts,
        )
        if not reasons and "output" not in stored_spec:
            reasons = [WITHHELD_REASON]
        if reasons:
            store(FixStatus.INVALID, reasons)
            return RunStatus.FAILED
        # One fix per ticket: a blocking spec stored while this one ran (another revision's
        # job, when the stage runs more than one at a time) wins.
        if self._fixes.blocking(job.source, job.key) is not None:
            store(FixStatus.INVALID, [BLOCKED_REASON])
            return RunStatus.FAILED
        store(FixStatus.PENDING)

        outcomes: list[str] = []
        out["outcomes"] = outcomes
        if self._slack_configured:
            self._stage.renew(job)
            proposal = ActionProposal(
                kind=ActionKind.SLACK_MESSAGE,
                run_id=run_id,
                source="",
                key="",
                revision="",
                stage=STAGE,
                slack=spec_ready_message(job.key, repo),
            )
            outcomes.append(hooks.submit(proposal, job).value)
        return RunStatus.DONE
