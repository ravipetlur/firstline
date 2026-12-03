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

Stages: a job is either `triage` (the lanes above) or `investigate`. When a triage job has
submitted every proposal, its ack and the enqueue of the investigate job for the same
(source, key, revision) commit in one transaction on `conn` (which must be the queue's
connection, as `app.build_app` wires it), and only when the investigate lane is enabled, the
verdict's route is in `on_routes` and the finding could reach someone (for a source without
internal notes, only through Slack: `InvestigateJob.has_visible_output`). A crash before that
commit replays the triage job: its writes dedupe in the outbox and the enqueue happens exactly
once. An investigate job runs `InvestigateJob.run` (see `engine/investigate_job.py`) and never
touches triage's results. Every claim passes the investigate stage's concurrency cap.
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import timedelta
from typing import Any

from pydantic import BaseModel, ValidationError

from firstline.actions.models import ActionProposal
from firstline.actions.writeback import Writeback, WriteOutcome
from firstline.case import Case, case_revision
from firstline.config import InvestigateConfig
from firstline.connectors.base import PermanentError, RetryableError, TicketReader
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

log = logging.getLogger(__name__)

ACTOR = "engine"
STALE_RESERVATION_AGE = timedelta(hours=1)
TRIAGE = "triage"
SNAPSHOT_TITLE_CHARS = 200
SNAPSHOT_EXCERPT_CHARS = 600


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


def retry_later(queue: JobQueue, job: Job, exc: BaseException, error: str) -> None:
    """Hand a retryable failure back to the queue: deferred until the error's `retry_at`
    without using an attempt when it names one, else queued again (an attempt used)."""
    retry_at = exc.retry_at if isinstance(exc, RetryableError) else None
    if retry_at is not None:
        queue.defer(job, retry_at, error)
    else:
        queue.fail(job, error, retryable=True)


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
    ) -> None:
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
        # Passed on every claim, lane on or off: queued investigate jobs stay capped either way.
        inv_cfg = investigate.cfg if investigate is not None else InvestigateConfig()
        self._stage_limits = {INVESTIGATE: inv_cfg.max_concurrent}
        if investigate is not None:
            investigate.attach(
                StageHooks(
                    hold=self._hold,
                    submit=self._submit,
                    revision=self._revision,
                    stored=self._stored_json,
                    safe_error=self._safe_error,
                )
            )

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
        job = self._queue.claim(self._worker_id, stage_limits=self._stage_limits)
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
            retry_later(self._queue, job, exc, error)
        except (PermanentError, ValidationError) as exc:
            error = self._safe_error(exc)
            self._finish_open(open_runs, RunStatus.FAILED, {"error": error})
            self._queue.fail(job, error, retryable=False)
        except Exception as exc:
            # Unknown failure (possibly mid-write): never retry blindly. No traceback in the
            # log: frames and messages can carry ticket or model text.
            error = self._safe_error(exc)
            log.error("job %s failed unexpectedly: %s", job.id, error)
            self._finish_open(open_runs, RunStatus.FAILED, {"error": error})
            self._queue.fail(job, error, retryable=False)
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

    def _process_investigate(self, job: Job) -> None:
        inv = self._investigate
        if inv is None or not inv.cfg.enabled:
            rid = self._runs.start(job, INVESTIGATE)
            self._runs.finish(rid, RunStatus.SKIPPED, {"reason": "disabled"})
            self._queue.ack(job)
            return
        prepared = self._prepare(job)
        if prepared is None:
            return
        case, redactor, _ = prepared
        inv.run(job, case, redactor)
        self._queue.ack(job)

    def _prepare(self, job: Job) -> tuple[Case, Redactor, Case] | None:
        """Re-fetch the case, re-check its revision and redact it (shared by every stage).

        Returns (case, redactor, redacted), or None when the job was finished here: superseded
        by a newer revision, or refused because the case cannot be redacted safely.
        """
        reader = self._readers.get(job.source)
        if reader is None:
            raise PermanentError(f"no reader for source {job.source}")
        case = reader.get_case(job.key)
        if case_revision(case, bot_account_ids=self._bots) != job.revision:  # raw case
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
            self._queue.ack(job)
            return None
        self._active[case.key] = redactor
        return case, redactor, redacted

    # -- hooks lent to the investigate stage -----------------------------------------------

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
