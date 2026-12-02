"""The tickets list and the per-ticket timeline."""

from __future__ import annotations

import html
import json
import re
import sqlite3
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from firstline.ui.db import connect
from firstline.ui.filters import usd
from firstline.ui.queries.timeline import find_ticket, ticket_list, timeline

from .conftest import MakeClient

Csrf = Callable[[TestClient], str]


def text_of(html: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html))


def test_ticket_list_on_replay_db(db: Path, make_client: MakeClient) -> None:
    conn = connect(db)
    try:
        rows = ticket_list(conn)
        keys = {r["key"] for r in conn.execute("SELECT DISTINCT key FROM jobs")}
    finally:
        conn.close()
    assert {r.key for r in rows} == keys
    assert len(rows) == len(keys) >= 10
    assert any(r.title for r in rows)
    assert any(r.cost_usd > Decimal(0) for r in rows)
    page = make_client(db).get("/tickets")
    assert page.status_code == 200
    assert "/tickets/fake/SUP-1" in page.text
    assert "Showing" not in page.text


def test_timeline_for_support_ticket(db: Path, make_client: MakeClient) -> None:
    conn = connect(db)
    try:
        found = find_ticket(conn, "sup-1")
        assert found is not None
        source, key = found
        tl = timeline(conn, source, key)
    finally:
        conn.close()
    assert (source, key) == ("fake", "SUP-1")
    assert tl is not None
    assert len(tl.revisions) == 1
    rev = tl.revisions[0]
    lanes = [r.lane for r in rev.runs]
    assert "triage" in lanes and "assist" in lanes
    triage = next(r for r in rev.runs if r.lane == "triage")
    assert triage.output is not None and triage.output["route"] == "support"
    assistant = next(r for r in rev.runs if r.lane == "assist")
    note = next(a for a in assistant.actions if a.kind == "internal_note")
    assert note.outcome == "shadowed"
    tags = {item.prompt_tag for run in rev.runs for item in run.ledger}
    assert {"triage@1", "assist@1"} <= tags
    assert tl.cost_usd > Decimal(0)

    page = make_client(db).get("/tickets/fake/SUP-1")
    assert page.status_code == 200
    text = text_of(page.text)
    assert "Shadow: computed, nothing written." in text
    assert "Next steps" in text
    assert "Triage" in text and "Assist" in text and "Received" in text and "Redacted" in text
    assert "triage@1" in text


def test_timeline_shows_reviews(db: Path, make_client: MakeClient, csrf: Csrf) -> None:
    client = make_client(db)
    conn = connect(db)
    try:
        row = conn.execute(
            "SELECT id FROM outbox WHERE key = 'SUP-1' AND kind = 'internal_note'"
        ).fetchone()
    finally:
        conn.close()
    token = csrf(client)
    posted = client.post(
        "/reviews",
        data={
            "outbox_id": str(row["id"]),
            "label": "useful",
            "reason": "clear next steps",
            "csrf": token,
        },
        headers={"Accept": "application/json"},
    )
    assert posted.status_code == 200
    text = text_of(client.get("/tickets/fake/SUP-1").text)
    assert "useful" in text and "sam" in text and "clear next steps" in text


def test_timeline_red_team_refused(db: Path, make_client: MakeClient) -> None:
    conn = connect(db)
    try:
        refused = conn.execute(
            "SELECT source, key FROM outbox WHERE outcome = 'refused_scrub' LIMIT 1"
        ).fetchone()
    finally:
        conn.close()
    assert refused is not None
    page = make_client(db).get(f"/tickets/{refused['source']}/{refused['key']}")
    assert page.status_code == 200
    assert "Refused by the output scrub." in text_of(page.text)


def test_find_redirects_and_404(db: Path, make_client: MakeClient) -> None:
    client = make_client(db)
    found = client.get("/tickets/find?key=sup-1", follow_redirects=False)
    assert found.status_code == 303
    assert found.headers["location"] == "/tickets/fake/SUP-1"
    missing = client.get("/tickets/find?key=NOPE-9")
    assert missing.status_code == 404
    assert "No ticket NOPE-9 in this database." in text_of(missing.text)


def test_unknown_ticket_404(db: Path, make_client: MakeClient) -> None:
    assert make_client(db).get("/tickets/fake/NOPE-1").status_code == 404


def test_tickets_empty_db(empty_db: Path, make_client: MakeClient) -> None:
    page = make_client(empty_db).get("/tickets")
    assert page.status_code == 200
    assert "No tickets yet." in page.text
    assert "Tickets appear here after the engine" in page.text


