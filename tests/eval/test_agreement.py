import sqlite3

import pytest

from firstline.autonomy import ActionKind, Mode
from firstline.config import DEFAULT_BARS
from firstline.eval.agreement import (
    Evidence,
    gather_evidence,
    pct,
    pct1_floor,
    promotion_blocker,
)
from firstline.store import open_db
from firstline.store.reviews import ReviewStore


def _outbox(conn: sqlite3.Connection, kind: str) -> int:
    cur = conn.execute("INSERT INTO outbox (kind, outcome) VALUES (?, 'shadowed')", (kind,))
    assert cur.lastrowid is not None
    return cur.lastrowid


def test_evidence_properties() -> None:
    ev = Evidence(ActionKind.INTERNAL_NOTE, 94, 6, 0.9)
    assert ev.reviews == 100
    assert ev.agreement == 0.94
    assert ev.lower_bound == pytest.approx(0.8752, abs=1e-4)
    assert ev.clears_bar is False
    empty = Evidence(ActionKind.INTERNAL_NOTE, 0, 0, 0.8)
    assert empty.agreement is None
    assert empty.clears_bar is False
    assert Evidence(ActionKind.INTERNAL_NOTE, 35, 0, 0.9).clears_bar is True


def test_to_audit() -> None:
    assert Evidence(ActionKind.INTERNAL_NOTE, 94, 6, 0.9).to_audit() == {
        "useful": 94,
        "wrong": 6,
        "reviews": 100,
        "agreement": 0.94,
        "lower_bound": 0.8752,
        "bar": 0.9,
    }
    assert Evidence(ActionKind.INTERNAL_NOTE, 0, 0, 0.8).to_audit()["agreement"] is None


def test_gather_evidence_from_reviews() -> None:
    conn = open_db(":memory:")
    store = ReviewStore(conn)
    a, b, c = (_outbox(conn, "internal_note") for _ in range(3))
    d = _outbox(conn, "slack_message")
    store.add(a, "useful", reviewer="maya")
    store.add(b, "wrong", reviewer="maya")
    store.add(c, "wrong", reviewer="sam")
    store.add(c, "useful", reviewer="sam")  # relabel: only the latest counts
    store.add(d, "wrong", reviewer="sam")
    ev = gather_evidence(conn, DEFAULT_BARS)
    assert set(ev) == set(ActionKind)
    note = ev[ActionKind.INTERNAL_NOTE]
    assert (note.useful, note.wrong) == (2, 1)
    slack = ev[ActionKind.SLACK_MESSAGE]
    assert (slack.useful, slack.wrong) == (0, 1)
    draft = ev[ActionKind.DRAFT_PR]
    assert (draft.useful, draft.wrong, draft.bar) == (0, 0, 0.95)


def test_gather_evidence_ignores_unknown_kinds() -> None:
    conn = open_db(":memory:")
    oid = _outbox(conn, "carrier_pigeon")
    ReviewStore(conn).add(oid, "useful", reviewer="maya")
    ev = gather_evidence(conn, DEFAULT_BARS)
    assert set(ev) == set(ActionKind)
    assert all(e.reviews == 0 for e in ev.values())


def test_promotion_blocker_messages() -> None:
    bar = 0.9
    kind = ActionKind.INTERNAL_NOTE
    field = ActionKind.FIELD_SUGGESTION
    draft = ActionKind.DRAFT_PR
    assert promotion_blocker(draft, Mode.SUGGEST, Evidence(draft, 0, 0, bar)) is None
    assert (
        promotion_blocker(field, Mode.AUTO, Evidence(field, 99, 0, bar))
        == "Capped at suggest: field_suggestion never goes above suggest."
    )
    assert (
        promotion_blocker(kind, Mode.AUTO, Evidence(kind, 0, 0, bar))
        == "No reviews yet. Mark this action's proposals in the Review Inbox to build evidence."
    )
    assert promotion_blocker(kind, Mode.AUTO, Evidence(kind, 34, 0, bar)) == (
        "Lower bound 89.8% is below the bar of 90% (34 reviews, 100% agreement)."
        " More useful reviews raise it."
    )
    assert promotion_blocker(kind, Mode.AUTO, Evidence(kind, 35, 0, bar)) is None
    slack = ActionKind.SLACK_MESSAGE
    assert promotion_blocker(slack, Mode.SUGGEST, Evidence(slack, 0, 0, bar)) is None
    assert promotion_blocker(kind, Mode.OFF, Evidence(kind, 0, 0, bar)) is None


