"""The Review Inbox page and `POST /reviews`."""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

from starlette.testclient import TestClient

from firstline.store.db import iso
from firstline.store.settings import SettingsStore
from firstline.ui.db import connect

from .conftest import MakeClient

Csrf = Callable[[TestClient], str]
JSON = {"Accept": "application/json"}
UI = Path(__file__).resolve().parents[2] / "packages" / "firstline" / "src" / "firstline" / "ui"


def text_of(html: str) -> str:
    """The page's visible text, whitespace collapsed (tags dropped)."""
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html))


def hud(html: str) -> str:
    found = re.search(r'<p class="hud-count[^"]*"[^>]*>(.*?)</p>', html, re.S)
    assert found, "no HUD counter"
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", found.group(1))).strip()


def pending(db: Path) -> list[tuple[int, str]]:
    conn = connect(db)
    try:
        rows = conn.execute(
            "SELECT o.id, o.key FROM outbox o WHERE o.outcome IN ('shadowed', 'suggested')"
            " AND NOT EXISTS (SELECT 1 FROM reviews r WHERE r.outbox_id = o.id)"
            " ORDER BY o.created_at, o.id"
        ).fetchall()
        return [(int(r["id"]), str(r["key"])) for r in rows]
    finally:
        conn.close()


def label(
    client: TestClient, token: str, outbox_id: int, value: str, **extra: str
) -> dict[str, object]:
    res = client.post(
        "/reviews",
        data={"outbox_id": str(outbox_id), "label": value, "csrf": token, **extra},
        headers=JSON,
    )
    assert res.status_code == 200, res.text
    body: dict[str, object] = res.json()
    return body


def test_inbox_lists_pending_and_hud(make_client: MakeClient, db: Path) -> None:
    rows = pending(db)
    res = make_client(db).get("/inbox")
    assert res.status_code == 200
    html = res.text
    assert '<h1 class="view-title">Review Inbox</h1>' in html
    assert "data-inbox" in html
    for outbox_id, key in rows:
        assert html.count(f'data-outbox-id="{outbox_id}"') == 2, outbox_id  # row and detail
        assert key in html
    assert hud(html) == f"0 / {len(rows)} · 0:00"
    for key in ["1", "2", "E", "S", "F", "J", "K"]:
        assert f'<kbd class="key">{key}</kbd>' in html, key
    for copy in [
        "Mark useful",
        "Mark wrong",
        "Reason",
        "Skip",
        "Focus",
        "Ticket (redacted)",
        "As it would be written",
        "Similar tickets",
        "Cost",
        "SHADOW · not written",
    ]:
        assert copy in html, copy
    assert "Showing" not in html  # every pending item fits
    assert "<script>" not in html
    # Only the first proposal's detail is visible before the script runs.
    first = rows[0][0]
    assert re.search(rf'<article class="detail[^"]*" data-outbox-id="{first}"(?![^>]*hidden)', html)
    second = rows[1][0]
    assert re.search(rf'<article class="detail[^"]*" data-outbox-id="{second}"[^>]*hidden', html)


def test_mark_useful_json(make_client: MakeClient, db: Path, csrf: Csrf) -> None:
    rows = pending(db)
    client = make_client(db)
    token = csrf(client)
    target = rows[0][0]
    body = label(client, token, target, "useful")
    assert body["ok"] is True
    assert body["pending"] == len(rows) - 1
    session = body["session"]
    assert isinstance(session, dict)
    assert session["reviewed"] == 1 and session["useful"] == 1
    assert isinstance(session["started_at"], str) and session["started_at"]
    assert session["receipt"] is None

    html = client.get("/inbox").text
    assert f'data-outbox-id="{target}"' not in html
    assert hud(html).startswith(f"1 / {len(rows)} · ")

    conn = connect(db)
    try:
        review = conn.execute("SELECT * FROM reviews WHERE outbox_id=?", (target,)).fetchone()
        assert review["label"] == "useful"
        assert review["reviewer"] == "sam"
        assert review["reason"] is None
        audit = conn.execute(
            "SELECT actor, detail_json FROM audit WHERE event='review.label'"
        ).fetchall()
        assert [a["actor"] for a in audit] == ["ui:sam"]
        assert json.loads(audit[0]["detail_json"])["outbox_id"] == target
    finally:
        conn.close()


