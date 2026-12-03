"""The tickets list and one ticket's timeline: every revision, run, proposal, review and cost.

A revision can carry several jobs, one per stage (`jobs` is unique on source, key, revision and
stage): the investigate job shares its triage job's revision. The timeline therefore groups jobs
by revision and labels each run with its job's stage; the list counts revisions, not jobs.

Spend follows the rule the status strip uses: settled ledger rows count `actual_usd`, open
reservations `est_usd`, released reservations nothing.

The fix lane's jobs share the revision too: a `fix_spec` run carries the spec it drafted, a
`fix_build` run what it built (tests, diff size, report), and decisions on the spec (approved
or rejected by whom, expired, withdrawn, "Open draft PR" clicks) are steps of their own,
placed in time between the runs. The pull request's outcome is its `draft_pr` row.

`Timeline.fix` is the ticket's spec an approver can still act on (any blocking status but
opened): Withdraw, and "Open draft PR" while it is built, its row waits in `suggest` and no
`fix_pr` job is queued or running.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, ClassVar

from firstline.autonomy import ActionKind
from firstline.store.fixes import WITHDRAWABLE
from firstline.store.reviews import REVIEWABLE_OUTCOMES
from firstline.ui.queries._util import (
    as_dict,
    as_lines,
    as_text,
    load_json,
    row_spend,
    spend_by_run,
    to_decimal,
)
from firstline.ui.queries.fixes import (
    BuildSummary,
    SpecView,
    build_summary,
    json_lines,
    spec_view,
)
from firstline.ui.queries.inbox import ProposalView, proposal_view

TICKET_LIMIT = 200

_LANE_ORDER = {"triage": 0, "assist": 1}
_STAGE_ORDER = {"triage": 0, "investigate": 1, "fix_spec": 2, "fix_build": 3, "fix_pr": 4}
# Statuses that carried an approval when `decided_by` is set (a pending spec that expired
# has none; a withdrawn one reads as the status it left, from `fix_withdrawals`).
_DECIDED = frozenset({"approved", "building", "built", "failed", "opened", "expired"})
_WITHDRAWABLE = tuple(sorted(status.value for status in WITHDRAWABLE))
_PR_SCHEMES = ("https://",)


@dataclass(frozen=True)
class TicketRow:
    source: str
    key: str
    title: str | None
    last_at: str
    revisions: int
    runs: int
    pending: int
    reviewed: int
    cost_usd: Decimal


@dataclass(frozen=True)
class LedgerRow:
    id: int
    model: str
    prompt_tag: str
    status: str
    est_usd: Decimal
    actual_usd: Decimal | None
    input_tokens: int
    output_tokens: int
    fallback: str | None
    created_at: str

    @property
    def spend_usd(self) -> Decimal:
        """What this row counts toward spend (settled: actual, reserved: estimate, else 0)."""
        return row_spend(self.status, self.est_usd, self.actual_usd)


@dataclass(frozen=True)
class ReviewRow:
    label: str
    reason: str | None
    reviewer: str
    created_at: str


@dataclass(frozen=True)
class ActionBlock:
    outbox_id: int
    kind: str
    mode: str | None
    outcome: str
    external_id: str | None
    created_at: str
    updated_at: str
    proposal: ProposalView
    reviews: list[ReviewRow]

    @property
    def pr_url(self) -> str | None:
        """An opened draft PR's address, when it is an https link (anything else is shown as
        text, never linked)."""
        url = self.external_id or ""
        if self.kind != ActionKind.DRAFT_PR.value or not url.startswith(_PR_SCHEMES):
            return None
        return url if not any(ch.isspace() or ch in "\"'<>" for ch in url) else None

    @property
    def lead(self) -> str | None:
        """The proposal's headline when it says something its sections do not, else None.

        A Slack text or a note's Summary line opens the body already, a field suggestion's
        headline restates its lines, and an unknown kind's headline is just the kind: the
        timeline shows each of those once, in the body.
        """
        head = self.proposal.headline.strip()
        body = "\n".join(line for _, lines in self.proposal.sections for line in lines).strip()
        derived = self.kind == ActionKind.FIELD_SUGGESTION.value and bool(body)
        if not head or head == self.kind or derived or body.startswith(head):
            return None
        return head


@dataclass(frozen=True)
class FixSpecRecord:
    """A fix spec as the timeline shows it on the run that drafted it."""

    spec_id: int
    status: str
    repo: str
    spec: SpecView
    reasons: list[str]


@dataclass(frozen=True)
class FixStep:
    """A fix lane step that is not a run: a decision on a spec, an expiry, a PR click."""

    step: ClassVar[str] = "fix"

    at: str
    name: str
    detail: str | None = None
    tone: str | None = None  # "useful" or "wrong": approved or rejected


@dataclass(frozen=True)
class RunBlock:
    step: ClassVar[str] = "run"

    run_id: str
    stage: str
    lane: str
    status: str
    started_at: str
    finished_at: str | None
    output: dict[str, Any] | None
    withheld: list[str]
    error: str | None
    actions: list[ActionBlock]
    ledger: list[LedgerRow]
    cost_usd: Decimal
    specs: list[FixSpecRecord] = field(default_factory=lambda: list[FixSpecRecord]())
    build: BuildSummary | None = None  # a fix_build run's tests, diff size and report


@dataclass(frozen=True)
class StageJob:
    """One job of a revision: the triage stage, or a later stage such as investigate."""

    job_id: int
    stage: str
    state: str
    attempts: int
    created_at: str


@dataclass(frozen=True)
class RevisionBlock:
    revision: str
    received_at: str
    jobs: list[StageJob]  # oldest first, one per stage
    snapshot_title: str | None
    snapshot_excerpt: str | None
    snapshot_withheld: bool
    snapshot_at: str | None
    runs: list[RunBlock]
    fix_steps: list[FixStep] = field(default_factory=lambda: list[FixStep]())

    @property
    def steps(self) -> list[RunBlock | FixStep]:
        """The runs in order with each fix step placed before the first run that started
        after it."""
        pending = sorted(self.fix_steps, key=lambda step: step.at)
        out: list[RunBlock | FixStep] = []
        for run in self.runs:
            while pending and pending[0].at < run.started_at:
                out.append(pending.pop(0))
            out.append(run)
        return [*out, *pending]


@dataclass(frozen=True)
class TimelineFix:
    """The ticket's spec an approver can still act on."""

    spec_id: int
    status: str
    title: str | None
    open_outbox_id: int | None  # its suggested row, when "Open draft PR" applies