def test_pct_floors() -> None:
    assert pct(0.999) == "99%"
    assert pct(1.0) == "100%"
    assert pct(0.94) == "94%"
    assert pct(0.9) == "90%"
    assert pct1_floor(0.8985) == "89.8%"
    assert pct1_floor(0.7225) == "72.2%"
    assert pct1_floor(0.94) == "94.0%"


def _pr_row(conn: sqlite3.Connection, key: str, revision: str) -> int:
    cur = conn.execute(
        "INSERT INTO outbox (kind, source, key, outcome, payload_json)"
        " VALUES ('draft_pr', 'fake', ?, 'suggested', json_object('revision', ?))",
        (key, revision),
    )
    assert cur.lastrowid is not None
    return cur.lastrowid


def test_draft_pr_evidence_counts_once_per_ticket_revision() -> None:
    """A fix_pr resubmission leaves a second reviewable row for the same pull request: both
    labelled would count the one change twice toward the bar."""
    conn = open_db(":memory:")
    store = ReviewStore(conn)
    first, second = _pr_row(conn, "SUP-1", "r1"), _pr_row(conn, "SUP-1", "r1")
    store.add(first, "useful", reviewer="maya")
    store.add(second, "useful", reviewer="maya")
    other = _pr_row(conn, "SUP-1", "r2")  # another revision is another change
    store.add(other, "useful", reviewer="maya")
    ev = gather_evidence(conn, DEFAULT_BARS)[ActionKind.DRAFT_PR]
    assert (ev.useful, ev.wrong) == (2, 0)
    # The latest label across the revision's rows wins.
    store.add(first, "wrong", reviewer="omar")
    ev = gather_evidence(conn, DEFAULT_BARS)[ActionKind.DRAFT_PR]
    assert (ev.useful, ev.wrong) == (1, 1)


def test_other_kinds_still_count_per_proposal() -> None:
    conn = open_db(":memory:")
    store = ReviewStore(conn)
    for _ in range(2):
        cur = conn.execute(
            "INSERT INTO outbox (kind, source, key, outcome, payload_json)"
            " VALUES ('internal_note', 'fake', 'SUP-1', 'shadowed', '{\"revision\": \"r1\"}')"
        )
        assert cur.lastrowid is not None
        store.add(cur.lastrowid, "useful", reviewer="maya")
    assert gather_evidence(conn, DEFAULT_BARS)[ActionKind.INTERNAL_NOTE].useful == 2


@pytest.mark.parametrize(
    ("mode", "useful", "expected"),
    [
        (Mode.AUTO, 0, Mode.SUGGEST),
        (Mode.AUTO, 30, Mode.SUGGEST),
        (Mode.AUTO, 80, Mode.AUTO),
        (Mode.SUGGEST, 0, Mode.SUGGEST),
        (Mode.SHADOW, 80, Mode.SHADOW),
    ],
)
def test_draft_pr_acts_at_auto_only_while_the_bar_clears(
    mode: Mode, useful: int, expected: Mode
) -> None:
    from firstline.eval.agreement import bar_mode

    kind = ActionKind.DRAFT_PR
    assert bar_mode(kind, mode, Evidence(kind, useful, 0, DEFAULT_BARS[kind])) is expected
    # Other kinds are not touched here (the UI's promotion gate covers them).
    note = ActionKind.SLACK_MESSAGE
    assert bar_mode(note, Mode.AUTO, Evidence(note, 0, 0, 0.85)) is Mode.AUTO