def test_mark_wrong_with_reason_html_redirects(
    make_client: MakeClient, db: Path, csrf: Csrf
) -> None:
    target = pending(db)[1][0]
    client = make_client(db)
    res = client.post(
        "/reviews",
        data={
            "outbox_id": str(target),
            "label": "wrong",
            "reason": "  Wrong route: this is billing.  ",
            "csrf": csrf(client),
        },
        follow_redirects=False,
    )
    assert res.status_code == 303
    assert res.headers["location"] == "/inbox"
    conn = connect(db)
    try:
        review = conn.execute("SELECT * FROM reviews WHERE outbox_id=?", (target,)).fetchone()
        assert review["label"] == "wrong"
        assert review["reason"] == "Wrong route: this is billing."
    finally:
        conn.close()


def test_bad_label_and_missing_item_409(make_client: MakeClient, db: Path, csrf: Csrf) -> None:
    client = make_client(db)
    token = csrf(client)
    target = pending(db)[0][0]
    conn = connect(db)
    cur = conn.execute(
        "INSERT INTO outbox (run_id, kind, source, key, mode, outcome, payload_json, created_at,"
        " updated_at) VALUES ('r-x', 'internal_note', 'fake', 'SUP-99', '', 'refused_scrub',"
        " '{}', '2026-12-02T08:00:00.000000Z', '2026-12-02T08:00:00.000000Z')"
    )
    refused_row = int(cur.lastrowid or 0)
    conn.close()

    bad = client.post(
        "/reviews",
        data={"outbox_id": str(target), "label": "meh", "csrf": token},
        headers=JSON,
    )
    assert bad.status_code == 409
    assert bad.json()["ok"] is False
    assert "label" in bad.json()["error"]

    missing = client.post(
        "/reviews", data={"outbox_id": "999999", "label": "useful", "csrf": token}, headers=JSON
    )
    assert missing.status_code == 409
    assert missing.json() == {"ok": False, "error": "That proposal no longer exists."}

    not_reviewable = client.post(
        "/reviews",
        data={"outbox_id": str(refused_row), "label": "useful", "csrf": token},
        headers=JSON,
    )
    assert not_reviewable.status_code == 409
    assert not_reviewable.json()["ok"] is False

    page = client.post(
        "/reviews",
        data={"outbox_id": str(target), "label": "meh", "csrf": token},
        follow_redirects=False,
    )
    assert page.status_code == 409
    assert page.headers["content-type"].startswith("text/html")
    assert 'class="banner banner-wrong' in page.text
    assert "label must be one of" in page.text
    assert '<h1 class="view-title">Review Inbox</h1>' in page.text
    assert f'data-outbox-id="{target}"' in page.text  # the queue is still there

    for bad_id in ["abc", "", "0", "-3", str(2**70)]:
        malformed = client.post(
            "/reviews", data={"outbox_id": bad_id, "label": "useful", "csrf": token}, headers=JSON
        )
        assert malformed.status_code == 400, bad_id
        assert malformed.json() == {"ok": False, "error": "Pick a proposal to label."}

    no_csrf = client.post(
        "/reviews", data={"outbox_id": str(target), "label": "useful"}, headers=JSON
    )
    assert no_csrf.status_code == 403

    conn = connect(db)
    try:
        assert conn.execute("SELECT COUNT(*) FROM reviews").fetchone()[0] == 0
    finally:
        conn.close()


def test_receipt_when_cleared(make_client: MakeClient, db: Path, csrf: Csrf) -> None:
    rows = pending(db)
    client = make_client(db)
    token = csrf(client)
    body: dict[str, object] = {}
    for index, (outbox_id, _) in enumerate(rows):
        body = label(client, token, outbox_id, "wrong" if index < 2 else "useful")
    assert body["pending"] == 0
    session = body["session"]
    assert isinstance(session, dict)
    receipt = session["receipt"]
    n = len(rows)
    assert isinstance(receipt, str)
    assert re.fullmatch(rf"Cleared {n} in \d+:\d\d · \d+% useful · \$\d+\.\d+ spent", receipt)
    assert session["reviewed"] == n and session["useful"] == n - 2
    assert isinstance(session["duration"], str)

    html = client.get("/inbox").text
    assert f"Cleared {n} in" in html
    assert receipt in html
    assert "Copy for Slack" in html
    assert '<kbd class="key">C</kbd>' in html
    assert "data-outbox-id" not in html
    assert "Nothing to review." not in html
    assert "data-hud" not in html  # the receipt stands alone: no HUD over it


