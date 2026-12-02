"""The Review Inbox: unlabelled proposals, how each reads, and the reviewer's session.

A proposal is pending while its outbox row is reviewable (`shadowed` or `suggested`) and has
no label yet. A review session is the reviewer's labels chained backwards while each gap is
15 minutes or less; the session before it gives the pace line.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from firstline.autonomy import ActionKind, Mode
from firstline.eval.agreement import pct
from firstline.ui.filters import clock, usd
from firstline.ui.queries._util import (
    PENDING,
    PENDING_ARGS,
    as_dict,
    as_lines,
    as_list,
    as_text,
    load_json,
    pending_count,
    row_spend,
)

INBOX_LIMIT = 100
SESSION_GAP = timedelta(minutes=15)

_ITEMS_SQL = (
    "SELECT o.id, o.run_id, o.kind, o.mode, o.outcome, o.source, o.key, o.payload_json,"
    " o.created_at, r.lane, r.job_id, j.revision AS job_revision"
    " FROM outbox o LEFT JOIN runs r ON r.run_id = o.run_id LEFT JOIN jobs j ON j.id = r.job_id"
    f" WHERE {PENDING} ORDER BY o.created_at, o.id LIMIT ?"
)
_SESSION_SQL = (
    "SELECT v.outbox_id, v.label, v.created_at, o.run_id FROM reviews v"
    " LEFT JOIN outbox o ON o.id = v.outbox_id"
    " WHERE v.reviewer = ? ORDER BY v.created_at DESC, v.id DESC"
)
_SQL_CHUNK = 500  # stays under SQLite's bound-parameter limit


@dataclass(frozen=True)
class ProposalView:
    """A proposal as it would be written: a one-line headline and titled sections of lines."""

    headline: str
    sections: list[tuple[str, list[str]]]


@dataclass(frozen=True)
class SimilarRef:
    key: str
    title: str
    score: float


@dataclass(frozen=True)
class InboxItem:
    outbox_id: int
    kind: ActionKind
    mode: Mode
    run_id: str
    lane: str | None
    source: str
    key: str
    revision: str
    created_at: str
    title: str | None
    excerpt: str | None
    withheld: bool
    proposal: ProposalView
    similar: list[SimilarRef]
    cost_usd: Decimal


@dataclass(frozen=True)
class ReviewSession:
    reviewer: str
    started_at: str | None
    last_at: str | None
    reviewed: int
    useful: int
    spent_usd: Decimal
    previous_pace_s: float | None

    @property
    def duration_s(self) -> float:
        """First label to last label, in seconds (0 without a session)."""
        first, last = _parse_time(self.started_at), _parse_time(self.last_at)
        if first is None or last is None:
            return 0.0
        return max((last - first).total_seconds(), 0.0)

    def elapsed_s(self, now: datetime) -> float:
        """Seconds since the session's first label (0 without a session)."""
        first = _parse_time(self.started_at)
        return 0.0 if first is None else max((now - first).total_seconds(), 0.0)


# --- proposal views ----------------------------------------------------------------------


def proposal_view(kind: str, payload: dict[str, Any]) -> ProposalView:
    """How a stored proposal (`outbox.payload_json`) reads in the UI.

    Never raises: a refused or withheld payload, or a kind this UI does not know, is shown
    as its sorted items under the kind's name.
    """
    if isinstance(payload.get("note"), dict):  # any kind: other branches add note-bearing kinds
        return _note_view(as_dict(payload["note"]))
    if kind == ActionKind.SLACK_MESSAGE.value and isinstance(payload.get("slack"), dict):
        return _slack_view(as_dict(payload["slack"]))
    fields = as_dict(payload.get("payload"))
    if kind == ActionKind.FIELD_SUGGESTION.value and isinstance(payload.get("payload"), dict):
        return _fields_view(fields)
    items = fields or payload
    return ProposalView(
        headline=kind,
        sections=[(str(k), as_lines(v)) for k, v in sorted(items.items()) if v is not None],
    )


def _note_view(note: dict[str, Any]) -> ProposalView:
    sections: list[tuple[str, list[str]]] = []
    for raw in as_list(note.get("sections")):
        section = as_dict(raw)
        sections.append((as_text(section.get("heading")), as_lines(section.get("lines"))))
    summary = next(
        (lines for heading, lines in sections if heading.strip().lower() == "summary" and lines),
        None,
    )
    headline = summary[0] if summary else as_text(note.get("title"))
    return ProposalView(headline=headline, sections=sections)