def test_refused_scrub_payload_without_proposal(db: Path, make_client: MakeClient) -> None:
    conn = connect(db)
    try:
        conn.execute(
            'UPDATE outbox SET payload_json = \'{"violations": ["secret"]}\','
            " outcome = 'refused_scrub', mode = NULL"
            " WHERE key = 'SUP-1' AND kind = 'internal_note'"
        )
    finally:
        conn.close()
    page = make_client(db).get("/tickets/fake/SUP-1")
    assert page.status_code == 200
    assert "Refused by the output scrub." in text_of(page.text)


def seed_job(
    conn: sqlite3.Connection, key: str, revision: str, at: str, *, title: str = "Plain title"
) -> int:
    cur = conn.execute(
        "INSERT INTO jobs (source, key, revision, state, attempts, created_at)"
        " VALUES ('fake', ?, ?, 'done', 1, ?)",
        (key, revision, at),
    )
    assert cur.lastrowid is not None
    conn.execute(
        "INSERT INTO case_snapshots (source, key, revision, title, excerpt, created_at)"
        " VALUES ('fake', ?, ?, ?, 'plain excerpt', ?)",
        (key, revision, title, at),
    )
    return cur.lastrowid


def seed_run(
    conn: sqlite3.Connection,
    job_id: int,
    run_id: str,
    lane: str,
    at: str,
    output: dict[str, object],
) -> None:
    conn.execute(
        "INSERT INTO runs (run_id, job_id, lane, status, output_json, started_at, finished_at)"
        " VALUES (?, ?, ?, 'done', ?, ?, ?)",
        (run_id, job_id, lane, json.dumps(output), at, at),
    )


def seed_ledger(
    conn: sqlite3.Connection, run_id: str, status: str, est: str, actual: str | None
) -> None:
    conn.execute(
        "INSERT INTO ledger (run_id, model, prompt_tag, status, est_usd, actual_usd,"
        " input_tokens, output_tokens, created_at)"
        " VALUES (?, 'm', 'triage@1', ?, ?, ?, 10, 5, '2026-01-01T00:00:00Z')",
        (run_id, status, est, actual),
    )


HOSTILE = "<script>alert(1)</script>"
ESCAPED = "&lt;script&gt;alert(1)&lt;/script&gt;"


def test_hostile_text_is_escaped_everywhere(db: Path, make_client: MakeClient) -> None:
    conn = connect(db)
    try:
        job = seed_job(conn, "EVIL-1", "1", "2026-01-01T00:00:00Z", title=HOSTILE)
        conn.execute(
            "UPDATE case_snapshots SET excerpt = ? WHERE key = 'EVIL-1'", (f"excerpt {HOSTILE}",)
        )
        seed_run(
            conn,
            job,
            "evil-triage",
            "triage",
            "2026-01-01T00:00:01Z",
            {"output": {"route": "support", "rationale": f"why {HOSTILE}", "labels": [HOSTILE]}},
        )
        seed_run(conn, job, "evil-assist", "assist", "2026-01-01T00:00:02Z", {})
        note = {"note": {"title": "t", "sections": [{"heading": "Next steps", "lines": [HOSTILE]}]}}
        cur = conn.execute(
            "INSERT INTO outbox (run_id, kind, source, key, mode, outcome, payload_json,"
            " created_at, updated_at) VALUES ('evil-assist', 'internal_note', 'fake', 'EVIL-1',"
            " 'shadow', 'shadowed', ?, '2026-01-01T00:00:03Z', '2026-01-01T00:00:03Z')",
            (json.dumps(note),),
        )
        conn.execute(
            "INSERT INTO reviews (outbox_id, kind, label, reason, reviewer, created_at)"
            " VALUES (?, 'internal_note', 'wrong', ?, 'sam', '2026-01-01T00:00:04Z')",
            (cur.lastrowid, f"reason {HOSTILE}"),
        )
    finally:
        conn.close()
    client = make_client(db)
    for url in ("/tickets", "/tickets/fake/EVIL-1"):
        page = client.get(url).text
        assert "<script>alert(1)" not in page
        assert ESCAPED in page
    detail = client.get("/tickets/fake/EVIL-1").text
    for needle in ("excerpt ", "why ", "reason "):
        assert f"{needle}{ESCAPED}" in detail
    assert f'<dd class="mono">{ESCAPED}</dd>' in detail  # label
    assert f"<p>{ESCAPED}</p>" in detail  # note line
    missing = client.get("/tickets/find", params={"key": HOSTILE})
    assert missing.status_code == 404
    assert "<script>alert(1)" not in missing.text
    assert ESCAPED in missing.text