def test_stale_session_shows_empty_state(make_client: MakeClient, db: Path, csrf: Csrf) -> None:
    moment = [datetime(2026, 12, 2, 9, 0, tzinfo=UTC)]
    client = make_client(db, clock=lambda: moment[0])
    token = csrf(client)
    for outbox_id, _ in pending(db):
        label(client, token, outbox_id, "useful")
    assert "Copy for Slack" in client.get("/inbox").text
    moment[0] += timedelta(minutes=16)
    html = client.get("/inbox").text
    assert "Copy for Slack" not in html
    assert "Nothing to review." in html


def test_hud_resumes_current_session(make_client: MakeClient, db: Path, csrf: Csrf) -> None:
    moment = [datetime(2026, 12, 2, 9, 0, tzinfo=UTC)]
    client = make_client(db, clock=lambda: moment[0])
    token = csrf(client)
    rows = pending(db)
    label(client, token, rows[0][0], "useful")
    moment[0] += timedelta(seconds=75)
    label(client, token, rows[1][0], "useful")
    moment[0] += timedelta(seconds=20)
    html = client.get("/inbox").text
    assert hud(html) == f"2 / {len(rows)} · 1:35"
    assert f'data-started-at="{iso(datetime(2026, 12, 2, 9, 0, tzinfo=UTC))}"' in html


def test_pace_line_from_previous_session(make_client: MakeClient, db: Path, csrf: Csrf) -> None:
    moment = [datetime(2026, 12, 2, 9, 0, tzinfo=UTC)]
    client = make_client(db, clock=lambda: moment[0])
    token = csrf(client)
    rows = pending(db)
    assert "data-pace-line" not in client.get("/inbox").text
    for outbox_id, _ in rows[:3]:
        label(client, token, outbox_id, "useful")
        moment[0] += timedelta(seconds=8)
    moment[0] += timedelta(hours=1)
    html = client.get("/inbox").text
    assert "data-pace-line" in html
    assert 'data-pace="8.0"' in html
    assert "last run 0:08 a ticket" in text_of(html)


def seed_case(
    conn: sqlite3.Connection,
    key: str,
    *,
    title: str,
    excerpt: str,
    note_line: str,
    similar_title: str,
    slack_text: str,
) -> list[int]:
    """A complete reviewable case of its own: job, triage and assist runs, a snapshot, and a
    shadowed note, field suggestion and Slack message (no reliance on fixture data)."""
    at = "2026-12-02T06:00:00.000000Z"
    job = conn.execute(
        "INSERT INTO jobs (source, key, revision, state, created_at) VALUES"
        " ('fake', ?, 'rev-1', 'done', ?)",
        (key, at),
    ).lastrowid
    triage_out = {
        "outcomes": ["shadowed", "shadowed"],
        "output": {
            "route": "bug",
            "similar": [{"key": "SUP-1", "title": similar_title, "score": 0.5}],
        },
    }
    for run_id, lane, output in [
        (f"{key}-triage", "triage", triage_out),
        (f"{key}-assist", "assist", {"outcomes": ["shadowed"], "output": {}}),
    ]:
        conn.execute(
            "INSERT INTO runs (run_id, job_id, lane, status, output_json, started_at, finished_at)"
            " VALUES (?, ?, ?, 'done', ?, ?, ?)",
            (run_id, job, lane, json.dumps(output), at, at),
        )
    conn.execute(
        "INSERT INTO case_snapshots (source, key, revision, title, excerpt, withheld, created_at)"
        " VALUES ('fake', ?, 'rev-1', ?, ?, NULL, ?)",
        (key, title, excerpt, at),
    )
    note = {
        "run_id": f"{key}-assist",
        "title": "Firstline: support assist",
        "sections": [{"heading": "Summary", "lines": [note_line]}],
    }
    proposals = [
        (f"{key}-assist", "internal_note", {"note": note}),
        (
            f"{key}-triage",
            "field_suggestion",
            {"payload": {"route": "bug", "priority": "p2", "labels": note_line}},
        ),
        (f"{key}-triage", "slack_message", {"slack": {"text": slack_text, "link": None}}),
    ]
    ids: list[int] = []
    for run_id, kind, body in proposals:
        payload = {
            "kind": kind,
            "run_id": run_id,
            "source": "fake",
            "key": key,
            "revision": "rev-1",
            "note": None,
            "slack": None,
            "payload": {},
        } | body
        cur = conn.execute(
            "INSERT INTO outbox (run_id, kind, source, key, mode, outcome, payload_json,"
            " created_at, updated_at) VALUES (?, ?, 'fake', ?, 'shadow', 'shadowed', ?, ?, ?)",
            (run_id, kind, key, json.dumps(payload), at, at),
        )
        ids.append(int(cur.lastrowid or 0))
    return ids