@dataclass(frozen=True)
class Timeline:
    source: str
    key: str
    title: str | None
    revisions: list[RevisionBlock]
    cost_usd: Decimal
    fix: TimelineFix | None = None

    @property
    def calls(self) -> int:
        """Model calls on this ticket: ledger rows that count toward spend (not released)."""
        return sum(
            1
            for rev in self.revisions
            for run in rev.runs
            for row in run.ledger
            if row.status != "released"
        )

    @property
    def triage(self) -> dict[str, Any] | None:
        """The newest triage output (route, priority, labels…), if a run produced one."""
        for rev in reversed(self.revisions):
            for run in reversed(rev.runs):
                if run.lane == "triage" and run.output and not run.withheld:
                    return run.output
        return None


# --- the list ------------------------------------------------------------------------------


def ticket_count(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT COUNT(*) FROM (SELECT 1 FROM jobs GROUP BY source, key)").fetchone()
    return int(row[0]) if row is not None else 0


def ticket_list(conn: sqlite3.Connection, *, limit: int = TICKET_LIMIT) -> list[TicketRow]:
    """One row per ticket, newest activity first (at most `limit`)."""
    tickets: dict[tuple[str, str], dict[str, Any]] = {}
    for row in conn.execute(
        "SELECT source, key, COUNT(DISTINCT revision) AS revisions, MAX(created_at) AS last_at"
        " FROM jobs GROUP BY source, key"
    ):
        tickets[(str(row["source"]), str(row["key"]))] = {
            "revisions": int(row["revisions"]),
            "last_at": as_text(row["last_at"]),
            "runs": 0,
            "pending": 0,
            "reviewed": 0,
        }

    def bump(source: object, key: object, at: object) -> dict[str, Any] | None:
        entry = tickets.get((as_text(source), as_text(key)))
        if entry is not None and as_text(at) > entry["last_at"]:
            entry["last_at"] = as_text(at)
        return entry

    for row in conn.execute(
        "SELECT j.source, j.key, COUNT(*) AS n, MAX(COALESCE(r.finished_at, r.started_at)) AS at"
        " FROM runs r JOIN jobs j ON j.id = r.job_id GROUP BY j.source, j.key"
    ):
        entry = bump(row["source"], row["key"], row["at"])
        if entry is not None:
            entry["runs"] = int(row["n"])

    marks = ", ".join("?" for _ in REVIEWABLE_OUTCOMES)
    for row in conn.execute(
        "SELECT o.source, o.key, MAX(o.updated_at) AS at,"
        f" SUM(CASE WHEN o.outcome IN ({marks}) AND NOT EXISTS"
        "   (SELECT 1 FROM reviews v WHERE v.outbox_id = o.id) THEN 1 ELSE 0 END) AS pending,"
        " SUM(CASE WHEN EXISTS (SELECT 1 FROM reviews v WHERE v.outbox_id = o.id)"
        "   THEN 1 ELSE 0 END) AS reviewed"
        " FROM outbox o GROUP BY o.source, o.key",
        REVIEWABLE_OUTCOMES,
    ):
        entry = bump(row["source"], row["key"], row["at"])
        if entry is not None:
            entry["pending"] = int(row["pending"] or 0)
            entry["reviewed"] = int(row["reviewed"] or 0)

    ordered = sorted(tickets.items(), key=lambda item: (item[1]["last_at"], item[0]), reverse=True)
    page = ordered[:limit]
    cost = _ticket_costs(conn, [pair for pair, _ in page])
    rows: list[TicketRow] = []
    for (source, key), entry in page:
        snap = conn.execute(
            "SELECT title, withheld FROM case_snapshots WHERE source = ? AND key = ?"
            " ORDER BY created_at DESC LIMIT 1",
            (source, key),
        ).fetchone()
        title = (
            as_text(snap["title"]) or None if snap is not None and not snap["withheld"] else None
        )
        rows.append(
            TicketRow(
                source=source,
                key=key,
                title=title,
                last_at=entry["last_at"],
                revisions=entry["revisions"],
                runs=entry["runs"],
                pending=entry["pending"],
                reviewed=entry["reviewed"],
                cost_usd=cost.get((source, key), Decimal(0)),
            )
        )
    return rows


def _ticket_costs(
    conn: sqlite3.Connection, pairs: list[tuple[str, str]]
) -> dict[tuple[str, str], Decimal]:
    """Spend per ticket for the tickets on the page, through the same rule as a run's cost."""
    by_run: dict[str, tuple[str, str]] = {}
    for source, key in pairs:
        for row in conn.execute(
            "SELECT r.run_id FROM runs r JOIN jobs j ON j.id = r.job_id"
            " WHERE j.source = ? AND j.key = ?",
            (source, key),
        ):
            by_run[str(row["run_id"])] = (source, key)
    total: dict[tuple[str, str], Decimal] = {}
    for run_id, amount in spend_by_run(conn, by_run).items():
        pair = by_run[run_id]
        total[pair] = total.get(pair, Decimal(0)) + amount
    return total


def find_ticket(conn: sqlite3.Connection, key: str) -> tuple[str, str] | None:
    """`(source, key)` of the newest job whose key matches, ignoring case."""
    row = conn.execute(
        "SELECT source, key FROM jobs WHERE key = ? COLLATE NOCASE ORDER BY id DESC LIMIT 1",
        (key.strip(),),
    ).fetchone()
    return None if row is None else (str(row["source"]), str(row["key"]))


# --- one ticket ------------------------------------------------------------------------------


def timeline(conn: sqlite3.Connection, source: str, key: str) -> Timeline | None:
    rows = conn.execute(
        "SELECT id, revision, stage, state, attempts, created_at FROM jobs"
        " WHERE source = ? AND key = ? ORDER BY created_at, id",
        (source, key),
    ).fetchall()
    if not rows:
        return None
    by_revision: dict[str, list[StageJob]] = {}  # first-seen order: oldest revision first
    for row in rows:
        by_revision.setdefault(as_text(row["revision"]), []).append(
            StageJob(
                job_id=int(row["id"]),
                stage=as_text(row["stage"]) or "triage",
                state=as_text(row["state"]),
                attempts=int(row["attempts"] or 0),
                created_at=as_text(row["created_at"]),
            )
        )
    revisions: list[RevisionBlock] = []
    for revision, jobs in by_revision.items():
        snap = conn.execute(
            "SELECT title, excerpt, withheld, created_at FROM case_snapshots"
            " WHERE source = ? AND key = ? AND revision = ?",
            (source, key, revision),
        ).fetchone()
        withheld = snap is not None and bool(snap["withheld"])
        specs = _spec_rows(conn, source, key, revision)
        runs = [run for job in jobs for run in _runs(conn, job.job_id, job.stage, specs)]
        revisions.append(
            RevisionBlock(
                revision=revision,
                received_at=jobs[0].created_at,
                jobs=jobs,
                snapshot_title=as_text(snap["title"])
                if snap is not None and not withheld
                else None,
                snapshot_excerpt=(
                    as_text(snap["excerpt"]) if snap is not None and not withheld else None
                ),
                snapshot_withheld=withheld,
                snapshot_at=None if snap is None else as_text(snap["created_at"]),
                runs=sorted(runs, key=_run_order),
                fix_steps=_fix_steps(conn, specs, runs),
            )
        )
    title = next((r.snapshot_title for r in reversed(revisions) if r.snapshot_title), None)
    total = sum((run.cost_usd for rev in revisions for run in rev.runs), Decimal(0))
    return Timeline(
        source=source,
        key=key,
        title=title,
        revisions=revisions,
        cost_usd=total,
        fix=_open_fix(conn, source, key),
    )


def _open_fix(conn: sqlite3.Connection, source: str, key: str) -> TimelineFix | None:
    """The ticket's newest spec an approver can still withdraw, and its row to open."""
    marks = ", ".join("?" for _ in _WITHDRAWABLE)
    row = conn.execute(
        "SELECT id, revision, status, spec_json, outbox_id FROM fix_specs"
        f" WHERE source = ? AND key = ? AND status IN ({marks}) ORDER BY id DESC LIMIT 1",
        (source, key, *_WITHDRAWABLE),
    ).fetchone()
    if row is None:
        return None
    open_id: int | None = None
    if row["status"] == "built" and row["outbox_id"] is not None:
        waiting = conn.execute(
            "SELECT 1 FROM jobs WHERE source = ? AND key = ? AND revision = ?"
            " AND stage = 'fix_pr' AND state IN ('queued', 'leased')",
            (source, key, row["revision"]),
        ).fetchone()
        linked = conn.execute(
            "SELECT outcome FROM outbox WHERE id = ? AND kind = ?",
            (row["outbox_id"], ActionKind.DRAFT_PR.value),
        ).fetchone()
        if waiting is None and linked is not None and linked["outcome"] == "suggested":
            open_id = int(row["outbox_id"])
    return TimelineFix(
        spec_id=int(row["id"]),
        status=as_text(row["status"]),
        title=spec_view(load_json(row["spec_json"])).title,
        open_outbox_id=open_id,
    )


def _run_order(block: RunBlock) -> tuple[str, int, int]:
    return (
        block.started_at,
        _STAGE_ORDER.get(block.stage, 2),
        _LANE_ORDER.get(block.lane, 2),
    )


def _spec_rows(conn: sqlite3.Connection, source: str, key: str, revision: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM fix_specs WHERE source = ? AND key = ? AND revision = ? ORDER BY id",
        (source, key, revision),
    ).fetchall()


def _spec_record(row: sqlite3.Row) -> FixSpecRecord:
    return FixSpecRecord(
        spec_id=int(row["id"]),
        status=as_text(row["status"]),
        repo=as_text(row["repo"]),
        spec=spec_view(load_json(row["spec_json"])),
        reasons=json_lines(row["reasons_json"]),
    )


def _fix_steps(
    conn: sqlite3.Connection, specs: list[sqlite3.Row], runs: list[RunBlock]
) -> list[FixStep]:
    """Decisions on this revision's specs, expiries, "Open draft PR" clicks, and any spec whose
    drafting run is not on the page."""
    shown = {spec.spec_id for run in runs for spec in run.specs}
    steps: list[FixStep] = []
    for row in specs:
        status = as_text(row["status"])
        if int(row["id"]) not in shown:
            record = _spec_record(row)
            steps.append(
                FixStep(
                    at=as_text(row["created_at"]),
                    name="Fix spec",
                    detail=record.spec.title or "; ".join(record.reasons) or None,
                )
            )
        withdrawn = conn.execute(
            "SELECT from_status, approver, reason, created_at FROM fix_withdrawals"
            " WHERE spec_id = ?",
            (row["id"],),
        ).fetchone()
        if withdrawn is not None:
            status = as_text(withdrawn["from_status"])  # the decision it carried, if any
        by, at = row["decided_by"], row["decided_at"]
        if by is not None and at is not None:
            if status == "rejected":
                reason = None if row["reason"] is None else as_text(row["reason"])
                steps.append(
                    FixStep(at=as_text(at), name=f"Rejected by {by}", detail=reason, tone="wrong")
                )
            elif status in _DECIDED:
                steps.append(FixStep(at=as_text(at), name=f"Approved by {by}", tone="useful"))
        if withdrawn is not None:
            steps.append(
                FixStep(
                    at=as_text(withdrawn["created_at"]),
                    name=f"Withdrawn by {as_text(withdrawn['approver'])}",
                    detail=(None if withdrawn["reason"] is None else as_text(withdrawn["reason"])),
                )
            )
        if status == "expired":
            built = by is not None
            steps.append(
                FixStep(
                    at=as_text(row["updated_at"]),
                    name="Expired",
                    detail=(
                        "The built change was not opened in time; the ticket can get another spec."
                        if built
                        else "No approver decided in time; the ticket can get another spec."
                    ),
                )
            )
    outbox_ids = {action.outbox_id for run in runs for action in run.actions}
    for row in specs:
        if row["outbox_id"] is not None:
            outbox_ids.add(int(row["outbox_id"]))
    for outbox_id in sorted(outbox_ids):
        click = conn.execute(
            "SELECT approver, created_at FROM fix_approvals WHERE outbox_id = ?", (outbox_id,)
        ).fetchone()
        if click is not None:
            steps.append(
                FixStep(
                    at=as_text(click["created_at"]),
                    name=f"Open draft PR approved by {as_text(click['approver'])}",
                    tone="useful",
                )
            )
    return steps


def _runs(
    conn: sqlite3.Connection, job_id: int, stage: str, specs: list[sqlite3.Row] | None = None
) -> list[RunBlock]:
    rows = conn.execute(
        "SELECT run_id, lane, status, output_json, started_at, finished_at FROM runs"
        " WHERE job_id = ? ORDER BY started_at, rowid",
        (job_id,),
    ).fetchall()
    spend = spend_by_run(conn, (str(r["run_id"]) for r in rows))
    blocks: list[RunBlock] = []
    for row in rows:
        run_id = str(row["run_id"])
        stored = load_json(row["output_json"])
        output: object = stored.get("output")
        blocks.append(
            RunBlock(
                run_id=run_id,
                stage=stage,
                lane=as_text(row["lane"]) or "engine",
                status=as_text(row["status"]),
                started_at=as_text(row["started_at"]),
                finished_at=None if row["finished_at"] is None else str(row["finished_at"]),
                output=as_dict(output) if output is not None else None,
                withheld=as_lines(stored.get("violations")) if "withheld" in stored else [],
                error=as_text(stored.get("error")) or None,
                actions=_actions(conn, run_id),
                ledger=_ledger(conn, run_id),
                cost_usd=spend.get(run_id, Decimal(0)),
                specs=[_spec_record(r) for r in specs or () if as_text(r["run_id"]) == run_id],
                build=build_summary(stored) if as_text(row["lane"]) == "fix_build" else None,
            )
        )
    return blocks


def _actions(conn: sqlite3.Connection, run_id: str) -> list[ActionBlock]:
    actions: list[ActionBlock] = []
    for row in conn.execute(
        "SELECT id, kind, mode, outcome, external_id, payload_json, created_at, updated_at"
        " FROM outbox WHERE run_id = ? ORDER BY id",
        (run_id,),
    ).fetchall():
        reviews = [
            ReviewRow(
                label=str(v["label"]),
                reason=None if v["reason"] is None else str(v["reason"]),
                reviewer=str(v["reviewer"]),
                created_at=str(v["created_at"]),
            )
            for v in conn.execute(
                "SELECT label, reason, reviewer, created_at FROM reviews"
                " WHERE outbox_id = ? ORDER BY id",
                (row["id"],),
            )
        ]
        actions.append(
            ActionBlock(
                outbox_id=int(row["id"]),
                kind=as_text(row["kind"]),
                mode=None if row["mode"] is None else str(row["mode"]),
                outcome=as_text(row["outcome"]),
                external_id=None if row["external_id"] is None else str(row["external_id"]),
                created_at=as_text(row["created_at"]),
                updated_at=as_text(row["updated_at"]),
                proposal=proposal_view(as_text(row["kind"]), load_json(row["payload_json"])),
                reviews=reviews,
            )
        )
    return actions


def _ledger(conn: sqlite3.Connection, run_id: str) -> list[LedgerRow]:
    return [
        LedgerRow(
            id=int(row["id"]),
            model=as_text(row["model"]),
            prompt_tag=as_text(row["prompt_tag"]),
            status=as_text(row["status"]),
            est_usd=to_decimal(row["est_usd"]),
            actual_usd=None if row["actual_usd"] is None else to_decimal(row["actual_usd"]),
            input_tokens=int(row["input_tokens"] or 0),
            output_tokens=int(row["output_tokens"] or 0),
            fallback=None if row["fallback"] is None else str(row["fallback"]),
            created_at=as_text(row["created_at"]),
        )
        for row in conn.execute(
            "SELECT id, model, prompt_tag, status, est_usd, actual_usd, input_tokens,"
            " output_tokens, fallback, created_at FROM ledger WHERE run_id = ? ORDER BY id",
            (run_id,),
        )
    ]
