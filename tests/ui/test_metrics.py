"""The Metrics screen: review agreement per action kind, reviewers, and why proposals were wrong."""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path

from firstline.autonomy import ActionKind, Mode
from firstline.clock import utcnow
from firstline.store.db import iso
from firstline.store.reviews import ReviewStore
from firstline.store.settings import SettingsStore
from firstline.ui.db import connect

from .conftest import MakeClient

AddReviews = Callable[..., list[int]]
HOSTILE = "<script>alert(1)</script>"


def _wrong_with_reason(db: Path, reason: str, key: str = "HIST-900") -> None:
    conn = connect(db)
    try:
        now = iso(utcnow())
        cur = conn.execute(
            "INSERT INTO outbox (run_id, kind, source, key, mode, outcome, payload_json,"
            " created_at, updated_at) VALUES ('hist-run-x', ?, 'fake', ?, 'shadow', 'shadowed',"
            " '{}', ?, ?)",
            (ActionKind.INTERNAL_NOTE.value, key, now, now),
        )
        assert cur.lastrowid is not None
        ReviewStore(conn).add(cur.lastrowid, "wrong", reviewer="sam", reason=reason)
    finally:
        conn.close()


def test_metrics_page(db: Path, make_client: MakeClient, add_reviews: AddReviews) -> None:
    add_reviews(db, ActionKind.INTERNAL_NOTE, 9, 1)
    _wrong_with_reason(db, "missed the SSO setting")
    html = make_client(db).get("/metrics").text
    assert "agreement 81%" in html
    assert "11 reviews" in html
    assert "Internal note" in html
    assert "sam" in html
    assert "missed the SSO setting" in html
    assert "HIST-900" in html


def test_metrics_page_empty(empty_db: Path, make_client: MakeClient) -> None:
    resp = make_client(empty_db).get("/metrics")
    assert resp.status_code == 200
    assert "No reviews yet." in resp.text


def test_reason_is_escaped(db: Path, make_client: MakeClient, add_reviews: AddReviews) -> None:
    add_reviews(db, ActionKind.INTERNAL_NOTE, 1, 0)
    _wrong_with_reason(db, HOSTILE)
    html = make_client(db).get("/metrics").text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    assert HOSTILE not in html


def test_note_column(db: Path, make_client: MakeClient, add_reviews: AddReviews) -> None:
    add_reviews(db, ActionKind.INTERNAL_NOTE, 40, 1)
    add_reviews(db, ActionKind.SLACK_MESSAGE, 3, 3)
    html = make_client(db).get("/metrics").text
    notes = dict(
        re.findall(r"<tr>\s*<td>([^<]+)</td>\s*<td class=\"mono\">.*?</td>\s*<td>(.*?)</td>", html)
    )
    text = {k: re.sub(r"<[^>]+>", "", v) for k, v in notes.items()}
    assert text["Internal note"] == "Clears the bar"
    assert text["Slack message"] == "Below the bar"
    assert text["Draft PR"] == ""  # no reviews: the evidence column says so


def test_auto_below_bar_is_flagged(
    db: Path, make_client: MakeClient, add_reviews: AddReviews
) -> None:
    add_reviews(db, ActionKind.INTERNAL_NOTE, 3, 3)
    client = make_client(db)
    assert "At auto but below the bar" not in client.get("/metrics").text
    conn = connect(db)
    try:
        SettingsStore(conn).set_autonomy(ActionKind.INTERNAL_NOTE, Mode.AUTO, actor="test")
    finally:
        conn.close()
    assert "At auto but below the bar" in client.get("/metrics").text
