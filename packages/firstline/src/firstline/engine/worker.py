"""Worker: claim a job, run the lanes on redacted text, hand every proposal to Writeback.

Wiring (Writeback needs `worker.originals`, the worker needs Writeback):

    worker = Worker(..., writeback=None, ...)
    wb = Writeback(..., originals=worker.originals, ...)
    worker.writeback = wb

Startup: `start()` releases ledger reservations older than one hour (crash leftovers). It runs
once, automatically at the top of the first `run_once()`; call it earlier if you prefer.

`originals(ref)` accepts a case key or a run id and returns the redaction originals for the job
in flight only (Writeback passes the proposal's run id). Entries are dropped when the job
finishes, so raw PII is not retained; any other ref raises KeyError (Writeback fails closed).

Lanes run to completion before anything is submitted. A BudgetExceeded (or any failure) in a
later lane therefore discards earlier lanes' outputs: there is no partial submit.

Stages: a job is `triage` (the lanes above), `investigate`, or one of the fix lane's
`fix_spec`, `fix_build` and `fix_pr`. When a triage job has submitted every proposal, its ack
and the enqueue of the investigate job for the same (source, key, revision) commit in one
transaction on `conn` (which must be the queue's connection, as `app.build_app` wires it), and
only when the investigate lane is enabled, the verdict's route is in `on_routes` and the
finding could reach someone (for a source without internal notes, only through Slack:
`InvestigateJob.has_visible_output`). A crash before that commit replays the triage job: its
writes dedupe in the outbox and the enqueue happens exactly once. An investigate job runs
`InvestigateJob.run` (see `engine/investigate_job.py`) and never touches triage's results; its
ack and, after a DONE run whose stored finding `FixSpecJob.wants`, the enqueue of the
`fix_spec` job commit the same way. A `fix_spec` job runs `FixSpecJob.run`; `fix_build` runs
`FixBuildJob.run` and `fix_pr` `FixBuildJob.run_pr`. Those two re-fetch and redact the case but
skip the revision check: a ticket edit after an approval does not cancel the build or its PR.
An approved build is never dropped:
- a case that can no longer be redacted safely fails the approved spec (`redaction`), in the
  same transaction as the job's ack, so the ticket is not left blocked;
- a source outage while re-fetching the case (a retryable error naming no time) defers the
  job SOURCE_RETRY on, without using an attempt;
- with the lane off (or not wired) `fix_build` and `fix_pr` jobs are not claimed: they wait for
  the lane; one claimed all the same is deferred LANE_OFF_RETRY on, never acked away;
- a `fix_build` or `fix_pr` job that is dead-lettered (a permanent error, its attempts used
  up, or a lease that lapsed at its last attempt) fails the spec if it is still `approved` or
  `building` (`job_dead`, audited), in the dead-letter's own transaction; a `built` spec stays
  built (the timeline shows the dead job, and a new click re-arms it). `requeue-dead` still
  requeues the job, which then finds nothing to build.
A `fix_spec` job whose lane is off (or not wired) is acked as SKIPPED.

Every claim passes the stages' concurrency caps (`investigate`, `fix_spec` and `fix_build` from
their lanes' `max_concurrent`, `fix_pr` one at a time) and, when the worker was given
`stages`, takes only jobs of those stages (`firstline run --stages`). With a `FixStore`, every
pass first expires pending fix specs older than `lanes.fix.spec_ttl_days`, and built changes
nobody opened in that time (`FixStore.expire_built`).
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from pydantic import BaseModel, ValidationError

from firstline.actions.models import ActionProposal
from firstline.actions.writeback import Writeback, WriteOutcome
from firstline.case import Case, case_revision
from firstline.clock import utcnow
from firstline.config import FixConfig, InvestigateConfig
from firstline.connectors.base import PermanentError, RetryableError, TicketReader
from firstline.engine.fix_build_job import BUILD_STAGE as FIX_BUILD
from firstline.engine.fix_build_job import PR_STAGE as FIX_PR
from firstline.engine.fix_build_job import FixBuildJob
from firstline.engine.fix_spec_job import STAGE as FIX_SPEC
from firstline.engine.fix_spec_job import FixSpecJob, stored_finding
from firstline.engine.investigate_job import STAGE as INVESTIGATE
from firstline.engine.investigate_job import InvestigateJob, StageHooks
from firstline.lanes.base import ContextPack, Lane, LaneContext, LaneResult
from firstline.lanes.triage import TriageVerdict
from firstline.llm.gateway import LLMGateway
from firstline.llm.ledger import Ledger
from firstline.llm.types import (
    BudgetExceeded,
    LLMRefusal,
    LLMRetryable,
    schema_error_summary,
)
from firstline.safety.redact import RedactionError, Redactor
from firstline.safety.scrub import scrub
from firstline.store import Job, JobQueue, RunStatus, RunStore, audit
from firstline.store.cases import CaseSnapshotStore
from firstline.store.db import transaction
from firstline.store.fixes import FixStatus, FixStore

log = logging.getLogger(__name__)

ACTOR = "engine"
STALE_RESERVATION_AGE = timedelta(hours=1)
TRIAGE = "triage"
# Every job stage, in pipeline order (`firstline run --stages` takes these names).
STAGES: tuple[str, ...] = (TRIAGE, INVESTIGATE, FIX_SPEC, FIX_BUILD, FIX_PR)
FIX_STAGES: frozenset[str] = frozenset({FIX_SPEC, FIX_BUILD, FIX_PR})
# How long an approved build or PR job waits when it cannot run now (it is never dropped).
SOURCE_RETRY = timedelta(minutes=5)  # the ticket source did not answer
LANE_OFF_RETRY = timedelta(hours=1)  # the fix lane is off
SNAPSHOT_TITLE_CHARS = 200
SNAPSHOT_EXCERPT_CHARS = 600
JOB_DEAD = "job_dead"  # why a spec failed when its build job was dead-lettered


def _string_leaves(value: Any) -> list[str]:
    """Every string in a JSON-like value (dict keys included, numbers as text, bools skipped),
    depth first."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, bool):
        return []
    if isinstance(value, int | float):
        return [str(value)]
    if isinstance(value, dict):
        out: list[str] = []
        for k, v in value.items():  # pyright: ignore[reportUnknownVariableType]
            out += _string_leaves(k) + _string_leaves(v)
        return out
    if isinstance(value, list | tuple):
        return [s for item in value for s in _string_leaves(item)]  # pyright: ignore[reportUnknownVariableType]
    return []