def test_ticket_list_cap_on_page(
    db: Path, make_client: MakeClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = connect(db)
    try:
        total = len(ticket_list(conn))
        assert len(ticket_list(conn, limit=3)) == 3
    finally:
        conn.close()
    monkeypatch.setattr("firstline.ui.server.TICKET_LIMIT", 3)
    assert f"Showing 3 of {total}" in text_of(make_client(db).get("/tickets").text)


def test_multi_revision_timeline(db: Path, make_client: MakeClient) -> None:
    conn = connect(db)
    try:
        second = seed_job(conn, "MULTI-1", "rev-b", "2026-02-02T00:00:00Z", title="Second title")
        first = seed_job(conn, "MULTI-1", "rev-a", "2026-02-01T00:00:00Z", title="First title")
        seed_run(
            conn, first, "m-a", "triage", "2026-02-01T00:00:01Z", {"output": {"rationale": "alpha"}}
        )
        seed_run(
            conn, second, "m-b", "triage", "2026-02-02T00:00:01Z", {"output": {"rationale": "beta"}}
        )
        tl = timeline(conn, "fake", "MULTI-1")
    finally:
        conn.close()
    assert tl is not None
    assert [r.revision for r in tl.revisions] == ["rev-a", "rev-b"]
    assert [[run.run_id for run in r.runs] for r in tl.revisions] == [["m-a"], ["m-b"]]
    assert tl.title == "Second title"
    page = make_client(db).get("/tickets/fake/MULTI-1").text
    assert page.index("rev-a") < page.index("alpha") < page.index("rev-b") < page.index("beta")
    assert "First title" in page and "Second title" in page


def test_triage_and_investigate_on_one_revision(db: Path, make_client: MakeClient) -> None:
    # jobs is unique per (source, key, revision, stage): the investigate job shares the triage
    # job's revision, so the ticket has one revision with two stages, not two revisions.
    conn = connect(db)
    try:
        triage = seed_job(conn, "STAGE-1", "rev-1", "2026-04-01T00:00:00Z", title="Checkout 500")
        cur = conn.execute(
            "INSERT INTO jobs (source, key, revision, stage, state, attempts, created_at)"
            " VALUES ('fake', 'STAGE-1', 'rev-1', 'investigate', 'leased', 2,"
            " '2026-04-01T00:00:05Z')"
        )
        assert cur.lastrowid is not None
        investigate = cur.lastrowid
        bug = {"output": {"route": "bug"}}
        seed_run(conn, triage, "st-triage", "triage", "2026-04-01T00:00:01Z", bug)
        seed_run(conn, triage, "st-assist", "assist", "2026-04-01T00:00:02Z", {})
        seed_run(conn, investigate, "st-engine", "engine", "2026-04-01T00:00:06Z", {})
        seed_run(conn, investigate, "st-inv", "investigate", "2026-04-01T00:00:07Z", {})
        tl = timeline(conn, "fake", "STAGE-1")
        [row] = [r for r in ticket_list(conn) if r.key == "STAGE-1"]
    finally:
        conn.close()
    assert row.revisions == 1
    assert row.runs == 4
    assert tl is not None
    [rev] = tl.revisions
    assert rev.revision == "rev-1"
    assert rev.received_at == "2026-04-01T00:00:00Z"
    assert [(j.stage, j.state, j.attempts) for j in rev.jobs] == [
        ("triage", "done", 1),
        ("investigate", "leased", 2),
    ]
    assert [(r.run_id, r.stage) for r in rev.runs] == [
        ("st-triage", "triage"),
        ("st-assist", "triage"),
        ("st-engine", "investigate"),
        ("st-inv", "investigate"),
    ]
    page = text_of(make_client(db).get("/tickets/fake/STAGE-1").text)
    assert "revisions" not in page  # one revision block, so no per-revision headings
    assert page.count("Received") == 1
    assert "revision rev-1 · triage done · investigate leased · 2 attempts" in page
    assert "Assist · triage stage" in page
    assert "Engine · investigate stage" in page
    assert "Investigate ·" not in page  # a run named after its own stage needs no label


def test_cost_rule(db: Path, make_client: MakeClient) -> None:
    conn = connect(db)
    try:
        job = seed_job(conn, "COST-1", "1", "2026-03-01T00:00:00Z")
        seed_run(conn, job, "c-1", "triage", "2026-03-01T00:00:01Z", {"output": {}})
        seed_ledger(conn, "c-1", "settled", "0.50", "0.30")
        seed_ledger(conn, "c-1", "reserved", "0.20", None)
        seed_ledger(conn, "c-1", "released", "0.90", None)
        tl = timeline(conn, "fake", "COST-1")
        row = next(r for r in ticket_list(conn) if r.key == "COST-1")
    finally:
        conn.close()
    assert tl is not None
    assert tl.revisions[0].runs[0].cost_usd == Decimal("0.50")
    assert [i.spend_usd for i in tl.revisions[0].runs[0].ledger] == [
        Decimal("0.30"),
        Decimal("0.20"),
        Decimal(0),
    ]
    assert tl.cost_usd == Decimal("0.50")
    assert tl.calls == 2  # the released reservation was never a call
    assert row.cost_usd == Decimal("0.50")
    raw = make_client(db).get("/tickets/fake/COST-1").text
    assert raw.count('datetime="2026-01-01T00:00:00') == 3  # a time on every ledger row
    page = text_of(raw)
    assert "$0.50" in page
    assert "total $0.5000 · 2 calls" in page
    assert "2026-03" not in page  # times render as <time> tags, not raw dates


def _revision(db: Path, key: str) -> str:
    conn = connect(db)
    try:
        row = conn.execute("SELECT revision FROM jobs WHERE key = ?", (key,)).fetchone()
    finally:
        conn.close()
    return str(row["revision"])


def test_timeline_head(db: Path, make_client: MakeClient) -> None:
    full = _revision(db, "SUP-1")
    assert len(full) > 12
    short = f"{full[:6]}…{full[-4:]}"
    conn = connect(db)
    try:
        tl = timeline(conn, "fake", "SUP-1")
    finally:
        conn.close()
    assert tl is not None and tl.title
    raw = make_client(db).get("/tickets/fake/SUP-1").text
    text = html.unescape(text_of(raw))
    # The revision is shortened (never uppercased); the full hash only in its title.
    assert full not in text and full.upper() not in text
    assert f'title="{full}">{short}</span>' in raw
    assert f"SUP-1 · fake · revision {short} · done" in text
    # The title is the heading; route and priority, total and calls sit under it.
    assert f'<h1 class="view-title">{html.escape(tl.title)}</h1>' in raw
    assert tl.triage is not None
    assert f"{tl.triage['route']} · {tl.triage['priority']}" in text
    calls = f"{tl.calls} call{'' if tl.calls == 1 else 's'}"
    assert f"total {usd(tl.cost_usd, places=4)} · {calls}" in text
    ledger = [row for r in tl.revisions for run in r.runs for row in run.ledger]
    assert tl.calls == sum(1 for row in ledger if row.status != "released") > 0
    # Breadcrumb: Tickets / SUP-1, with Tickets linking to the list.
    top = re.search(r'<header class="topbar">.*?</header>', raw, re.S)
    assert top is not None
    assert '<a class="topbar-crumb" href="/tickets">Tickets</a>' in top.group(0)
    assert "SUP-1" in text_of(top.group(0))


def test_proposal_text_shown_once(db: Path, make_client: MakeClient) -> None:
    conn = connect(db)
    try:
        timelines = [timeline(conn, row.source, row.key) for row in ticket_list(conn)]
    finally:
        conn.close()
    client = make_client(db)
    checked = {"slack_message": 0, "internal_note": 0}
    for tl in timelines:
        assert tl is not None
        text = html.unescape(text_of(client.get(f"/tickets/{tl.source}/{tl.key}").text))
        for rev in tl.revisions:
            for run in rev.runs:
                for action in run.actions:
                    view = action.proposal
                    if action.kind not in checked or view.headline in ("", action.kind):
                        continue  # a refused payload is shown as its items, not a headline
                    # Slack text and a note's Summary line appear once, not as a headline
                    # and then again in the body.
                    assert text.count(view.headline) == 1, (tl.key, action.kind)
                    checked[action.kind] += 1
    assert checked["slack_message"] > 0 and checked["internal_note"] > 0


def test_costs_share_one_column(db: Path, make_client: MakeClient) -> None:
    conn = connect(db)
    try:
        tl = timeline(conn, "fake", "SUP-1")
    finally:
        conn.close()
    assert tl is not None
    raw = make_client(db).get("/tickets/fake/SUP-1").text
    costs = re.findall(r'<span class="tl-cost mono">(\$[\d,.]+)</span>', raw)
    runs = [run for rev in tl.revisions for run in rev.runs if run.ledger]
    rows = [item for run in runs for item in run.ledger]
    assert len(costs) == len(runs) + len(rows) > 0
    assert all(re.fullmatch(r"\$\d+\.\d{4}", cost) for cost in costs), costs
    assert "tl-ledger-cost" not in raw


def test_tickets_cost_column_uniform(db: Path, make_client: MakeClient) -> None:
    raw = make_client(db).get("/tickets").text
    table = re.search(r'<table class="table tickets">.*?</table>', raw, re.S)
    assert table is not None
    amounts = re.findall(r"\$[\d,]+\.\d+", table.group(0))
    assert amounts
    assert all(re.fullmatch(r"\$[\d,]+\.\d{4}", amount) for amount in amounts), amounts