def test_hostile_text_is_escaped(make_client: MakeClient, db: Path) -> None:
    conn = connect(db)
    try:
        seeded = seed_case(
            conn,
            "EVIL-1",
            title="<script>alert(1)</script>",
            excerpt='Body "><img src=x onerror=alert(2)>',
            note_line="<img src=x onerror=alert(1)>",
            similar_title="<script>alert(3)</script>",
            slack_text="<script>alert(4)</script>",
        )
    finally:
        conn.close()
    html = make_client(db).get("/inbox").text
    for outbox_id in seeded:  # note, fields and Slack: each a queue row and a detail
        assert html.count(f'data-outbox-id="{outbox_id}"') == 2
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html  # snapshot title
    assert "&lt;img src=x onerror=alert(2)&gt;" in html  # excerpt
    assert "&lt;img src=x onerror=alert(1)&gt;" in html  # note line and labels
    assert "&lt;script&gt;alert(3)&lt;/script&gt;" in html  # similar ticket title
    assert "&lt;script&gt;alert(4)&lt;/script&gt;" in html  # Slack text
    assert "<script>alert" not in html
    assert "<img src=x" not in html


def test_killed_inbox_uses_shadow_look(make_client: MakeClient, db: Path) -> None:
    conn = connect(db)
    try:
        SettingsStore(conn).set_kill_switch(True, actor="ui:maya")
        conn.execute(
            "UPDATE outbox SET mode='suggest', outcome='suggested' WHERE id = (SELECT MIN(id)"
            " FROM outbox WHERE kind='field_suggestion')"
        )
    finally:
        conn.close()
    html = make_client(db).get("/inbox").text
    assert '<body class="killed"' in html
    assert "Kill switch on: nothing is being written." in html
    assert "SUGGEST · needs you" in html  # the label stays; body.killed draws it as shadow
    css = re.sub(
        r"/\*.*?\*/", "", (UI / "static" / "app.css").read_text(encoding="utf-8"), flags=re.S
    )
    assert re.search(r"body\.killed \.stage-suggest[^{]*\{[^}]*dashed", css)
    assert re.search(r"body\.killed \.proposal[^{]*\{[^}]*dashed", css)

    open_db = connect(db)
    try:
        SettingsStore(open_db).set_kill_switch(False, actor="ui:maya")
    finally:
        open_db.close()
    assert "Kill switch on" not in make_client(db).get("/inbox").text


def test_empty_db_inbox(make_client: MakeClient, empty_db: Path) -> None:
    res = make_client(empty_db).get("/inbox")
    assert res.status_code == 200
    text = text_of(res.text)
    assert "Nothing to review." in text
    assert "Shadow and suggest proposals land here as the engine runs." in text
    assert "Copy for Slack" not in res.text
    assert "hud-count" not in res.text


def test_inbox_shows_first_100(make_client: MakeClient, empty_db: Path) -> None:
    conn = connect(empty_db)
    try:
        base = datetime(2026, 12, 2, 8, 0, tzinfo=UTC)
        for i in range(105):
            at = iso(base + timedelta(seconds=i))
            conn.execute(
                "INSERT INTO outbox (run_id, kind, source, key, mode, outcome, payload_json,"
                " created_at, updated_at) VALUES (?, 'slack_message', 'fake', ?, 'shadow',"
                " 'shadowed', ?, ?, ?)",
                (f"run-{i}", f"BULK-{i}", json.dumps({"slack": {"text": f"msg {i}"}}), at, at),
            )
    finally:
        conn.close()
    html = make_client(empty_db).get("/inbox").text
    assert "Showing 100 of 105" in text_of(html)
    assert html.count('<article class="detail') == 100
    assert 'data-pending="105"' in html
    assert hud(html) == "0 / 105 · 0:00"
    assert "BULK-99<" in html and "BULK-100<" not in html
    assert "No snapshot for this revision." in html