def _short(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {str(exc)[:200]}"


def retry_later(
    queue: JobQueue,
    job: Job,
    exc: BaseException,
    error: str,
    *,
    on_dead: Callable[[Job], None] | None = None,
) -> None:
    """Hand a retryable failure back to the queue: deferred until the error's `retry_at`
    without using an attempt when it names one, else queued again (an attempt used; dead
    once none is left, when `on_dead` runs in the same transaction)."""
    retry_at = exc.retry_at if isinstance(exc, RetryableError) else None
    if retry_at is not None:
        queue.defer(job, retry_at, error)
    else:
        queue.fail(job, error, retryable=True, on_dead=on_dead)


class Worker:
    def __init__(
        self,
        *,
        queue: JobQueue,
        runs: RunStore,
        readers: dict[str, TicketReader],
        lanes: list[Lane],
        writeback: Writeback | None,
        gateway: LLMGateway,
        pack: ContextPack,
        redactor_secret: bytes,
        worker_id: str,
        bot_account_ids: frozenset[str],
        ledger: Ledger,
        conn: sqlite3.Connection,
        allowed_hosts: frozenset[str] = frozenset(),
        investigate: InvestigateJob | None = None,
        fix_spec: FixSpecJob | None = None,
        fix_build: FixBuildJob | None = None,
        fixes: FixStore | None = None,
        stages: frozenset[str] | None = None,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        """`fix_spec` and `fix_build` run the fix lane's stages (`fix_build` serves `fix_pr`
        too); `fixes` (on `conn`) expires pending specs. `stages`: claim only jobs of these
        stages (None: every stage)."""
        if stages is not None and (unknown := sorted(stages - set(STAGES))):
            raise ValueError(f"unknown stage(s) {', '.join(unknown)}; stages: {', '.join(STAGES)}")
        self._queue = queue
        self._runs = runs
        self._readers = readers
        self._lanes = lanes
        self.writeback = writeback
        self._gateway = gateway
        self._pack = pack
        self._secret = redactor_secret
        self._worker_id = worker_id
        self._bots = bot_account_ids
        self._ledger = ledger
        self._conn = conn
        self._allowed_hosts = allowed_hosts
        self._snapshots = CaseSnapshotStore(conn)
        self._started = False
        # Redactors (and so raw PII originals) of the job in flight only, keyed by case key
        # and by run id; dropped as soon as the job finishes.
        self._active: dict[str, Redactor] = {}
        self._investigate = investigate
        self._fix_spec = fix_spec
        self._fix_build = fix_build
        self._fixes = fixes
        self._clock = clock
        claimable = set(STAGES if stages is None else stages)
        if fix_build is None or not fix_build.cfg.enabled:
            claimable -= {FIX_BUILD, FIX_PR}  # they wait for the lane (an approval is kept)
        self._stages = None if claimable == set(STAGES) else frozenset(claimable)
        # Passed on every claim, lane on or off: queued jobs stay capped either way.
        inv_cfg = investigate.cfg if investigate is not None else InvestigateConfig()
        self._fix_cfg = (
            fix_spec.cfg
            if fix_spec is not None
            else fix_build.cfg
            if fix_build is not None
            else FixConfig()
        )
        self._stage_limits = {
            INVESTIGATE: inv_cfg.max_concurrent,
            FIX_SPEC: self._fix_cfg.max_concurrent,
            FIX_BUILD: self._fix_cfg.max_concurrent,
            FIX_PR: 1,
        }
        hooks = StageHooks(
            hold=self._hold,
            submit=self._submit,
            revision=self._revision,
            stored=self._stored_json,
            safe_error=self._safe_error,
        )
        for stage in (investigate, fix_spec, fix_build):
            if stage is not None:
                stage.attach(hooks)

    def start(self) -> None:
        if self._started:
            return
        self._started = True
        self._ledger.release_stale(older_than=STALE_RESERVATION_AGE)

    def originals(self, ref: str) -> frozenset[str]:
        """Originals for the in-flight job, by case key or run id.

        Raises KeyError for anything else (including a finished job), so Writeback fails
        closed before posting.
        """
        return self._active[ref].originals

    def _audit(self, event: str, detail: dict[str, Any]) -> None:
        audit(self._conn, actor=ACTOR, event=event, detail=detail)

    # -- main loop step ----------------------------------------------------------------

    def run_once(self) -> bool:
        if self.writeback is None:
            raise RuntimeError("Worker.writeback is not set")
        self.start()
        if self._fixes is not None:
            ttl = timedelta(days=self._fix_cfg.spec_ttl_days)
            self._fixes.expire_pending(ttl)
            self._fixes.expire_built(ttl)
        job = self._queue.claim(
            self._worker_id,
            stage_limits=self._stage_limits,
            stages=self._stages,
            on_dead=self._on_dead,
        )
        if job is None:
            return False
        open_runs: list[str] = []
        try:
            self._process(job, open_runs)
        except LLMRefusal as exc:
            self._finish_open(open_runs, RunStatus.REFUSED, {"error": self._safe_error(exc)})
            self._audit(
                "engine.llm_refused", {"source": job.source, "key": job.key, "job_id": job.id}
            )
            self._queue.ack(job)
        except BudgetExceeded as exc:
            self._finish_open(open_runs, RunStatus.REFUSED, {"error": self._safe_error(exc)})
            self._queue.ack(job)
        except (RetryableError, LLMRetryable) as exc:
            error = self._safe_error(exc)
            self._finish_open(open_runs, RunStatus.FAILED, {"error": error})
            retry_later(self._queue, job, exc, error, on_dead=self._on_dead)
        except (PermanentError, ValidationError) as exc:
            error = self._safe_error(exc)
            self._finish_open(open_runs, RunStatus.FAILED, {"error": error})
            self._queue.fail(job, error, retryable=False, on_dead=self._on_dead)
        except Exception as exc:
            # Unknown failure (possibly mid-write): never retry blindly. No traceback in the
            # log: frames and messages can carry ticket or model text.
            error = self._safe_error(exc)
            log.error("job %s failed unexpectedly: %s", job.id, error)
            self._finish_open(open_runs, RunStatus.FAILED, {"error": error})
            self._queue.fail(job, error, retryable=False, on_dead=self._on_dead)
        finally:
            self._active.clear()  # one job at a time: nothing else is in flight
        return True

    def _safe_error(self, exc: BaseException, redactor: Redactor | None = None) -> str:
        """Error text fit to store or log: model output never, scrub-clean text only.

        A ValidationError keeps only `loc:type` pairs (its str embeds the input). Any other
        message is scrubbed with the in-flight job's originals; on any violation only the
        exception type name is kept.
        """
        if isinstance(exc, ValidationError):
            return f"{type(exc).__name__}: {schema_error_summary(exc)}"[:300]
        text = _short(exc)
        originals: set[str] = set()
        for r in [*self._active.values(), *([redactor] if redactor is not None else [])]:
            originals |= r.originals
        result = scrub(text, originals=frozenset(originals), allowed_hosts=self._allowed_hosts)
        return text if result.ok else type(exc).__name__

    def _finish_open(self, open_runs: list[str], status: RunStatus, output: dict[str, Any]) -> None:
        for rid in open_runs:
            self._runs.finish(rid, status, output)
        open_runs.clear()

    def _process(self, job: Job, open_runs: list[str]) -> None:
        if job.stage == INVESTIGATE:
            self._process_investigate(job)
            return
        if job.stage in FIX_STAGES:
            self._process_fix(job)
            return
        if job.stage != TRIAGE:
            raise PermanentError(f"unknown job stage {job.stage!r}")
        prepared = self._prepare(job)
        if prepared is None:
            return
        case, redactor, redacted = prepared
        self._record_snapshot(job, redacted, redactor)

        prior: dict[str, BaseModel] = {}
        done: list[tuple[str, LaneResult]] = []
        for lane in self._lanes:
            if not lane.applies(case, prior):
                continue
            run_id = self._runs.start(job, lane.name)
            open_runs.append(run_id)
            self._active[run_id] = redactor
            ctx = LaneContext(
                case=case,
                redacted=redacted,
                run_id=run_id,
                gateway=self._gateway,
                prior=dict(prior),
                pack=self._pack,
            )
            result = lane.run(ctx)
            prior[lane.name] = result.output
            done.append((run_id, result))

        # Lanes may have outlived the lease: renew it (fence-checked) before writing. If the
        # job was reclaimed meanwhile, Writeback's own fence check refuses every write.
        if not self._queue.renew(job):
            log.warning("job %s lease could not be renewed (reclaimed?)", job.id)

        # Writeback is the only writer, and runs only after every lane succeeded, so a
        # late lane failure cannot cause an earlier lane's note to be written twice on retry.
        for run_id, result in done:
            outcomes = [str(self._submit(p, job).value) for p in result.proposals]
            self._runs.finish(
                run_id,
                RunStatus.DONE,
                {**self._stored_output(result.output, redactor), "outcomes": outcomes},
            )
            open_runs.remove(run_id)

        verdict = next((r.output for _, r in done if isinstance(r.output, TriageVerdict)), None)
        # The ack and the follow-up enqueue commit together (spec answer 1): a crash before
        # this point replays the triage job, and the enqueue happens exactly once.
        with transaction(self._conn):
            if self._queue.ack(job) and self._investigates(job, verdict):
                self._queue.enqueue(job.source, job.key, job.revision, stage=INVESTIGATE)

    def _investigates(self, job: Job, verdict: TriageVerdict | None) -> bool:
        inv = self._investigate
        return (
            inv is not None
            and inv.cfg.enabled
            and verdict is not None
            and verdict.route in inv.cfg.on_routes
            and inv.has_visible_output(job.source)
        )

    def _skip_disabled(self, job: Job) -> None:
        rid = self._runs.start(job, job.stage)
        self._runs.finish(rid, RunStatus.SKIPPED, {"reason": "disabled"})
        self._queue.ack(job)

    def _process_investigate(self, job: Job) -> None:
        inv = self._investigate
        if inv is None or not inv.cfg.enabled:
            self._skip_disabled(job)
            return
        prepared = self._prepare(job)
        if prepared is None:
            return
        case, redactor, _ = prepared
        status = inv.run(job, case, redactor)
        wanted = status is RunStatus.DONE and self._wants_fix_spec(job, case)
        # The ack and the fix_spec enqueue commit together, as triage's handoff does: a crash
        # before this point replays the investigate job, and the enqueue happens exactly once.
        with transaction(self._conn):
            if self._queue.ack(job) and wanted:
                self._queue.enqueue(job.source, job.key, job.revision, stage=FIX_SPEC)

    def _wants_fix_spec(self, job: Job, case: Case) -> bool:
        """Whether the finding the investigation just stored makes the ticket a fix candidate
        (`FixSpecJob.wants`: the lane, `draft_pr`, the candidate rules, no blocking spec, the
        kill switch). A failure here costs the ticket its fix spec, never the investigation."""
        spec = self._fix_spec
        if spec is None or not spec.cfg.enabled:
            return False
        try:
            found = stored_finding(self._runs, job.source, job.key, job.revision)
            return found is not None and spec.wants(job, case, found)
        except Exception as exc:
            log.warning(
                "job %s: fix candidate check failed (%s); no fix spec queued",
                job.id,
                type(exc).__name__,
            )
            try:
                self._audit(
                    "fix.candidate_check_failed",
                    {
                        "source": job.source,
                        "key": job.key,
                        "job_id": job.id,
                        "error": type(exc).__name__,  # never the message: it may carry text
                    },
                )
            except Exception as audit_exc:
                log.warning("job %s: could not audit it (%s)", job.id, type(audit_exc).__name__)
            return False

    def _process_fix(self, job: Job) -> None:
        spec, build = self._fix_spec, self._fix_build
        if job.stage == FIX_SPEC:
            if spec is None or not spec.cfg.enabled:
                self._skip_disabled(job)
                return
            prepared = self._prepare(job)
            if prepared is None:
                return
            case, redactor, _ = prepared
            spec.run(job, case, redactor)
        else:
            if build is None or not build.cfg.enabled:
                # Not claimed while the lane is off; a backstop that keeps the approval.
                raise RetryableError("the fix lane is off", retry_at=self._clock() + LANE_OFF_RETRY)

            # Owner decision 9: a ticket edit after the approval does not cancel the build
            # or its PR; the case is still fetched and redacted as it is now. A case that can
            # no longer be redacted fails an approved spec, with the ack.
            def refused() -> None:
                self._fail_approved_spec(job, "redaction")

            try:
                prepared = self._prepare(
                    job, check_revision=False, refused=refused if job.stage == FIX_BUILD else None
                )
            except RetryableError as exc:
                if exc.retry_at is not None:
                    raise
                # A source outage must not use up an approved build's attempts.
                raise RetryableError(str(exc), retry_at=self._clock() + SOURCE_RETRY) from exc
            if prepared is None:
                return
            case, redactor, _ = prepared
            if job.stage == FIX_BUILD:
                build.run(job, case, redactor)
            else:
                build.run_pr(job, case, redactor)
        self._queue.ack(job)

    def _fail_approved_spec(
        self,
        job: Job,
        reason: str,
        expect: frozenset[FixStatus] = frozenset({FixStatus.APPROVED}),
    ) -> None:
        """Fail the job's spec if it is still in `expect` (approved), and audit it: its build
        can never run, and an approved spec blocks a new one for the ticket. Runs inside the
        caller's transaction on `conn` (the FixStore's connection)."""
        fixes = self._fixes
        row = fixes.for_revision(job.source, job.key, job.revision) if fixes else None
        if fixes is None or row is None:
            return
        if fixes.transition(row.id, FixStatus.FAILED, expect=expect, reasons=[reason]):
            self._audit("fix.failed", {"spec_id": row.id, "reason": reason, "job_id": job.id})

    def _on_dead(self, job: Job) -> None:
        """A dead-lettered `fix_build` or `fix_pr` job: nothing will build its spec any more,
        so an `approved` (or `building`: its builder is gone) spec fails. A `built` spec
        stays built. Runs in the dead-letter's transaction."""
        if job.stage in (FIX_BUILD, FIX_PR):
            self._fail_approved_spec(
                job, JOB_DEAD, frozenset({FixStatus.APPROVED, FixStatus.BUILDING})
            )

    def _prepare(
        self,
        job: Job,
        *,
        check_revision: bool = True,
        refused: Callable[[], None] | None = None,
    ) -> tuple[Case, Redactor, Case] | None:
        """Re-fetch the case, re-check its revision (unless `check_revision` is False) and
        redact it (shared by every stage).

        Returns (case, redactor, redacted), or None when the job was finished here: superseded
        by a newer revision, or refused because the case cannot be redacted safely. On a
        refusal, `refused` runs in the same transaction as the job's ack (only if the ack
        held).
        """
        reader = self._readers.get(job.source)
        if reader is None:
            raise PermanentError(f"no reader for source {job.source}")
        case = reader.get_case(job.key)
        if (
            check_revision
            and case_revision(case, bot_account_ids=self._bots) != job.revision  # raw case
        ):
            rid = self._runs.start(job, "engine")
            self._runs.finish(rid, RunStatus.SUPERSEDED, {})
            self._queue.ack(job)
            return None

        redactor = Redactor(case.key, self._secret)
        try:
            redacted = redactor.redact_case(case)
        except RedactionError as exc:
            rid = self._runs.start(job, "engine")
            self._runs.finish(
                rid,
                RunStatus.REFUSED,
                {"reason": "redaction", "error": self._safe_error(exc, redactor)},
            )
            self._audit(
                "engine.redaction_refused",
                {"source": job.source, "key": job.key, "job_id": job.id, "run_id": rid},
            )
            with transaction(self._conn):
                if self._queue.ack(job) and refused is not None:
                    refused()
            return None
        self._active[case.key] = redactor
        return case, redactor, redacted

    # -- hooks lent to the investigate and fix stages -------------------------------------

    def _hold(self, run_id: str, redactor: Redactor) -> None:
        self._active[run_id] = redactor

    def _revision(self, job: Job) -> str:
        reader = self._readers.get(job.source)
        if reader is None:
            raise PermanentError(f"no reader for source {job.source}")
        return case_revision(reader.get_case(job.key), bot_account_ids=self._bots)

    def _record_snapshot(self, job: Job, redacted: Case, redactor: Redactor) -> None:
        """Keep a redacted title and excerpt for the UI, withheld if either fails the leak scrub.

        mention/link violations do not withhold: the snapshot never leaves the store.
        """
        # Scrub the whole redacted text, then cut: a value the cut would split must not slip by.
        result = scrub(
            redacted.title + "\n" + redacted.body,
            originals=redactor.originals,
            allowed_hosts=self._allowed_hosts,
        )
        withheld = None
        if any(v.startswith(("leak:", "pii:")) for v in result.violations):
            title, excerpt, withheld = "", "", "scrub"
        else:
            title = redacted.title[:SNAPSHOT_TITLE_CHARS]
            excerpt = redacted.body[:SNAPSHOT_EXCERPT_CHARS]
        try:
            self._snapshots.record(
                source=redacted.source,
                key=redacted.key,
                revision=job.revision,
                title=title,
                excerpt=excerpt,
                withheld=withheld,
            )
        except sqlite3.Error:
            log.warning("job %s: case snapshot could not be recorded", job.id)

    def _stored_output(self, output: BaseModel, redactor: Redactor) -> dict[str, Any]:
        """The lane output for runs.output_json, unless it fails the same scrub Writeback runs.

        Model output is persisted whatever Writeback decided, so it gets its own scrub. Every
        leaf (strings, and numbers as text) is scrubbed as-is, never the JSON encoding, whose
        escaping can hide a value; so are all leaves joined by newlines, which catches a value
        split across fields. Any violation withholds the whole output; the record keeps only
        violation categories, never text from the output (a link is stored without its host).
        """
        return self._stored_json(output.model_dump(mode="json"), redactor)

    def _stored_json(self, dumped: Any, redactor: Redactor) -> dict[str, Any]:
        """`_stored_output` for an already JSON-like value: {"output": value} or withheld."""
        leaves = _string_leaves(dumped)
        categories: list[str] = []
        for text in [*leaves, "\n".join(leaves)]:
            result = scrub(text, originals=redactor.originals, allowed_hosts=self._allowed_hosts)
            for v in result.violations:
                category = "link" if v.startswith("link:") else v
                if category not in categories:
                    categories.append(category)
        if categories:
            return {"withheld": "scrub", "violations": categories}
        return {"output": dumped}

    def _submit(self, proposal: ActionProposal, job: Job) -> WriteOutcome:
        assert self.writeback is not None
        # Lanes cannot know the job's revision or stage; the job is the authority.
        bound = proposal.model_copy(
            update={
                "source": job.source,
                "key": job.key,
                "revision": job.revision,
                "stage": job.stage,
            }
        )
        return self.writeback.submit(bound, job=job)