def _slack_view(slack: dict[str, Any]) -> ProposalView:
    text = as_text(slack.get("text"))
    link = as_text(slack.get("link"))
    return ProposalView(
        headline=text, sections=[("Slack message", [text, link] if link else [text])]
    )


def _fields_view(fields: dict[str, Any]) -> ProposalView:
    route = as_text(fields.get("route"))
    priority = as_text(fields.get("priority"))
    labels = ", ".join(
        part.strip() for part in as_text(fields.get("labels")).split(",") if part.strip()
    )
    headline = " · ".join(part for part in (f"route {route}", priority, labels) if part)
    lines = [f"route: {route}", f"priority: {priority}", f"labels: {labels or 'none'}"]
    if as_text(fields.get("needs_review")).strip().lower() not in ("", "false", "0", "none"):
        lines.append("needs review")
    return ProposalView(headline=headline, sections=[("Field suggestion", lines)])


# --- the pending queue -------------------------------------------------------------------


def pending_items(
    conn: sqlite3.Connection, *, limit: int = INBOX_LIMIT
) -> tuple[list[InboxItem], int]:
    """Up to `limit` unlabelled reviewable proposals, oldest first, and how many are pending."""
    rows = conn.execute(_ITEMS_SQL, (*PENDING_ARGS, limit)).fetchall()
    spend = spend_by_run(conn, {str(r["run_id"]) for r in rows if r["run_id"] is not None})
    similar_by_job: dict[int, list[tuple[str, list[SimilarRef]]]] = {}
    items: list[InboxItem] = []
    for row in rows:
        payload = load_json(row["payload_json"])
        run_id = as_text(row["run_id"])
        revision = as_text(row["job_revision"]) or as_text(payload.get("revision"))
        source, key = as_text(row["source"]), as_text(row["key"])
        snapshot = conn.execute(
            "SELECT title, excerpt, withheld FROM case_snapshots"
            " WHERE source = ? AND key = ? AND revision = ?",
            (source, key, revision),
        ).fetchone()
        title: str | None = None
        excerpt: str | None = None
        withheld = False
        if snapshot is not None:
            withheld = bool(snapshot["withheld"])
            if not withheld:
                title = as_text(snapshot["title"]) or None
                excerpt = as_text(snapshot["excerpt"])
        job_id = row["job_id"]
        similar: list[SimilarRef] = []
        if job_id is not None:
            job = int(job_id)
            if job not in similar_by_job:
                similar_by_job[job] = _triage_runs(conn, job)
            similar = _similar_for(similar_by_job[job], run_id)
        items.append(
            InboxItem(
                outbox_id=int(row["id"]),
                kind=ActionKind(row["kind"]),
                mode=_mode(row["mode"], row["outcome"]),
                run_id=run_id,
                lane=None if row["lane"] is None else str(row["lane"]),
                source=source,
                key=key,
                revision=revision,
                created_at=as_text(row["created_at"]),
                title=title,
                excerpt=excerpt,
                withheld=withheld,
                proposal=proposal_view(str(row["kind"]), payload),
                similar=similar,
                cost_usd=spend.get(run_id, Decimal(0)),
            )
        )
    total = len(items) if len(items) < limit else pending_count(conn)
    return items, total


def _mode(value: object, outcome: object) -> Mode:
    try:
        return Mode(str(value))
    except ValueError:
        return Mode.SUGGEST if outcome == "suggested" else Mode.SHADOW


def _triage_runs(conn: sqlite3.Connection, job_id: int) -> list[tuple[str, list[SimilarRef]]]:
    """The job's triage runs, newest first, each with its similar-ticket hits."""
    rows = conn.execute(
        "SELECT run_id, output_json FROM runs WHERE job_id = ? AND lane = 'triage'"
        " ORDER BY started_at DESC, rowid DESC",
        (job_id,),
    ).fetchall()
    return [(as_text(r["run_id"]), _similar(load_json(r["output_json"]))) for r in rows]


def _similar_for(runs: list[tuple[str, list[SimilarRef]]], run_id: str) -> list[SimilarRef]:
    """The item's own triage run if it is one, else the job's latest triage run."""
    for triage_run, hits in runs:
        if triage_run == run_id:
            return hits
    return runs[0][1] if runs else []


