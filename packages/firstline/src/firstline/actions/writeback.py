"""Writeback: the only code allowed to call write methods on connectors.

Every submit re-checks, in order: scrub, autonomy mode (kill switch read now; `draft_pr` acts
at `auto` only while its agreement bar clears, else as `suggest`), the job's fencing token, and
the ticket revision. A draft PR has no revision re-hash (a ticket edit after
approval does not cancel it); it checks instead that its spec is built, that its targets match
the configured repo, and the repo's daily cap. An earlier attempt at the same draft PR that may
have reached the host (`uncertain`, or a stale `posting` row) never blocks it for good: the
host is asked (`find_pr`); found, the PR is already written; not found, a resubmission waits
until UNSETTLED_GRACE after that attempt, then resolves it as `error` and tries once afresh.
A note (internal or investigation) for a source with no internal-note path (public comments
only, such as GitHub) is refused right after the intent row. Every outcome lands in the outbox
and the audit log. Anything unexpected fails closed.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from enum import StrEnum

from firstline.actions.models import ActionProposal
from firstline.autonomy import ActionKind, Mode, effective_mode
from firstline.case import case_revision
from firstline.clock import utcnow
from firstline.config import DEFAULT_BARS, ConfigError
from firstline.connectors.base import (
    SOURCES_WITHOUT_INTERNAL_NOTES,
    NoteCapability,
    NoteWriter,
    Notifier,
    PermanentError,
    RetryableError,
    TicketReader,
    VisibilityNotConfirmedError,
)
from firstline.connectors.code.catalog import FixRepoSpec
from firstline.eval.agreement import bar_mode, gather_evidence
from firstline.ports.codehost import (
    CodeHostWriter,
    NotSentError,
    OpenedPr,
    PullRequestDraft,
    PullRequestExistsError,
)
from firstline.safety.scrub import scrub
from firstline.store import Job, JobQueue, SettingsStore, audit
from firstline.store.db import iso, transaction
from firstline.store.fixes import FixStatus, FixStore

log = logging.getLogger(__name__)

ACTOR = "writeback"


class WriteOutcome(StrEnum):
    OFF = "off"
    SHADOWED = "shadowed"
    SUGGESTED = "suggested"
    WRITTEN = "written"
    ALREADY_WRITTEN = "already_written"
    SUPERSEDED = "superseded"
    REFUSED_UNSUPPORTED = "refused_unsupported"
    REFUSED_STALE_FENCE = "refused_stale_fence"
    REFUSED_SCRUB = "refused_scrub"
    REFUSED_CAP = "refused_cap"
    REFUSED_NOT_APPROVED = "refused_not_approved"
    UNCERTAIN = "uncertain"


_NOTE_KINDS = frozenset({ActionKind.INTERNAL_NOTE, ActionKind.INVESTIGATION_NOTE})

_MODE_OUTCOME = {
    Mode.OFF: WriteOutcome.OFF,
    Mode.SHADOW: WriteOutcome.SHADOWED,
    Mode.SUGGEST: WriteOutcome.SUGGESTED,
}


def _render(proposal: ActionProposal) -> str:
    """The exact text that would leave the system, for scrubbing."""
    if proposal.kind in _NOTE_KINDS:
        if proposal.note is None:
            raise ValueError(f"{proposal.kind.name} proposal requires a note")
        if proposal.note.run_id != proposal.run_id:
            raise ValueError("note.run_id must equal proposal.run_id")
        return proposal.note.to_plain()
    if proposal.kind == ActionKind.SLACK_MESSAGE:
        if proposal.slack is None:
            raise ValueError("SLACK_MESSAGE proposal requires a slack message")
        return "\n".join(
            [proposal.slack.text, *([proposal.slack.link] if proposal.slack.link else [])]
        )
    if proposal.kind == ActionKind.DRAFT_PR:
        if proposal.pr is None:
            raise ValueError("DRAFT_PR proposal requires a pull request")
        # The code diff is checked by the fix rules, not here; this is the text a human reads.
        return "\n".join([proposal.pr.title, proposal.pr.body, proposal.pr.branch])
    return "\n".join(proposal.payload.values())


def _short(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {str(exc)[:200]}"


# How long a draft PR waits when its code host cannot be built (a token that does not
# resolve): setting the token needs a restart, so there is no point trying sooner.
CODE_HOST_RETRY = timedelta(minutes=30)
# An earlier attempt at the same draft PR that may have reached the host (`uncertain`, or a
# `posting` row left by a crash) and that the host does not show: younger than this it may
# still land, so a resubmission waits; older, it is resolved as `error` and one fresh attempt
# goes out.
UNSETTLED_GRACE = timedelta(minutes=10)
_ISO = "%Y-%m-%dT%H:%M:%S.%fZ"


def _parse_iso(text: object) -> datetime | None:
    try:
        return datetime.strptime(str(text), _ISO).replace(tzinfo=UTC)
    except ValueError:
        return None


class LazyCodeHost:
    """A `CodeHostWriter` that builds the real host on its first call.

    The host resolves its tokens when it is built, so a deployment whose `draft_pr` never
    leaves `shadow` never needs them. A host that cannot be built (a token that does not
    resolve) sent nothing and may be fixed by the operator: `find_pr` raises `RetryableError`
    with `retry_at` CODE_HOST_RETRY from now and `open_draft_pr` a retryable `NotSentError`,
    so an approved, built change waits for the token instead of failing. A failed build is
    tried again on the next call; a built host is kept.
    """

    def __init__(
        self, build: Callable[[], CodeHostWriter], *, clock: Callable[[], datetime] = utcnow
    ) -> None:
        self._build = build
        self._clock = clock
        self._host: CodeHostWriter | None = None

    def _get(self) -> CodeHostWriter:
        if self._host is None:
            self._host = self._build()
        return self._host

    def find_pr(self, draft: PullRequestDraft) -> OpenedPr | None:
        try:
            host = self._get()
        except ConfigError as exc:
            raise RetryableError(
                f"code host not configured: {exc}", retry_at=self._clock() + CODE_HOST_RETRY
            ) from None
        return host.find_pr(draft)

    def open_draft_pr(self, draft: PullRequestDraft) -> OpenedPr:
        try:
            host = self._get()
        except ConfigError as exc:
            raise NotSentError(f"code host not configured: {exc}", retryable=True) from None
        return host.open_draft_pr(draft)


class Writeback:
    def __init__(
        self,
        conn: sqlite3.Connection,
        *,
        settings: SettingsStore,
        queue: JobQueue,
        autonomy: dict[ActionKind, Mode],
        readers: dict[str, TicketReader],
        note_writers: dict[str, NoteWriter],
        notifier: Notifier | None,
        slack_channel: str | None,
        bot_account_ids: frozenset[str],
        originals: Callable[[str], frozenset[str]],
        allowed_hosts: frozenset[str],
        clock: Callable[[], datetime] = utcnow,
        config_kill_switch: bool = False,
        code_host: CodeHostWriter | None = None,
        fix_repos: Mapping[str, FixRepoSpec] | None = None,
        fixes: FixStore | None = None,
        approvers: frozenset[str] = frozenset(),
        bars: Mapping[ActionKind, float] = DEFAULT_BARS,
    ) -> None:
        """`bars` are `promotion.bars`: `draft_pr` acts at `auto` only while its bar clears."""
        # A source whose comments are public must never be given an internal-note writer.
        for name in note_writers:
            if name in SOURCES_WITHOUT_INTERNAL_NOTES:
                raise ValueError(f"source {name!r} cannot have an internal-note writer")
        self._conn = conn
        self._settings = settings
        self._queue = queue
        self._autonomy = autonomy
        self._readers = readers
        self._note_writers = note_writers
        self._notifier = notifier
        self._slack_channel = slack_channel
        self._bot_account_ids = bot_account_ids
        self._originals = originals
        self._allowed_hosts = allowed_hosts
        self._clock = clock
        self._config_kill_switch = config_kill_switch
        self._code_host = code_host
        self._fix_repos: Mapping[str, FixRepoSpec] = fix_repos or {}
        self._fixes = fixes
        self._approvers = approvers
        self._bars = bars

    # -- bookkeeping -------------------------------------------------------------------

    def _insert(
        self, proposal: ActionProposal, mode: Mode | None, outcome: str, payload: dict[str, object]
    ) -> int:
        now = iso(self._clock())
        cur = self._conn.execute(
            "INSERT INTO outbox (run_id, kind, source, key, stage, mode, outcome, payload_json,"
            " created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                proposal.run_id,
                proposal.kind.value,
                proposal.source,
                proposal.key,
                proposal.stage,
                mode.value if mode is not None else None,
                outcome,
                json.dumps(payload, sort_keys=True),
                now,
                now,
            ),
        )
        assert cur.lastrowid is not None
        return cur.lastrowid

    def _finish(
        self,
        row_id: int,
        proposal: ActionProposal,
        outcome: str,
        *,
        external_id: str | None = None,
        error: str | None = None,
    ) -> None:
        detail: dict[str, object] = {
            "outbox_id": row_id,
            "outcome": outcome,
            "kind": proposal.kind.value,
            "run_id": proposal.run_id,
            "source": proposal.source,
            "key": proposal.key,
        }
        if external_id is not None:
            detail["external_id"] = external_id
        if error is not None:
            detail["error"] = error
        try:
            with transaction(self._conn):
                self._update_outbox(row_id, outcome, external_id)
                audit(
                    self._conn,
                    actor=ACTOR,
                    event="writeback.outcome",
                    detail=detail,
                    clock=self._clock,
                )
        except Exception:
            # The outbox is the source of truth: never lose the outcome (especially a
            # successful post) because the audit trail failed.
            log.exception("writeback audit failed for outbox row %s", row_id)
            self._update_outbox(row_id, outcome, external_id)

    def _row_outcome(self, row_id: int) -> str | None:
        row = self._conn.execute("SELECT outcome FROM outbox WHERE id=?", (row_id,)).fetchone()
        return None if row is None else str(row["outcome"])

    def _update_outbox(self, row_id: int, outcome: str, external_id: str | None) -> None:
        self._conn.execute(
            "UPDATE outbox SET outcome=?, external_id=COALESCE(?, external_id), updated_at=?"
            " WHERE id=?",
            (outcome, external_id, iso(self._clock()), row_id),
        )

    def _done(
        self,
        row_id: int,
        proposal: ActionProposal,
        outcome: WriteOutcome,
        external_id: str | None = None,
    ) -> WriteOutcome:
        self._finish(row_id, proposal, outcome.value, external_id=external_id)
        return outcome

    # -- the single guarded write path -------------------------------------------------

    def _kill_switch(self) -> bool:
        """Read the switch now; any failure reads as on (fail closed)."""
        try:
            return self._settings.kill_switch()
        except Exception as exc:
            log.exception("kill switch unreadable; treating as on")
            try:
                audit(
                    self._conn,
                    actor=ACTOR,
                    event="writeback.kill_switch_unreadable",
                    detail={"error": _short(exc)},
                    clock=self._clock,
                )
            except Exception:
                log.exception("could not audit kill switch failure")
            return True

    def submit(self, proposal: ActionProposal, *, job: Job) -> WriteOutcome:
        if self._conn.in_transaction:
            # The write-ahead row must be committed before anything is posted.
            raise RuntimeError("Writeback.submit requires a connection with no open transaction")
        text = _render(proposal)  # ValueError for a malformed proposal (programming error)

        # (1) scrub. Violations are recorded; the offending text itself is not persisted.
        result = scrub(
            text, originals=self._originals(proposal.run_id), allowed_hosts=self._allowed_hosts
        )
        if not result.ok:
            row_id = self._insert(proposal, None, "intent", {"violations": list(result.violations)})
            return self._done(row_id, proposal, WriteOutcome.REFUSED_SCRUB)

        # (2) mode, read right now: a settings override beats the config default (unreadable
        # reads as shadow), then caps and both kill switches apply. Unconfigured kinds are OFF.
        mode = effective_mode(
            proposal.kind,
            self._settings.autonomy_mode(
                proposal.kind, self._autonomy.get(proposal.kind, Mode.OFF)
            ),
            kill_switch=self._config_kill_switch or self._kill_switch(),
        )
        if proposal.kind == ActionKind.DRAFT_PR and mode == Mode.AUTO:
            mode = self._draft_pr_bar(mode)

        # (3) intent
        row_id = self._insert(proposal, mode, "intent", proposal.model_dump(mode="json"))

        # An approved suggestion's resubmission leaves the spec pointing at the approved row.
        if (
            proposal.kind == ActionKind.DRAFT_PR
            and "suggested_outbox_id" not in proposal.payload
            and not self._link_spec(row_id, proposal)
        ):
            return self._done(row_id, proposal, WriteOutcome.REFUSED_NOT_APPROVED)

        # (3b) a public-only source (GitHub) never receives a note of any kind (internal or
        # investigation): every mode but off
        if (
            mode != Mode.OFF
            and proposal.kind in _NOTE_KINDS
            and proposal.source in SOURCES_WITHOUT_INTERNAL_NOTES
        ):
            return self._done(row_id, proposal, WriteOutcome.REFUSED_UNSUPPORTED)

        # (4) nothing leaves the system below AUTO; a draft PR also goes out in SUGGEST mode
        # once a current approver has approved the suggested row
        if mode != Mode.AUTO:
            approval = self._approved_suggestion(mode, proposal)
            if approval == "refused":
                return self._done(row_id, proposal, WriteOutcome.REFUSED_NOT_APPROVED)
            if approval != "approved":
                outcome = _MODE_OUTCOME[mode]
                if (
                    proposal.kind == ActionKind.DRAFT_PR
                    and "suggested_outbox_id" in proposal.payload
                    and outcome == WriteOutcome.SUGGESTED
                ):
                    self._relink_fresh_suggestion(row_id, proposal)
                return self._done(row_id, proposal, outcome)

        try:
            return self._write(proposal, job, row_id)
        except BaseException as exc:
            try:
                # A post-claim failure was already recorded as 'uncertain'; keep it.
                if self._row_outcome(row_id) not in (WriteOutcome.UNCERTAIN.value, "error"):
                    self._finish(row_id, proposal, "error", error=_short(exc))
            except Exception:
                log.exception("could not record writeback error for outbox row %s", row_id)
            raise

    def _write(self, proposal: ActionProposal, job: Job, row_id: int) -> WriteOutcome:
        # (5) bind the proposal to the job, then fence
        if (proposal.source, proposal.key, proposal.revision, proposal.stage) != (
            job.source,
            job.key,
            job.revision,
            job.stage,
        ):
            return self._done(row_id, proposal, WriteOutcome.REFUSED_STALE_FENCE)
        if not self._queue.is_current(job):
            return self._done(row_id, proposal, WriteOutcome.REFUSED_STALE_FENCE)

        if proposal.kind == ActionKind.DRAFT_PR:
            # No ticket-revision re-hash: an edit after approval does not cancel the PR.
            return self._write_pr(proposal, job, row_id)

        reader = self._readers.get(proposal.source)
        if reader is None:
            return self._done(row_id, proposal, WriteOutcome.REFUSED_UNSUPPORTED)

        # (6) revision
        case = reader.get_case(proposal.key)
        if case_revision(case, bot_account_ids=self._bot_account_ids) != proposal.revision:
            return self._done(row_id, proposal, WriteOutcome.SUPERSEDED)

        # (7) capability, idempotency, post
        writer: NoteWriter | None = None
        if proposal.kind in _NOTE_KINDS:
            writer = self._note_writers.get(proposal.source)
            if writer is None or writer.capability(proposal.key) == NoteCapability.UNSUPPORTED:
                return self._done(row_id, proposal, WriteOutcome.REFUSED_UNSUPPORTED)
        elif proposal.kind == ActionKind.SLACK_MESSAGE:
            if self._notifier is None or not self._slack_channel:
                return self._done(row_id, proposal, WriteOutcome.REFUSED_UNSUPPORTED)
        else:
            return self._done(row_id, proposal, WriteOutcome.REFUSED_UNSUPPORTED)

        prior = self._claim_posting(row_id, proposal)
        if prior is not None:
            return self._done(row_id, proposal, prior[0], prior[1])

        if writer is not None:
            assert proposal.note is not None
            existing = writer.find_note_by_marker(proposal.key, proposal.note.marker)
            if existing is not None:
                return self._done(row_id, proposal, WriteOutcome.ALREADY_WRITTEN, existing)

        # The lease may have lapsed during the calls above: re-check right before posting.
        if not self._queue.is_current(job):
            return self._done(row_id, proposal, WriteOutcome.REFUSED_STALE_FENCE)

        try:
            if writer is not None:
                assert proposal.note is not None
                external_id = writer.post_internal_note(proposal.key, proposal.note)
            else:
                assert self._notifier is not None and self._slack_channel
                assert proposal.slack is not None
                external_id = self._notifier.post_message(self._slack_channel, proposal.slack)
        except BaseException as exc:
            # The server may have accepted the write: never retry it blindly.
            self._finish(row_id, proposal, WriteOutcome.UNCERTAIN.value, error=_short(exc))
            if isinstance(exc, VisibilityNotConfirmedError):
                self._trip_kill_switch(row_id, proposal, exc)
            raise
        return self._done(row_id, proposal, WriteOutcome.WRITTEN, external_id)

    # -- draft_pr ----------------------------------------------------------------------

    def _link_spec(self, row_id: int, proposal: ActionProposal) -> bool:
        """Point the built spec at this intent row. False only when the spec exists but the
        pointer could not be set (a bug: the row vanished); the write is then refused."""
        if self._fixes is None:
            return True
        spec = self._fixes.for_revision(proposal.source, proposal.key, proposal.revision)
        if spec is None or spec.status is not FixStatus.BUILT:
            return True
        if self._fixes.set_outbox(spec.id, row_id):
            return True
        log.error("could not link fix spec %s to outbox row %s", spec.id, row_id)
        return False

    def _relink_fresh_suggestion(self, row_id: int, proposal: ActionProposal) -> None:
        """A resubmission left a fresh `suggested` row: point the built spec at it (the row an
        approver clicks now, and the only one the inbox shows) unless its current row holds an
        approval (a new click there re-arms it). A current row that may have reached the host
        (`uncertain`, `posting`) is no reason to keep it: a click on the fresh row reaches the
        host only through `_claim_posting`'s dedupe, then `find_pr` and `_resolve_unsettled`,
        and `expire_built` leaves such a revision alone."""
        if self._fixes is None:
            return
        spec = self._fixes.for_revision(proposal.source, proposal.key, proposal.revision)
        if spec is None or spec.status is not FixStatus.BUILT:
            return
        if spec.outbox_id is not None and self._fixes.pr_approver(spec.outbox_id) is not None:
            return
        if not self._fixes.set_outbox(spec.id, row_id):
            log.error("could not link fix spec %s to outbox row %s", spec.id, row_id)

    def _draft_pr_bar(self, mode: Mode) -> Mode:
        """`auto` for `draft_pr` only while its agreement bar clears now (the Wilson check the
        Autonomy screen uses); below it, or when the evidence cannot be read, `suggest`."""
        try:
            evidence = gather_evidence(self._conn, self._bars)[ActionKind.DRAFT_PR]
        except Exception as exc:
            log.warning("draft_pr evidence unreadable (%s); acting as suggest", _short(exc))
            return Mode.SUGGEST
        return bar_mode(ActionKind.DRAFT_PR, mode, evidence)

    def _approved_suggestion(self, mode: Mode, proposal: ActionProposal) -> str:
        """A suggest-mode resubmission of an approved suggestion. "approved": the approver on
        the suggested row is still configured and the draft is exactly the suggested one.
        "refused": the row is this ticket's but its state or the draft differs. "none":
        anything else (no approval to act on)."""
        if (
            mode != Mode.SUGGEST
            or proposal.kind != ActionKind.DRAFT_PR
            or proposal.pr is None
            or self._fixes is None
        ):
            return "none"
        raw = proposal.payload.get("suggested_outbox_id", "")
        if not raw.isascii() or not raw.isdecimal():
            return "none"
        suggested = self._conn.execute(
            "SELECT outcome, payload_json FROM outbox WHERE id=? AND kind=? AND source=?"
            " AND key=? AND json_extract(payload_json, '$.revision')=?",
            (
                int(raw),
                ActionKind.DRAFT_PR.value,
                proposal.source,
                proposal.key,
                proposal.revision,
            ),
        ).fetchone()
        if suggested is None:
            return "none"
        approver = self._fixes.pr_approver(int(raw))
        if approver is None or approver not in self._approvers:
            return "none"
        stored = json.loads(suggested["payload_json"]).get("pr")
        if suggested["outcome"] != WriteOutcome.SUGGESTED.value:
            return "refused"
        if stored != proposal.pr.model_dump(mode="json"):
            return "refused"
        return "approved"

    def _sent_today(self, row_id: int, repo: str) -> int:
        """Draft PRs that were, or may have been, sent today for the repo (other rows)."""
        start = self._clock().astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
        row = self._conn.execute(
            "SELECT COUNT(*) AS n FROM outbox WHERE id != ? AND kind=?"
            " AND outcome IN ('written', 'posting', 'uncertain')"
            " AND json_extract(payload_json, '$.pr.repo')=? AND updated_at >= ?",
            (row_id, ActionKind.DRAFT_PR.value, repo, iso(start)),
        ).fetchone()
        return int(row["n"])

    def _write_pr(self, proposal: ActionProposal, job: Job, row_id: int) -> WriteOutcome:
        assert proposal.pr is not None
        draft = proposal.pr
        fixes = self._fixes
        if fixes is None or self._code_host is None:
            return self._done(row_id, proposal, WriteOutcome.REFUSED_UNSUPPORTED)
        spec = fixes.for_revision(proposal.source, proposal.key, proposal.revision)
        if spec is None or spec.status is not FixStatus.BUILT:
            return self._done(row_id, proposal, WriteOutcome.REFUSED_NOT_APPROVED)
        repo = self._fix_repos.get(draft.repo)
        if repo is None:
            return self._done(row_id, proposal, WriteOutcome.REFUSED_UNSUPPORTED)
        # The draft must target what the spec and the config say, whatever the proposal claims.
        if (
            draft.repo != spec.repo
            or draft.upstream.casefold() != repo.github.casefold()
            or draft.fork.casefold() != repo.fork.casefold()
        ):
            return self._done(row_id, proposal, WriteOutcome.REFUSED_NOT_APPROVED)

        cap = (draft.repo, repo.daily_pr_cap)
        prior = self._claim_posting(row_id, proposal, cap=cap)
        looked = False
        if prior is not None and prior[0] == WriteOutcome.UNCERTAIN:
            # An earlier attempt may have opened it: ask the host before anything else.
            existing = self._code_host.find_pr(draft)
            if existing is not None:
                return self._opened(
                    row_id, proposal, spec.id, WriteOutcome.ALREADY_WRITTEN, existing.url
                )
            self._resolve_unsettled(row_id, proposal)  # raises while one may still land
            looked = True
            prior = self._claim_posting(row_id, proposal, cap=cap)
            if prior is not None and prior[0] == WriteOutcome.UNCERTAIN:
                raise RetryableError(
                    "draft PR uncertain: another attempt is in flight",
                    retry_at=self._clock() + UNSETTLED_GRACE,
                )
        if prior is not None:
            if prior[0] == WriteOutcome.ALREADY_WRITTEN:
                return self._opened(row_id, proposal, spec.id, prior[0], prior[1] or "")
            return self._done(row_id, proposal, prior[0], prior[1])

        existing = None if looked else self._code_host.find_pr(draft)
        if existing is not None:
            return self._opened(
                row_id, proposal, spec.id, WriteOutcome.ALREADY_WRITTEN, existing.url
            )

        if not self._queue.is_current(job):
            return self._done(row_id, proposal, WriteOutcome.REFUSED_STALE_FENCE)

        try:
            opened = self._code_host.open_draft_pr(draft)
        except PullRequestExistsError as exc:
            # The host refused a second one: an earlier attempt opened it.
            return self._opened(row_id, proposal, spec.id, WriteOutcome.ALREADY_WRITTEN, exc.pr.url)
        except NotSentError as exc:
            # Nothing was created (never sent, or definitely refused): an error, not an
            # uncertain write, and it never counts toward the daily cap.
            self._finish(row_id, proposal, "error", error=_short(exc))
            if exc.retryable:
                raise RetryableError(str(exc), retry_at=exc.retry_at) from exc
            raise PermanentError(str(exc)) from exc
        except BaseException as exc:
            # The host may have created the PR: never retry it blindly.
            self._finish(row_id, proposal, WriteOutcome.UNCERTAIN.value, error=_short(exc))
            raise
        return self._opened(row_id, proposal, spec.id, WriteOutcome.WRITTEN, opened.url)

    def _resolve_unsettled(self, row_id: int, proposal: ActionProposal) -> None:
        """The earlier attempts at this draft PR that may have reached the host, which the
        host does not show. While the newest is younger than UNSETTLED_GRACE it may still
        land: RetryableError with `retry_at` then. Older ones are resolved as `error` ("not
        found on GitHub", audited) so one fresh attempt can go out."""
        rows = self._conn.execute(
            "SELECT id, run_id, updated_at FROM outbox WHERE id != ? AND kind=? AND source=?"
            " AND key=? AND outcome IN ('posting', 'uncertain')"
            " AND json_extract(payload_json, '$.revision')=? ORDER BY id",
            (row_id, proposal.kind.value, proposal.source, proposal.key, proposal.revision),
        ).fetchall()
        now = self._clock()
        times = [_parse_iso(r["updated_at"]) or now for r in rows]
        if times and now < max(times) + UNSETTLED_GRACE:
            wait = max(times) + UNSETTLED_GRACE
            raise RetryableError(
                "draft PR uncertain: an earlier attempt may still land;"
                f" not found on the host, retry after {wait.strftime('%H:%M:%SZ')}",
                retry_at=wait,
            )
        for r in rows:
            with transaction(self._conn):
                cur = self._conn.execute(
                    "UPDATE outbox SET outcome='error', updated_at=? WHERE id=?"
                    " AND outcome IN ('posting', 'uncertain')",
                    (iso(now), r["id"]),
                )
                if cur.rowcount == 1:
                    audit(
                        self._conn,
                        actor=ACTOR,
                        event="writeback.outcome",
                        detail={
                            "outbox_id": r["id"],
                            "outcome": "error",
                            "error": "not found on GitHub",
                            "kind": proposal.kind.value,
                            "run_id": r["run_id"],
                            "source": proposal.source,
                            "key": proposal.key,
                        },
                        clock=self._clock,
                    )

    def _opened(
        self,
        row_id: int,
        proposal: ActionProposal,
        spec_id: int,
        outcome: WriteOutcome,
        url: str,
    ) -> WriteOutcome:
        self._done(row_id, proposal, outcome, url)
        assert self._fixes is not None
        if not self._fixes.transition(
            spec_id, FixStatus.OPENED, expect={FixStatus.BUILT}, outbox_id=row_id
        ):
            log.error("fix spec %s was not built when its pull request opened", spec_id)
        return outcome

    def _trip_kill_switch(self, row_id: int, proposal: ActionProposal, exc: BaseException) -> None:
        """A note may have gone out public: stop every further write until an operator looks."""
        log.error("kill switch tripped: %s", _short(exc))
        try:
            self._settings.set_kill_switch(True, actor=ACTOR)  # audited as settings.set
            audit(
                self._conn,
                actor=ACTOR,
                event="writeback.kill_switch_tripped",
                detail={
                    "outbox_id": row_id,
                    "kind": proposal.kind.value,
                    "source": proposal.source,
                    "key": proposal.key,
                    "error": _short(exc),
                },
                clock=self._clock,
            )
        except Exception:
            log.exception("could not trip the kill switch after outbox row %s", row_id)

    def _claim_posting(
        self, row_id: int, proposal: ActionProposal, *, cap: tuple[str, int] | None = None
    ) -> tuple[WriteOutcome, str | None] | None:
        """Write-ahead: mark this row 'posting' (committed) and look for an earlier attempt
        at the same (kind, source, key, revision, stage). With `cap` (repo, limit), a draft PR
        is also refused when the repo already has that many sent-or-maybe-sent today; the count
        shares this transaction so concurrent submitters cannot both pass. Returns the outcome
        to report instead of posting, or None when this row may post."""
        with transaction(self._conn):
            self._update_outbox(row_id, "posting", None)
            # A draft PR is deduped across stages: one PR per (source, key, revision).
            any_stage = proposal.kind == ActionKind.DRAFT_PR
            rows = self._conn.execute(
                "SELECT outcome, external_id FROM outbox WHERE id != ? AND kind=? AND source=?"
                f" AND key=? AND {'1=1' if any_stage else 'stage=?'}"
                " AND outcome IN ('written', 'posting', 'uncertain')"
                " AND json_extract(payload_json, '$.revision')=? ORDER BY id",
                (
                    row_id,
                    proposal.kind.value,
                    proposal.source,
                    proposal.key,
                    *(() if any_stage else (proposal.stage,)),
                    proposal.revision,
                ),
            ).fetchall()
            for r in rows:
                if r["outcome"] == "written":
                    return WriteOutcome.ALREADY_WRITTEN, r["external_id"]
            if rows:
                return WriteOutcome.UNCERTAIN, None
            if cap is not None and self._sent_today(row_id, cap[0]) >= cap[1]:
                return WriteOutcome.REFUSED_CAP, None
        return None
