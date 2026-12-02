"""Review Inbox queries: the pending queue, proposal views, review sessions and the receipt."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from firstline.autonomy import ActionKind, Mode
from firstline.store.db import iso
from firstline.store.reviews import ReviewStore
from firstline.ui.db import connect
from firstline.ui.queries.inbox import (
    ProposalView,
    ReviewSession,
    pending_items,
    proposal_view,
    receipt_text,
    review_session,
)

T0 = datetime(2026, 12, 2, 9, 0, tzinfo=UTC)


def _shadowed_ids(conn: sqlite3.Connection) -> list[int]:
    rows = conn.execute("SELECT id FROM outbox WHERE outcome='shadowed' ORDER BY created_at, id")
    return [int(r["id"]) for r in rows]


def _run_spend(conn: sqlite3.Connection, run_id: str) -> Decimal:
    total = Decimal(0)
    for r in conn.execute(
        "SELECT status, est_usd, actual_usd FROM ledger WHERE run_id=?", (run_id,)
    ):
        if r["status"] == "settled":
            total += Decimal(r["actual_usd"])
        elif r["status"] == "reserved":
            total += Decimal(r["est_usd"])
    return total


def _label_at(conn: sqlite3.Connection, outbox_id: int, label: str, at: datetime, who: str) -> None:
    ReviewStore(conn, clock=lambda: at).add(outbox_id, label, reviewer=who, actor=f"ui:{who}")


def test_pending_items_on_replay_db(db: Path) -> None:
    conn = connect(db)
    try:
        items, total = pending_items(conn)
        shadowed = _shadowed_ids(conn)
        assert len(shadowed) > 10
        assert total == len(shadowed) == len(items)
        assert [item.outbox_id for item in items] == shadowed  # created_at, id
        assert {
            ActionKind.INTERNAL_NOTE,
            ActionKind.FIELD_SUGGESTION,
            ActionKind.SLACK_MESSAGE,
        } <= {item.kind for item in items}
        snapshots = {
            (str(r["source"]), str(r["key"]), str(r["revision"]))
            for r in conn.execute("SELECT source, key, revision FROM case_snapshots")
        }
        for item in items:
            assert item.mode == Mode.SHADOW
            assert item.lane in {"triage", "assist"}
            assert item.revision
            assert item.cost_usd == _run_spend(conn, item.run_id) > 0
            assert item.proposal.headline
            if (item.source, item.key, item.revision) in snapshots:
                assert item.title
                assert not item.withheld
        notes = [item for item in items if item.kind == ActionKind.INTERNAL_NOTE]
        assert notes
        for note in notes:  # a note's similar tickets come from its job's triage verdict
            triage = conn.execute(
                "SELECT t.output_json FROM runs t JOIN runs n ON n.job_id = t.job_id"
                " WHERE n.run_id = ? AND t.lane = 'triage'",
                (note.run_id,),
            ).fetchone()
            verdict = json.loads(triage["output_json"]).get("output", {})
            assert [(s.key, s.title, s.score) for s in note.similar] == [
                (h["key"], h["title"], h["score"]) for h in verdict.get("similar", [])
            ]
        assert any(note.similar for note in notes), "some fixture note has similar tickets"
    finally:
        conn.close()


def test_pending_items_limit_and_labels(db: Path) -> None:
    conn = connect(db)
    try:
        shadowed = _shadowed_ids(conn)
        items, total = pending_items(conn, limit=3)
        assert [item.outbox_id for item in items] == shadowed[:3]
        assert total == len(shadowed)
        ReviewStore(conn).add(shadowed[0], "useful", reviewer="sam")
        items, total = pending_items(conn)
        assert shadowed[0] not in [item.outbox_id for item in items]
        assert total == len(shadowed) - 1
    finally:
        conn.close()


def test_pending_items_snapshot_states(db: Path) -> None:
    conn = connect(db)
    try:
        conn.execute(
            "UPDATE case_snapshots SET title='', excerpt='', withheld='scrub' WHERE key='SUP-1'"
        )
        conn.execute("DELETE FROM case_snapshots WHERE key='SUP-2'")
        items, _ = pending_items(conn)
        sup1 = [item for item in items if item.key == "SUP-1"]
        sup2 = [item for item in items if item.key == "SUP-2"]
        assert sup1 and all(i.withheld and i.title is None and i.excerpt is None for i in sup1)
        assert sup2 and all(not i.withheld and i.title is None and i.excerpt is None for i in sup2)
    finally:
        conn.close()


def test_pending_items_on_empty_db(empty_db: Path) -> None:
    conn = connect(empty_db)
    try:
        assert pending_items(conn) == ([], 0)
    finally:
        conn.close()


def test_proposal_view_shapes() -> None:
    note = proposal_view(
        "internal_note",
        {
            "kind": "internal_note",
            "note": {
                "run_id": "r1",
                "title": "Firstline: support assist",
                "sections": [
                    {"heading": "Summary", "lines": ["Customer cannot sign in.", "Second line."]},
                    {"heading": "Next steps", "lines": ["Check the mail log."]},
                ],
            },
            "slack": None,
            "payload": {},
        },
    )
    assert note == ProposalView(
        headline="Customer cannot sign in.",
        sections=[
            ("Summary", ["Customer cannot sign in.", "Second line."]),
            ("Next steps", ["Check the mail log."]),
        ],
    )
    untitled = proposal_view(
        "internal_note",
        {"note": {"title": "Firstline: support assist", "sections": [{"heading": "Next steps"}]}},
    )
    assert untitled.headline == "Firstline: support assist"
    assert untitled.sections == [("Next steps", [])]

    slack = proposal_view(
        "slack_message",
        {"slack": {"text": "[SUP-5] Export job crashes triaged as bug/p2", "link": None}},
    )
    assert slack == ProposalView(
        headline="[SUP-5] Export job crashes triaged as bug/p2",
        sections=[("Slack message", ["[SUP-5] Export job crashes triaged as bug/p2"])],
    )
    linked = proposal_view(
        "slack_message", {"slack": {"text": "Heads up", "link": "https://jira.example.com/SUP-5"}}
    )
    assert linked.sections == [("Slack message", ["Heads up", "https://jira.example.com/SUP-5"])]

    fields = proposal_view(
        "field_suggestion",
        {"payload": {"route": "bug", "priority": "p2", "labels": "export,regression"}},
    )
    assert fields == ProposalView(
        headline="route bug · p2 · export, regression",
        sections=[
            ("Field suggestion", ["route: bug", "priority: p2", "labels: export, regression"])
        ],
    )
    flagged = proposal_view(
        "field_suggestion",
        {"payload": {"route": "support", "priority": "p3", "labels": "", "needs_review": "true"}},
    )
    assert flagged.headline == "route support · p3"
    assert flagged.sections == [
        ("Field suggestion", ["route: support", "priority: p3", "labels: none", "needs review"])
    ]

    other = proposal_view("draft_pr", {"payload": {"title": "Fix export", "branch": "fl/1"}})
    assert other == ProposalView(
        headline="draft_pr", sections=[("branch", ["fl/1"]), ("title", ["Fix export"])]
    )
    # A refused or withheld payload never raises.
    refused = proposal_view("internal_note", {"violations": ["leak:EMAIL", "mention"]})
    assert refused == ProposalView(
        headline="internal_note", sections=[("violations", ["leak:EMAIL", "mention"])]
    )
    assert proposal_view("field_suggestion", {}).headline == "field_suggestion"


def test_review_session_chains_and_pace(db: Path) -> None:
    conn = connect(db)
    try:
        # Two proposals from one run (a triage run proposes fields and a Slack message).
        first = pending_items(conn)[0][0]
        conn.execute(
            "INSERT INTO outbox (run_id, kind, source, key, mode, outcome, payload_json,"
            " created_at, updated_at) VALUES (?, 'slack_message', ?, ?, 'shadow', 'shadowed',"
            " '{}', ?, ?)",
            (first.run_id, first.source, first.key, first.created_at, first.created_at),
        )
        items, _ = pending_items(conn)
        shared_run = first.run_id
        pair = [item.outbox_id for item in items if item.run_id == shared_run]
        assert len(pair) == 2
        others = [item.outbox_id for item in items if item.run_id != shared_run]
        for oid, seconds, label in [
            (others[0], 0, "useful"),
            (others[1], 30, "wrong"),
            (others[2], 60, "useful"),
            (pair[0], 40 * 60, "useful"),
            (pair[1], 40 * 60 + 20, "wrong"),
        ]:
            _label_at(conn, oid, label, T0 + timedelta(seconds=seconds), "maya")
        _label_at(conn, others[3], "useful", T0 + timedelta(minutes=20), "sam")  # another reviewer

        now = review_session(conn, "maya", T0 + timedelta(minutes=41))
        assert now == ReviewSession(
            reviewer="maya",
            started_at=iso(T0 + timedelta(minutes=40)),
            last_at=iso(T0 + timedelta(minutes=40, seconds=20)),
            reviewed=2,
            useful=1,
            spent_usd=_run_spend(conn, shared_run),  # one run, counted once
            previous_pace_s=30.0,
        )
        assert now.duration_s == 20.0
        assert now.elapsed_s(T0 + timedelta(minutes=41)) == 60.0

        later = review_session(conn, "maya", T0 + timedelta(minutes=90))
        assert later.reviewed == 0 and later.useful == 0
        assert later.started_at is None and later.last_at is None
        assert later.spent_usd == Decimal(0)
        assert later.previous_pace_s == 20.0  # the last chain, now finished
        assert later.elapsed_s(T0 + timedelta(minutes=90)) == 0.0

        single = review_session(conn, "sam", T0 + timedelta(minutes=21))
        assert single.reviewed == 1 and single.previous_pace_s is None
        assert review_session(conn, "nobody", T0) == ReviewSession(
            reviewer="nobody",
            started_at=None,
            last_at=None,
            reviewed=0,
            useful=0,
            spent_usd=Decimal(0),
            previous_pace_s=None,
        )
    finally:
        conn.close()


def test_review_session_relabel_counts_once(db: Path) -> None:
    conn = connect(db)
    try:
        first = pending_items(conn)[0][0].outbox_id
        _label_at(conn, first, "useful", T0, "maya")
        _label_at(conn, first, "wrong", T0 + timedelta(seconds=10), "maya")  # second tab
        session = review_session(conn, "maya", T0 + timedelta(minutes=1))
        assert session.reviewed == 1
        assert session.useful == 0  # the latest label counts
    finally:
        conn.close()


def test_receipt_text() -> None:
    session = ReviewSession(
        reviewer="maya",
        started_at="2026-12-02T14:00:00.000000Z",
        last_at="2026-12-02T14:05:02.000000Z",
        reviewed=40,
        useful=36,
        spent_usd=Decimal("0.84"),
        previous_pace_s=None,
    )
    assert receipt_text(session) == "Cleared 40 in 5:02 · 90% useful · $0.84 spent"
    nearly = ReviewSession(
        reviewer="maya",
        started_at="2026-12-02T14:00:00.000000Z",
        last_at="2026-12-02T14:01:00.900000Z",
        reviewed=80,
        useful=73,
        spent_usd=Decimal("1.5"),
        previous_pace_s=12.5,
    )
    assert receipt_text(nearly) == "Cleared 80 in 1:00 · 91% useful · $1.50 spent"


def test_replay_fixture_restores_rule_timeout(replay_db: Path) -> None:
    """The fixture raises the rule regex timeout only while it builds the database."""
    from firstline.lanes import rules

    assert replay_db.exists()
    assert rules.MATCH_TIMEOUT_S == 0.05


def test_any_kind_carrying_a_note_renders_as_a_note() -> None:
    view = proposal_view(
        "investigation_note",
        {
            "note": {
                "title": "Firstline: investigation",
                "sections": [
                    {"heading": "Summary", "lines": ["Export fails on large files."]},
                    {"heading": "Next steps", "lines": ["Check the worker memory limit."]},
                ],
            }
        },
    )
    assert view.headline == "Export fails on large files."
    assert view.sections == [
        ("Summary", ["Export fails on large files."]),
        ("Next steps", ["Check the worker memory limit."]),
    ]