def _similar(stored: dict[str, Any]) -> list[SimilarRef]:
    """`output.similar` of a stored triage run; a withheld output has none."""
    hits: list[SimilarRef] = []
    for raw in as_list(as_dict(stored.get("output")).get("similar")):
        hit = as_dict(raw)
        try:
            score = float(hit.get("score") or 0)
        except (TypeError, ValueError):
            score = 0.0
        if hit.get("key"):
            hits.append(
                SimilarRef(key=as_text(hit["key"]), title=as_text(hit.get("title")), score=score)
            )
    return hits


# --- spend ---------------------------------------------------------------------------------


def spend_by_run(conn: sqlite3.Connection, run_ids: Iterable[str]) -> dict[str, Decimal]:
    """Ledger spend per run: settled rows count `actual_usd`, open reservations `est_usd`,
    released reservations nothing (the rule `Ledger.spent` and the status strip use)."""
    ids = sorted(set(run_ids))
    spent: dict[str, Decimal] = {}
    for start in range(0, len(ids), _SQL_CHUNK):
        chunk = ids[start : start + _SQL_CHUNK]
        marks = ", ".join("?" for _ in chunk)
        for row in conn.execute(
            f"SELECT run_id, status, est_usd, actual_usd FROM ledger WHERE run_id IN ({marks})"
            " AND status IN ('reserved', 'settled')",
            chunk,
        ):
            run_id = str(row["run_id"])
            spent[run_id] = spent.get(run_id, Decimal(0)) + row_spend(
                row["status"], row["est_usd"], row["actual_usd"]
            )
    return spent


# --- review sessions ---------------------------------------------------------------------


@dataclass(frozen=True)
class _Label:
    outbox_id: int
    label: str
    at: datetime
    created_at: str
    run_id: str | None


def review_session(
    conn: sqlite3.Connection, reviewer: str, now: datetime, *, gap: timedelta = SESSION_GAP
) -> ReviewSession:
    """The reviewer's current session and the pace of the one before it.

    Labels chain backwards from the latest while consecutive gaps are at most `gap`. When the
    latest label is more than `gap` before `now`, that chain is over: the current session is
    empty and the chain becomes the previous one.
    """
    chains: list[list[_Label]] = []
    for row in conn.execute(_SESSION_SQL, (reviewer,)):
        at = _parse_time(row["created_at"])
        if at is None:
            continue
        label = _Label(
            outbox_id=int(row["outbox_id"]),
            label=str(row["label"]),
            at=at,
            created_at=str(row["created_at"]),
            run_id=None if row["run_id"] is None else str(row["run_id"]),
        )
        if chains and chains[-1][-1].at - at <= gap:
            chains[-1].append(label)
            continue
        if len(chains) == 2:
            break
        chains.append([label])
    current: list[_Label] = []
    previous: list[_Label] = []
    if chains and now - chains[0][0].at <= gap:
        current = chains[0]
        previous = chains[1] if len(chains) > 1 else []
    elif chains:
        previous = chains[0]

    latest: dict[int, str] = {}
    for label in current:  # newest first: the first label seen per proposal is its latest
        latest.setdefault(label.outbox_id, label.label)
    runs = {label.run_id for label in current if label.run_id is not None}
    pace = None
    if len(previous) >= 2:
        pace = (previous[0].at - previous[-1].at).total_seconds() / (len(previous) - 1)
    return ReviewSession(
        reviewer=reviewer,
        started_at=current[-1].created_at if current else None,
        last_at=current[0].created_at if current else None,
        reviewed=len(latest),
        useful=sum(1 for value in latest.values() if value == "useful"),
        spent_usd=sum(spend_by_run(conn, runs).values(), Decimal(0)),
        previous_pace_s=pace,
    )


def receipt_text(s: ReviewSession) -> str:
    """`Cleared 40 in 5:02 · 91% useful · $0.84 spent` (useful share rounded down)."""
    share = pct(s.useful / s.reviewed) if s.reviewed else "0%"
    return (
        f"Cleared {s.reviewed} in {clock(s.duration_s)} · {share} useful · {usd(s.spent_usd)} spent"
    )


# --- helpers -----------------------------------------------------------------------------


def _parse_time(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        moment = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)
