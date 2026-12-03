"""Fix lane views: pending specs (A Approve, X Reject), built changes (redacted diff, test
runs, O Open draft PR in suggest) and the fix rows on the ticket timeline."""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient

from firstline.autonomy import ActionKind, Mode
from firstline.config import FirstlineConfig
from firstline.store.fixes import FixStatus, FixStore
from firstline.store.queue import JobQueue
from firstline.store.settings import SettingsStore
from firstline.ui.db import connect
from firstline.ui.queries.fixes import built_change, pending_specs

from .conftest import MakeClient, approver_config

SHARED = "shared-ui-token"
USERS = {"maya": "maya-ui-token-0001", "sam": "sam-ui-token-0002"}
JSON = {"Accept": "application/json"}
KEY = "FIX-1"
REV = "rev-fix-1"
REPO = "acme-api"
SPEC: dict[str, Any] = {
    "title": "Keep the retry counter across passes",
    "problem": "Webhook retries reset their counter on every pass, so they never stop.",
    "change": [
        {
            "path": "webhooks/retry.py",
            "action": "modify",
            "what": "Read the attempt counter from the stored state.",
        },
        {"path": "tests/test_retry_attempts.py", "action": "create", "what": "Cover the counter."},
    ],
    "tests": ["tests/test_retry_attempts.py"],
    "risks": ["Retries stop sooner than before."],
    "out_of_scope": [],
}
DIFF = (
    "--- a/webhooks/retry.py\n"
    "+++ b/webhooks/retry.py\n"
    "@@ -10,3 +10,3 @@\n"
    " def retry(state):\n"
    "-    attempts = 0\n"
    "+    attempts = state.attempts\n"
    "     return attempts\n"
    "--- /dev/null\n"
    "+++ b/tests/test_retry_attempts.py\n"
    "@@ -0,0 +1,2 @@\n"
    "+def test_counter():\n"
    "+    assert True\n"
)
RUNS = [
    {
        "exit_code": 1,
        "duration_s": 2.25,
        "timed_out": False,
        "stopped": False,
        "error": None,
        "passed": False,
        "output_tail": "1 failed in 2.25s",
    },
    {
        "exit_code": 0,
        "duration_s": 1.5,
        "timed_out": False,
        "stopped": False,
        "error": None,
        "passed": True,
        "output_tail": "3 passed in 1.50s",
    },
]
REPORT: dict[str, Any] = {
    "summary": "The counter now survives a pass.",
    "tests_added": ["tests/test_retry_attempts.py::test_counter"],
    "notes_for_reviewer": ["Check the stored state migration."],
}
PR_URL = "https://github.com/acme/acme-api/pull/7"


# -- seeding -----------------------------------------------------------------------------


def _at(minute: int) -> str:
    return f"2026-12-03T10:{minute:02d}:00.000000Z"


def _job(conn: sqlite3.Connection, stage: str, *, state: str = "done", rev: str = REV) -> int:
    conn.execute(
        "INSERT INTO jobs (source, key, revision, stage, state, created_at)"
        " VALUES ('fake', ?, ?, ?, ?, ?) ON CONFLICT(source, key, revision, stage) DO UPDATE"
        " SET state=excluded.state",
        (KEY, rev, stage, state, _at(0)),
    )
    row = conn.execute(
        "SELECT id FROM jobs WHERE key=? AND revision=? AND stage=?", (KEY, rev, stage)
    ).fetchone()
    return int(row["id"])


def _run(
    conn: sqlite3.Connection,
    run_id: str,
    stage: str,
    output: dict[str, Any],
    *,
    status: str = "done",
    minute: int = 1,
    cost: str | None = None,
) -> None:
    job_id = _job(conn, stage)
    conn.execute(
        "INSERT INTO runs (run_id, job_id, lane, status, output_json, started_at, finished_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (run_id, job_id, stage, status, json.dumps(output), _at(minute), _at(minute)),
    )
    if cost is not None:
        conn.execute(
            "INSERT INTO ledger (run_id, model, prompt_tag, status, est_usd, actual_usd,"
            " input_tokens, output_tokens, created_at) VALUES (?, 'claude-opus-5-5', ?,"
            " 'settled', ?, ?, 10, 20, ?)",
            (run_id, f"{stage}@1", cost, cost, _at(minute)),
        )


def _snapshot(conn: sqlite3.Connection, title: str = "Webhook retries never stop") -> None:
    conn.execute(
        "INSERT INTO case_snapshots (source, key, revision, title, excerpt, withheld, created_at)"
        " VALUES ('fake', ?, ?, ?, 'Retries loop forever for <CUSTOMER_1a2b3c>.', NULL, ?)",
        (KEY, REV, title, _at(0)),
    )


def seed_spec(
    db: Path,
    *,
    spec: dict[str, Any] | None = None,
    status: FixStatus = FixStatus.PENDING,
    reasons: tuple[str, ...] = (),
    run_status: str = "done",
) -> int:
    """A fix spec drafted by a `fix_spec` run (with its own cost), in `status`."""
    conn = connect(db)
    try:
        _snapshot(conn)
        _run(
            conn,
            "fix_spec-run-1",
            "fix_spec",
            {"spec_status": status.value},
            cost="0.42",
            status=run_status,
        )
        store = FixStore(conn, clock=lambda: _parse(_at(2)))
        return store.add(
            source="fake",
            key=KEY,
            revision=REV,
            run_id="fix_spec-run-1",
            repo=REPO,
            status=status,
            spec=SPEC if spec is None else spec,
            reasons=reasons,
        )
    finally:
        conn.close()


def _parse(text: str) -> datetime:
    return datetime.fromisoformat(text)


def _pr(stage: str = "fix_build", payload: dict[str, str] | None = None) -> dict[str, Any]:
    return {
        "kind": "draft_pr",
        "run_id": "fix_build-run-1",
        "source": "fake",
        "key": KEY,
        "revision": REV,
        "stage": stage,
        "note": None,
        "slack": None,
        "payload": payload or {},
        "pr": {
            "repo": REPO,
            "upstream": "acme/acme-api",
            "fork": "firstline-bot/acme-api",
            "base_branch": "main",
            "branch": "firstline/fix-1-abcd1234",
            "title": SPEC["title"],
            "body": "Opened by Firstline from an approved spec.",
            "change": {"repo": REPO, "base_commit": "c" * 40, "files": []},
            "marker": "firstline:run=fix_build-run-1",
        },
    }


def _outbox(
    conn: sqlite3.Connection,
    *,
    run_id: str,
    mode: str,
    outcome: str,
    stage: str = "fix_build",
    payload: dict[str, Any] | None = None,
    external_id: str | None = None,
    minute: int = 5,
) -> int:
    cur = conn.execute(
        "INSERT INTO outbox (run_id, kind, source, key, stage, mode, outcome, payload_json,"
        " external_id, created_at, updated_at)"
        " VALUES (?, 'draft_pr', 'fake', ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            run_id,
            KEY,
            stage,
            mode,
            outcome,
            json.dumps(payload if payload is not None else _pr(stage)),
            external_id,
            _at(minute),
            _at(minute),
        ),
    )
    assert cur.lastrowid is not None
    return cur.lastrowid


def seed_built(
    db: Path,
    *,
    mode: str = "suggest",
    outcome: str = "suggested",
    diff: object = None,
    runs: object = None,
    report: object = None,
) -> tuple[int, int]:
    """An approved spec, its build run (diff, test runs, report as stored) and the `draft_pr`
    row Writeback left; the spec is `built` and linked to that row. (spec id, outbox id)."""
    spec_id = seed_spec(db)
    conn = connect(db)
    try:
        store = FixStore(conn, clock=lambda: _parse(_at(3)))
        store.approve(spec_id, "maya", JobQueue(conn, clock=lambda: _parse(_at(3))))
        output = {
            "spec_id": spec_id,
            "spec_status": "built",
            "diff": {"output": DIFF} if diff is None else diff,
            "test_runs": {"output": RUNS} if runs is None else runs,
            "report": {"output": REPORT} if report is None else report,
            "outcomes": [outcome],
        }
        _run(conn, "fix_build-run-1", "fix_build", output, minute=4, cost="1.23")
        store.transition(spec_id, FixStatus.BUILDING, expect={FixStatus.APPROVED})
        store.transition(
            spec_id, FixStatus.BUILT, expect={FixStatus.BUILDING}, build_run_id="fix_build-run-1"
        )
        outbox_id = _outbox(conn, run_id="fix_build-run-1", mode=mode, outcome=outcome)
        assert store.set_outbox(spec_id, outbox_id)
        return spec_id, outbox_id
    finally:
        conn.close()


def set_mode(db: Path, mode: Mode) -> None:
    conn = connect(db)
    try:
        SettingsStore(conn).set_autonomy(ActionKind.DRAFT_PR, mode, actor="test")
    finally:
        conn.close()


def q(db: Path, sql: str, *args: object) -> list[sqlite3.Row]:
    conn = connect(db)
    try:
        return conn.execute(sql, args).fetchall()
    finally:
        conn.close()


# -- clients ------------------------------------------------------------------------------


def client_for(make_client: MakeClient, db: Path, cfg: FirstlineConfig, who: str) -> TestClient:
    """A logged-in client: `maya` (approver), `sam` (named, not an approver) or `shared`."""
    client = make_client(db, token=SHARED, users=USERS, cfg=approver_config(cfg, "maya"))
    client.get("/login")
    token = USERS.get(who, SHARED)
    res = client.post(
        "/login",
        data={"token": token, "name": "ana", "next": "/inbox", "csrf": client.cookies["fl_csrf"]},
        follow_redirects=False,
    )
    assert res.status_code == 303, res.text
    return client


def post(client: TestClient, path: str, **data: str) -> Any:
    return client.post(
        path,
        data={**data, "csrf": client.cookies["fl_csrf"]},
        headers=JSON,
        follow_redirects=False,
    )


def text_of(html: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html))


def article(html: str, item: str) -> str:
    """The detail article for one inbox item (`data-item="s3"` / `"o12"`)."""
    found = re.search(rf'<article [^>]*data-item="{item}".*?</article>', html, re.S)
    assert found, f"no article for {item}"
    return found.group(0)


# -- the inbox: pending specs -------------------------------------------------------------


def test_inbox_lists_pending_spec_with_keys_for_approver(
    empty_db: Path, make_client: MakeClient, cfg: FirstlineConfig
) -> None:
    spec_id = seed_spec(empty_db)
    html = client_for(make_client, empty_db, cfg, "maya").get("/inbox").text
    assert f'data-spec-id="{spec_id}"' in html
    detail = article(html, f"s{spec_id}")
    text = text_of(detail)
    assert SPEC["title"] in text
    assert SPEC["problem"] in text
    assert "webhooks/retry.py" in text and "Read the attempt counter" in text
    assert "tests/test_retry_attempts.py" in text
    assert "Retries stop sooner than before." in text
    assert "Webhook retries never stop" in html  # the redacted ticket title
    assert "$0.42" in text  # what drafting the spec cost
    assert f'action="/fixes/{spec_id}/approve"' in detail
    assert f'formaction="/fixes/{spec_id}/reject"' in detail
    approve = re.search(r"<button[^>]*value=\"approve\"[^>]*>.*?</button>", detail, re.S)
    reject = re.search(r"<button[^>]*value=\"reject\"[^>]*>.*?</button>", detail, re.S)
    assert approve and reject
    assert '<kbd class="key">A</kbd> Approve' in approve.group(0)
    assert '<kbd class="key">X</kbd> Reject' in reject.group(0)
    assert "disabled" not in approve.group(0) and "disabled" not in reject.group(0)
    assert "data-locked" not in detail


def test_pending_spec_listed_even_when_its_run_failed(empty_db: Path) -> None:
    # Submitting the Slack notice raised after the spec was stored: the run is FAILED, the
    # spec is still pending and reviewable.
    spec_id = seed_spec(empty_db, run_status="failed")
    conn = connect(empty_db)
    try:
        assert [s.spec_id for s in pending_specs(conn)] == [spec_id]
    finally:
        conn.close()


def test_specs_interleave_with_proposals_oldest_first(
    empty_db: Path, make_client: MakeClient, cfg: FirstlineConfig, add_draft_pr: Any
) -> None:
    older = add_draft_pr(empty_db)
    conn = connect(empty_db)
    conn.execute("UPDATE outbox SET created_at=? WHERE id=?", (_at(1), older))
    conn.close()
    spec_id = seed_spec(empty_db)  # drafted at 10:02
    conn = connect(empty_db)
    newer = conn.execute(
        "INSERT INTO outbox (run_id, kind, source, key, stage, mode, outcome, payload_json,"
        " created_at, updated_at) VALUES ('other', 'slack_message', 'fake', ?, 'fix_spec',"
        " 'shadow', 'shadowed', '{}', ?, ?)",
        (KEY, _at(9), _at(9)),
    ).lastrowid
    conn.close()
    html = client_for(make_client, empty_db, cfg, "maya").get("/inbox").text
    order = re.findall(r'<li class="q-row[^"]*" id="q-([os]\d+)"', html)
    assert order == [f"o{older}", f"s{spec_id}", f"o{newer}"]


def test_non_approver_sees_spec_read_only(
    empty_db: Path, make_client: MakeClient, cfg: FirstlineConfig
) -> None:
    spec_id = seed_spec(empty_db)
    for who in ("shared", "sam"):
        html = client_for(make_client, empty_db, cfg, who).get("/inbox").text
        detail = article(html, f"s{spec_id}")
        assert SPEC["title"] in detail
        for value in ("approve", "reject"):
            button = re.search(rf'<button[^>]*value="{value}"[^>]*>', detail)
            assert button and "disabled" in button.group(0), (who, value)
        assert "Only a named fix approver can do this." in text_of(detail)
    # Without named logins nobody can approve, and the page says so.
    local = make_client(empty_db, cfg=approver_config(cfg, "maya"))  # no login tokens at all
    detail = article(local.get("/inbox").text, f"s{spec_id}")
    assert "Nobody can approve fixes" in text_of(detail)


# -- approve and reject -------------------------------------------------------------------


def test_approve_route_enqueues_build(
    empty_db: Path, make_client: MakeClient, cfg: FirstlineConfig
) -> None:
    spec_id = seed_spec(empty_db)
    for who in ("shared", "sam"):
        res = post(client_for(make_client, empty_db, cfg, who), f"/fixes/{spec_id}/approve")
        assert res.status_code == 409
        assert res.json()["error"] == "Only a named fix approver can do this."
    assert q(empty_db, "SELECT status FROM fix_specs")[0]["status"] == "pending"
    maya = client_for(make_client, empty_db, cfg, "maya")
    res = post(maya, f"/fixes/{spec_id}/approve")
    assert res.status_code == 200, res.text
    assert res.json()["ok"] is True
    [spec] = q(empty_db, "SELECT status, decided_by FROM fix_specs")
    assert (spec["status"], spec["decided_by"]) == ("approved", "maya")
    jobs = q(empty_db, "SELECT revision, state FROM jobs WHERE stage='fix_build'")
    assert [(j["revision"], j["state"]) for j in jobs] == [(REV, "queued")]
    [audit] = q(empty_db, "SELECT actor, detail_json FROM audit WHERE event='fix.approved'")
    assert audit["actor"] == "ui:maya"
    assert json.loads(audit["detail_json"])["spec_id"] == spec_id
    assert f'data-spec-id="{spec_id}"' not in maya.get("/inbox").text


def test_reject_route(empty_db: Path, make_client: MakeClient, cfg: FirstlineConfig) -> None:
    spec_id = seed_spec(empty_db)
    sam = client_for(make_client, empty_db, cfg, "sam")
    assert post(sam, f"/fixes/{spec_id}/reject", reason="no").status_code == 409
    maya = client_for(make_client, empty_db, cfg, "maya")
    too_long = post(maya, f"/fixes/{spec_id}/reject", reason="x" * 501)
    assert too_long.status_code == 409
    res = maya.post(
        f"/fixes/{spec_id}/reject",
        data={"reason": "  Out of scope for this repo.  ", "csrf": maya.cookies["fl_csrf"]},
        follow_redirects=False,
    )
    assert res.status_code == 303 and res.headers["location"] == "/inbox"
    [spec] = q(empty_db, "SELECT status, decided_by, reason FROM fix_specs")
    assert tuple(spec) == ("rejected", "maya", "Out of scope for this repo.")
    assert q(empty_db, "SELECT COUNT(*) AS n FROM jobs WHERE stage='fix_build'")[0]["n"] == 0
    [audit] = q(empty_db, "SELECT actor FROM audit WHERE event='fix.rejected'")
    assert audit["actor"] == "ui:maya"


def test_approve_twice_conflict(
    empty_db: Path, make_client: MakeClient, cfg: FirstlineConfig
) -> None:
    spec_id = seed_spec(empty_db)
    maya = client_for(make_client, empty_db, cfg, "maya")
    assert post(maya, f"/fixes/{spec_id}/approve").status_code == 200
    again = post(maya, f"/fixes/{spec_id}/approve")
    assert again.status_code == 409
    assert "no longer pending" in again.json()["error"]
    assert post(maya, f"/fixes/{spec_id}/reject").status_code == 409
    page = maya.post(
        f"/fixes/{spec_id}/approve",
        data={"csrf": maya.cookies["fl_csrf"]},
        follow_redirects=False,
    )
    assert page.status_code == 409 and "no longer pending" in page.text  # the inbox, with why
    assert q(empty_db, "SELECT COUNT(*) AS n FROM jobs WHERE stage='fix_build'")[0]["n"] == 1
    assert post(maya, "/fixes/999999/approve").status_code == 409


def test_fix_posts_need_csrf(empty_db: Path, make_client: MakeClient, cfg: FirstlineConfig) -> None:
    spec_id = seed_spec(empty_db)
    set_mode(empty_db, Mode.SUGGEST)
    maya = client_for(make_client, empty_db, cfg, "maya")
    conn = connect(empty_db)
    outbox_id = _outbox(conn, run_id="r", mode="suggest", outcome="suggested")
    conn.close()
    paths = [
        f"/fixes/{spec_id}/approve",
        f"/fixes/{spec_id}/reject",
        f"/fixes/pr/{outbox_id}/open",
        f"/fixes/{spec_id}/withdraw",
    ]
    for path in paths:
        missing = maya.post(path, data={}, headers=JSON, follow_redirects=False)
        assert missing.status_code == 403, path
        wrong = maya.post(path, data={"csrf": "x" * 40}, headers=JSON, follow_redirects=False)
        assert wrong.status_code == 403, path
        header = maya.post(path, headers={**JSON, "X-CSRF-Token": "y" * 40})
        assert header.status_code == 403, path
    assert q(empty_db, "SELECT status FROM fix_specs")[0]["status"] == "pending"
    assert q(empty_db, "SELECT COUNT(*) AS n FROM fix_approvals")[0]["n"] == 0
    assert q(empty_db, "SELECT COUNT(*) AS n FROM audit WHERE event LIKE 'fix.%'")[0]["n"] == 0


# -- built changes ------------------------------------------------------------------------


def test_built_change_shows_diff_tests_and_report(
    empty_db: Path, make_client: MakeClient, cfg: FirstlineConfig
) -> None:
    spec_id, outbox_id = seed_built(empty_db, mode="shadow", outcome="shadowed")
    conn = connect(empty_db)
    try:
        change = built_change(conn, outbox_id)
    finally:
        conn.close()
    assert change is not None
    assert (change.spec_id, change.spec_title, change.status) == (spec_id, SPEC["title"], "built")
    assert change.diff_text == DIFF
    assert (change.files, change.added, change.removed) == (2, 3, 1)
    assert [r.passed for r in change.test_runs] == [False, True]
    assert change.report is not None and change.report.summary == REPORT["summary"]

    html = client_for(make_client, empty_db, cfg, "maya").get("/inbox").text
    detail = article(html, f"o{outbox_id}")
    assert re.search(
        r'<div class="diff-line diff-add"><span class="diff-gutter"[^>]*>\+</span>'
        r'<span class="diff-text">    attempts = state.attempts</span></div>',
        detail,
    )
    assert re.search(
        r'<div class="diff-line diff-del"><span class="diff-gutter"[^>]*>-</span>'
        r'<span class="diff-text">    attempts = 0</span></div>',
        detail,
    )
    assert "tests/test_retry_attempts.py" in detail
    text = text_of(detail)
    assert "failed · exit 1 · 2.25s" in text and "passed · exit 0 · 1.50s" in text
    assert "1 failed in 2.25s" in text
    assert REPORT["summary"] in text and "Check the stored state migration." in text
    assert "$1.23" in text
    # Shadow: labels only, no "Open draft PR".
    assert "Open draft PR" not in detail
    assert '<kbd class="key">1</kbd> Mark useful' in detail


def test_built_change_withheld_parts(
    empty_db: Path, make_client: MakeClient, cfg: FirstlineConfig
) -> None:
    withheld = {"withheld": "scrub", "violations": ["secret"]}
    _, outbox_id = seed_built(
        empty_db, mode="shadow", outcome="shadowed", diff=withheld, runs=withheld, report=withheld
    )
    html = client_for(make_client, empty_db, cfg, "maya").get("/inbox").text
    text = text_of(article(html, f"o{outbox_id}"))
    assert "Diff withheld by the output scrub (secret)." in text
    assert "Test runs withheld by the output scrub (secret)." in text
    assert "Report withheld by the output scrub (secret)." in text


def test_diff_rendered_escaped(
    empty_db: Path, make_client: MakeClient, cfg: FirstlineConfig
) -> None:
    hostile = (
        "--- a/web/page.html\n+++ b/web/page.html\n@@ -1,1 +1,1 @@\n"
        "-<p>old</p>\n+<script>alert(1)</script>\n"
    )
    runs = {"output": [{**RUNS[1], "output_tail": "<img src=x onerror=alert(2)>"}]}
    _, outbox_id = seed_built(
        empty_db, mode="shadow", outcome="shadowed", diff={"output": hostile}, runs=runs
    )
    html = client_for(make_client, empty_db, cfg, "maya").get("/inbox").text
    detail = article(html, f"o{outbox_id}")
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in detail
    assert "&lt;p&gt;old&lt;/p&gt;" in detail
    assert "&lt;img src=x onerror=alert(2)&gt;" in detail
    assert "<script>alert" not in html and "<img src=x" not in html


def test_open_draft_pr_only_in_suggest_and_for_approvers(
    empty_db: Path, make_client: MakeClient, cfg: FirstlineConfig
) -> None:
    spec_id, outbox_id = seed_built(empty_db)
    path = f"/fixes/pr/{outbox_id}/open"
    maya = client_for(make_client, empty_db, cfg, "maya")

    # draft_pr in shadow (the default): no control, and the route refuses.
    assert "Open draft PR" not in article(maya.get("/inbox").text, f"o{outbox_id}")
    res = post(maya, path)
    assert res.status_code == 409 and "suggest" in res.json()["error"]

    set_mode(empty_db, Mode.SUGGEST)
    detail = article(maya.get("/inbox").text, f"o{outbox_id}")
    button = re.search(r"<button[^>]*data-open-pr[^>]*>.*?</button>", detail, re.S)
    assert button and '<kbd class="key">O</kbd> Open draft PR' in button.group(0)
    assert "disabled" not in button.group(0)
    assert f'formaction="{path}"' in button.group(0)
    for who in ("shared", "sam"):
        other = client_for(make_client, empty_db, cfg, who)
        their = article(other.get("/inbox").text, f"o{outbox_id}")
        locked = re.search(r"<button[^>]*data-open-pr[^>]*>", their)
        assert locked and "disabled" in locked.group(0), who
        assert post(other, path).status_code == 409, who
    assert q(empty_db, "SELECT COUNT(*) AS n FROM fix_approvals")[0]["n"] == 0

    res = post(maya, path)
    assert res.status_code == 200, res.text
    [approval] = q(empty_db, "SELECT outbox_id, approver FROM fix_approvals")
    assert tuple(approval) == (outbox_id, "maya")
    [job] = q(empty_db, "SELECT revision, state FROM jobs WHERE stage='fix_pr'")
    assert tuple(job) == (REV, "queued")
    [audit] = q(empty_db, "SELECT actor, detail_json FROM audit WHERE event='fix.pr_approved'")
    assert audit["actor"] == "ui:maya"
    assert json.loads(audit["detail_json"])["spec_id"] == spec_id
    # While the job waits: no second click, and the page says who approved it.
    assert post(maya, path).status_code == 409
    detail = article(maya.get("/inbox").text, f"o{outbox_id}")
    assert "data-open-pr" not in detail
    assert "Approved by maya" in text_of(detail)

    # The kill switch makes every mode shadow: refused with the reason.
    conn = connect(empty_db)
    SettingsStore(conn).set_kill_switch(True, actor="ui:maya")
    conn.close()
    assert "kill switch" in post(maya, path).json()["error"].lower()


def test_open_draft_pr_again_after_an_unopened_fix_pr(
    empty_db: Path, make_client: MakeClient, cfg: FirstlineConfig
) -> None:
    # The fix_pr job ran and ended without opening (approver removed, shadowed by the kill
    # switch, refused, dead): the spec is still built and the approval row exists.
    set_mode(empty_db, Mode.SUGGEST)
    _, outbox_id = seed_built(empty_db)
    maya = client_for(make_client, empty_db, cfg, "maya")
    assert post(maya, f"/fixes/pr/{outbox_id}/open").status_code == 200
    for state in ("done", "dead"):
        conn = connect(empty_db)
        conn.execute("UPDATE jobs SET state=? WHERE stage='fix_pr'", (state,))
        conn.close()
        detail = article(maya.get("/inbox").text, f"o{outbox_id}")
        assert "data-open-pr" in detail, state
        assert post(maya, f"/fixes/pr/{outbox_id}/open").status_code == 200, state
        assert q(empty_db, "SELECT state FROM jobs WHERE stage='fix_pr'")[0]["state"] == "queued"


def test_open_draft_pr_after_auto_moved_to_suggest(
    empty_db: Path, make_client: MakeClient, cfg: FirstlineConfig
) -> None:
    # Built in auto over the daily cap: the spec's row is `refused_cap` and a fix_pr job was
    # deferred. The mode moved to suggest before it ran, so it left a fresh `suggested` row
    # (stage fix_pr), which Writeback made the spec's row. That row is the built change an
    # approver opens.
    spec_id, capped = seed_built(empty_db, mode="auto", outcome="refused_cap")
    conn = connect(empty_db)
    _job(conn, "fix_pr", state="done")
    resubmitted = _outbox(
        conn,
        run_id="fix_pr-run-1",
        mode="suggest",
        outcome="suggested",
        stage="fix_pr",
        payload=_pr("fix_pr", {"suggested_outbox_id": str(capped)}),
        minute=30,
    )
    FixStore(conn).set_outbox(spec_id, resubmitted)
    conn.close()
    set_mode(empty_db, Mode.SUGGEST)
    maya = client_for(make_client, empty_db, cfg, "maya")
    detail = article(maya.get("/inbox").text, f"o{resubmitted}")
    assert "attempts = state.attempts" in detail  # the build's diff
    assert "data-open-pr" in detail
    res = post(maya, f"/fixes/pr/{resubmitted}/open")
    assert res.status_code == 200, res.text
    [spec] = q(empty_db, "SELECT status, outbox_id FROM fix_specs WHERE id=?", spec_id)
    assert tuple(spec) == ("built", resubmitted)
    [approval] = q(empty_db, "SELECT outbox_id, approver FROM fix_approvals")
    assert tuple(approval) == (resubmitted, "maya")
    assert q(empty_db, "SELECT state FROM jobs WHERE stage='fix_pr'")[0]["state"] == "queued"


def test_open_refuses_a_row_that_is_not_the_built_change(
    empty_db: Path, make_client: MakeClient, cfg: FirstlineConfig
) -> None:
    set_mode(empty_db, Mode.SUGGEST)
    spec_id, linked = seed_built(empty_db)
    conn = connect(empty_db)
    other = _pr("fix_pr")
    other["pr"]["title"] = "Something else"
    stray = _outbox(conn, run_id="x", mode="suggest", outcome="suggested", payload=other)
    shadowed = _outbox(conn, run_id="y", mode="shadow", outcome="shadowed")
    conn.close()
    maya = client_for(make_client, empty_db, cfg, "maya")
    for row in (stray, shadowed, 999999):
        assert post(maya, f"/fixes/pr/{row}/open").status_code == 409, row
    assert q(empty_db, "SELECT outbox_id FROM fix_specs WHERE id=?", spec_id)[0][0] == linked
    assert q(empty_db, "SELECT COUNT(*) AS n FROM fix_approvals")[0]["n"] == 0


# -- the ticket timeline ------------------------------------------------------------------


def test_timeline_fix_rows(empty_db: Path, make_client: MakeClient, cfg: FirstlineConfig) -> None:
    spec_id, outbox_id = seed_built(empty_db, mode="auto", outcome="written")
    conn = connect(empty_db)
    conn.execute("UPDATE outbox SET external_id=? WHERE id=?", (PR_URL, outbox_id))
    conn.execute("UPDATE fix_specs SET status='opened' WHERE id=?", (spec_id,))
    conn.close()
    html = make_client(empty_db).get(f"/tickets/fake/{KEY}").text
    text = text_of(html)
    assert "Fix spec" in text and SPEC["title"] in text
    assert "Approved by maya" in text
    assert "Fix build" in text
    assert "2 test runs · 1 passed" in text
    assert "+3 −1 in 2 files" in text
    assert "$1.2300" in text  # the build's cost
    assert f'<a class="mono" href="{PR_URL}" rel="noopener noreferrer">{PR_URL}</a>' in html
    assert "Draft PR opened" in text
    # Approved comes after the spec run and before the build run.
    assert text.index("Approved by maya") < text.index("Fix build")
    assert text.index("Fix spec") < text.index("Approved by maya")


@pytest.mark.parametrize(
    ("status", "reasons", "spec", "expected"),
    [
        (FixStatus.REJECTED, (), SPEC, "Rejected by maya"),
        (FixStatus.EXPIRED, (), SPEC, "Expired"),
        (
            FixStatus.INVALID,
            ("path not allowed: .github/workflows/ci.yml",),
            SPEC,
            "path not allowed: .github/workflows/ci.yml",
        ),
        (
            FixStatus.INVALID,
            ("spec text fails the output scrub",),
            {"withheld": "scrub", "violations": ["secret"]},
            "Spec text withheld by the output scrub (secret).",
        ),
        (FixStatus.INVALID, ("terminal:max_turns",), {}, "terminal:max_turns"),
        (FixStatus.SUPERSEDED, (), {}, "Superseded"),
    ],
)
def test_timeline_spec_outcomes(
    empty_db: Path,
    make_client: MakeClient,
    status: FixStatus,
    reasons: tuple[str, ...],
    spec: dict[str, Any],
    expected: str,
) -> None:
    spec_id = seed_spec(empty_db, spec=spec, reasons=reasons)
    if status is FixStatus.REJECTED:
        conn = connect(empty_db)
        FixStore(conn, clock=lambda: _parse(_at(6))).reject(spec_id, "maya", "Not a code bug.")
        conn.close()
    elif status is not FixStatus.PENDING:
        conn = connect(empty_db)
        conn.execute(
            "UPDATE fix_specs SET status=?, updated_at=? WHERE id=?",
            (status.value, _at(8), spec_id),
        )
        conn.close()
    res = make_client(empty_db).get(f"/tickets/fake/{KEY}")
    assert res.status_code == 200
    text = text_of(res.text)
    assert expected in text
    if status is FixStatus.REJECTED:
        assert "Not a code bug." in text


def test_draft_pr_proposal_view_names_the_pull_request(empty_db: Path) -> None:
    from firstline.ui.queries.inbox import proposal_view

    view = proposal_view("draft_pr", _pr())
    assert view.headline == SPEC["title"]
    assert view.sections == [
        (
            "Draft pull request",
            [
                SPEC["title"],
                "from firstline-bot/acme-api:firstline/fix-1-abcd1234 into acme/acme-api:main",
            ],
        )
    ]


def test_pr_link_only_for_https(empty_db: Path, make_client: MakeClient) -> None:
    _, outbox_id = seed_built(empty_db, mode="auto", outcome="written")
    conn = connect(empty_db)
    conn.execute("UPDATE outbox SET external_id='javascript:alert(1)' WHERE id=?", (outbox_id,))
    conn.close()
    html = make_client(empty_db).get(f"/tickets/fake/{KEY}").text
    assert 'href="javascript:' not in html
    assert "javascript:alert(1)" in html  # shown as text


# -- named logins: who may appear as whom ------------------------------------------------


def test_unverified_session_cannot_use_a_named_login(
    empty_db: Path, make_client: MakeClient, cfg: FirstlineConfig
) -> None:
    client = make_client(empty_db, token=SHARED, users=USERS, cfg=approver_config(cfg, "maya"))
    client.get("/login")
    res = client.post(
        "/login",
        data={"token": SHARED, "name": "Maya", "next": "/inbox", "csrf": client.cookies["fl_csrf"]},
        follow_redirects=False,
    )
    assert res.status_code == 400
    assert "belongs to a named login" in res.text
    assert "fl_session" not in client.cookies
    shared = client_for(make_client, empty_db, cfg, "shared")
    res = shared.post(
        "/whoami", data={"name": "maya", "csrf": shared.cookies["fl_csrf"]}, follow_redirects=False
    )
    assert res.status_code == 400
    assert 'data-reviewer="ana"' in shared.get("/inbox").text


def test_local_default_reviewer_never_shows_as_a_named_login(
    empty_db: Path, make_client: MakeClient, cfg: FirstlineConfig
) -> None:
    from firstline.ui.server import create_app

    from .conftest import TEST_SECRET

    app = create_app(
        cfg, db_path=empty_db, default_reviewer="maya", secret=TEST_SECRET, users=USERS
    )
    with TestClient(app, base_url="http://127.0.0.1") as client:
        html = client.get("/inbox").text
        assert 'data-reviewer="maya"' not in html
        assert 'data-reviewer="reviewer"' in html


def test_signed_cookie_with_auth_off_names_no_user(
    db: Path, make_client: MakeClient, cfg: FirstlineConfig, add_draft_pr: Any
) -> None:
    from firstline.ui.security import SESSION_COOKIE, Signer

    from .conftest import TEST_SECRET

    client = make_client(db, users=USERS, cfg=approver_config(cfg, "maya"))  # local mode
    client.get("/inbox")
    client.cookies.set(
        SESSION_COOKIE, Signer(TEST_SECRET).sign({"name": "maya", "auth": "0", "user": "maya"})
    )
    row = add_draft_pr(db)
    res = client.post(
        "/reviews",
        data={"outbox_id": str(row), "label": "useful", "csrf": client.cookies["fl_csrf"]},
        headers=JSON,
    )
    assert res.status_code == 409
    assert res.json()["error"] == "Only a named fix approver can do this."
    assert 'data-reviewer="maya"' not in client.get("/inbox").text


def test_sign_in_and_sign_out(
    empty_db: Path, make_client: MakeClient, cfg: FirstlineConfig
) -> None:
    plain = make_client(empty_db).get("/inbox").text  # local mode, no named logins
    assert "data-sign-in" not in plain and "data-sign-out" not in plain

    client = make_client(empty_db, users=USERS, cfg=approver_config(cfg, "maya"))
    page = client.get("/tickets").text
    assert re.search(
        r'<a [^>]*href="/login\?next=/tickets"[^>]*data-sign-in[^>]*>Sign in</a>', page
    )
    client.post(
        "/login",
        data={"token": USERS["maya"], "next": "/inbox", "csrf": client.cookies["fl_csrf"]},
        follow_redirects=False,
    )
    page = client.get("/inbox").text
    assert "data-sign-in" not in page
    form = re.search(r'<form [^>]*action="/logout"[^>]*>.*?</form>', page, re.S)
    assert form and "data-sign-out" in form.group(0) and 'name="csrf"' in form.group(0)
    out = client.post("/logout", data={"csrf": client.cookies["fl_csrf"]}, follow_redirects=False)
    assert out.status_code == 303 and out.headers["location"] == "/inbox"
    assert "data-sign-in" in client.get("/inbox").text

    token = client_for(make_client, empty_db, cfg, "shared").get("/inbox").text
    assert "data-sign-out" in token and "data-sign-in" not in token


# -- auto needs the bar: below it the UI offers what Writeback does (suggest) -----------------


def test_auto_below_the_bar_offers_open_draft_pr(
    empty_db: Path, make_client: MakeClient, cfg: FirstlineConfig
) -> None:
    from firstline.ui.queries.fixes import draft_pr_mode

    _, outbox_id = seed_built(empty_db)
    set_mode(empty_db, Mode.AUTO)  # set while the bar cleared; it no longer does
    conn = connect(empty_db)
    try:
        assert draft_pr_mode(conn, cfg) is Mode.SUGGEST
    finally:
        conn.close()
    maya = client_for(make_client, empty_db, cfg, "maya")
    assert "data-open-pr" in article(maya.get("/inbox").text, f"o{outbox_id}")
    assert post(maya, f"/fixes/pr/{outbox_id}/open").status_code == 200


def test_autonomy_shows_draft_pr_auto_below_the_bar_as_suggest(
    empty_db: Path, make_client: MakeClient, cfg: FirstlineConfig
) -> None:
    from firstline.ui.queries.autonomy import autonomy_rows

    set_mode(empty_db, Mode.AUTO)
    conn = connect(empty_db)
    try:
        [row] = [r for r in autonomy_rows(conn, cfg) if r.kind is ActionKind.DRAFT_PR]
    finally:
        conn.close()
    assert (row.configured, row.effective, row.below_bar_while_auto) == (
        Mode.AUTO,
        Mode.SUGGEST,
        True,
    )
    page = make_client(empty_db).get("/autonomy").text
    assert "acts as suggest" in text_of(page)


# -- label, then open: a labelled built change stays until it opens (inbox and timeline) ------


def test_label_then_open_in_the_inbox(
    empty_db: Path, make_client: MakeClient, cfg: FirstlineConfig
) -> None:
    from firstline.ui.queries.inbox import pending_count

    set_mode(empty_db, Mode.SUGGEST)
    _, outbox_id = seed_built(empty_db)
    maya = client_for(make_client, empty_db, cfg, "maya")
    res = post(maya, "/reviews", outbox_id=str(outbox_id), label="useful")
    assert res.status_code == 200, res.text
    assert res.json()["kept"] is True
    assert res.json()["pending"] == 0  # labelled: no longer counted as waiting for a label
    conn = connect(empty_db)
    try:
        assert pending_count(conn) == 0
    finally:
        conn.close()
    detail = article(maya.get("/inbox").text, f"o{outbox_id}")  # still in the queue
    assert "data-open-pr" in detail
    assert "Marked useful by maya" in text_of(detail)
    assert post(maya, f"/fixes/pr/{outbox_id}/open").status_code == 200
    detail = article(maya.get("/inbox").text, f"o{outbox_id}")  # waiting for the worker
    assert "Approved by maya" in text_of(detail)
    # Once the PR opened (or the spec failed) it leaves the queue.
    conn = connect(empty_db)
    conn.execute("UPDATE fix_specs SET status='opened'")
    conn.close()
    assert f'data-item="o{outbox_id}"' not in maya.get("/inbox").text


def test_labelled_built_change_leaves_the_queue_when_nothing_can_open_it(
    empty_db: Path, make_client: MakeClient, cfg: FirstlineConfig
) -> None:
    _, outbox_id = seed_built(empty_db)  # draft_pr in shadow: no click opens it
    maya = client_for(make_client, empty_db, cfg, "maya")
    res = post(maya, "/reviews", outbox_id=str(outbox_id), label="useful")
    assert res.status_code == 200 and res.json()["kept"] is False
    assert f'data-item="o{outbox_id}"' not in maya.get("/inbox").text


def test_label_then_open_from_the_timeline(
    empty_db: Path, make_client: MakeClient, cfg: FirstlineConfig
) -> None:
    set_mode(empty_db, Mode.SUGGEST)
    _, outbox_id = seed_built(empty_db)
    maya = client_for(make_client, empty_db, cfg, "maya")
    assert post(maya, "/reviews", outbox_id=str(outbox_id), label="useful").status_code == 200
    page = maya.get(f"/tickets/fake/{KEY}").text
    form = re.search(r'<form[^>]*action="/fixes/pr/(\d+)/open"[^>]*>.*?</form>', page, re.S)
    assert form and form.group(1) == str(outbox_id)
    button = re.search(r"<button[^>]*data-tl-open[^>]*>.*?</button>", form.group(0), re.S)
    assert button and '<kbd class="key">O</kbd> Open draft PR' in button.group(0)
    assert "disabled" not in button.group(0)
    for who in ("shared", "sam"):
        their = client_for(make_client, empty_db, cfg, who).get(f"/tickets/fake/{KEY}").text
        locked = re.search(r"<button[^>]*data-tl-open[^>]*>", their)
        assert locked and "disabled" in locked.group(0), who
        assert "Only a named fix approver can do this." in text_of(their)
    res = maya.post(
        f"/fixes/pr/{outbox_id}/open",
        data={"csrf": maya.cookies["fl_csrf"], "back_source": "fake", "back_key": KEY},
        follow_redirects=False,
    )
    assert res.status_code == 303
    assert res.headers["location"] == f"/tickets/fake/{KEY}"
    [approval] = q(empty_db, "SELECT outbox_id, approver FROM fix_approvals")
    assert tuple(approval) == (outbox_id, "maya")
    # While its job waits there is nothing to click.
    assert "data-tl-open" not in maya.get(f"/tickets/fake/{KEY}").text


def test_timeline_offers_no_open_outside_suggest(
    empty_db: Path, make_client: MakeClient, cfg: FirstlineConfig
) -> None:
    seed_built(empty_db)  # shadow
    page = client_for(make_client, empty_db, cfg, "maya").get(f"/tickets/fake/{KEY}").text
    assert "data-tl-open" not in page
    assert "data-tl-withdraw" in page  # it can still be withdrawn


# -- withdraw: an approver frees a ticket whose fix cannot go on -------------------------------


def test_withdraw_a_pending_spec_from_the_inbox(
    empty_db: Path, make_client: MakeClient, cfg: FirstlineConfig
) -> None:
    spec_id = seed_spec(empty_db)
    path = f"/fixes/{spec_id}/withdraw"
    maya = client_for(make_client, empty_db, cfg, "maya")
    detail = article(maya.get("/inbox").text, f"s{spec_id}")
    button = re.search(r"<button[^>]*data-withdraw[^>]*>.*?</button>", detail, re.S)
    assert button and '<kbd class="key">W</kbd> Withdraw' in button.group(0)
    assert "disabled" not in button.group(0)
    assert f'formaction="{path}"' in button.group(0)
    for who in ("shared", "sam"):
        other = client_for(make_client, empty_db, cfg, who)
        locked = re.search(
            r"<button[^>]*data-withdraw[^>]*>", article(other.get("/inbox").text, f"s{spec_id}")
        )
        assert locked and "disabled" in locked.group(0), who
        res = post(other, path)
        assert res.status_code == 409 and "named fix approver" in res.json()["error"], who
    assert post(maya, path, reason="x" * 501).status_code == 409
    res = post(maya, path, reason="  Fixed by hand.  ")
    assert res.status_code == 200, res.text
    assert res.json()["ok"] is True
    [spec] = q(empty_db, "SELECT status FROM fix_specs")
    assert spec["status"] == "withdrawn"
    [row] = q(empty_db, "SELECT from_status, approver, reason FROM fix_withdrawals")
    assert tuple(row) == ("pending", "maya", "Fixed by hand.")
    [audit] = q(empty_db, "SELECT actor, detail_json FROM audit WHERE event='fix.withdrawn'")
    assert audit["actor"] == "ui:maya"
    assert json.loads(audit["detail_json"]) == {
        "approver": "maya",
        "from": "pending",
        "has_reason": True,
        "spec_id": spec_id,
    }
    assert f'data-spec-id="{spec_id}"' not in maya.get("/inbox").text
    again = post(maya, path)
    assert again.status_code == 409 and "cannot be withdrawn" in again.json()["error"]


def test_withdraw_a_built_change_from_the_inbox(
    empty_db: Path, make_client: MakeClient, cfg: FirstlineConfig
) -> None:
    spec_id, outbox_id = seed_built(empty_db)
    maya = client_for(make_client, empty_db, cfg, "maya")
    detail = article(maya.get("/inbox").text, f"o{outbox_id}")
    button = re.search(r"<button[^>]*data-withdraw[^>]*>.*?</button>", detail, re.S)
    assert button and f'formaction="/fixes/{spec_id}/withdraw"' in button.group(0)
    assert post(maya, f"/fixes/{spec_id}/withdraw").status_code == 200
    assert q(empty_db, "SELECT status FROM fix_specs")[0]["status"] == "withdrawn"
    assert f'data-item="o{outbox_id}"' not in maya.get("/inbox").text


def test_withdraw_from_the_timeline(
    empty_db: Path, make_client: MakeClient, cfg: FirstlineConfig
) -> None:
    spec_id = seed_spec(empty_db)
    conn = connect(empty_db)
    FixStore(conn, clock=lambda: _parse(_at(6))).reject(spec_id, "maya", "Not this way.")
    conn.close()
    maya = client_for(make_client, empty_db, cfg, "maya")
    page = maya.get(f"/tickets/fake/{KEY}").text
    form = re.search(r'<form[^>]*action="/fixes/(\d+)/withdraw"[^>]*>.*?</form>', page, re.S)
    assert form and form.group(1) == str(spec_id)
    assert '<kbd class="key">W</kbd> Withdraw' in form.group(0)
    assert 'name="csrf"' in form.group(0)
    res = maya.post(
        f"/fixes/{spec_id}/withdraw",
        data={
            "csrf": maya.cookies["fl_csrf"],
            "reason": "The ticket is a duplicate.",
            "back_source": "fake",
            "back_key": KEY,
        },
        follow_redirects=False,
    )
    assert res.status_code == 303 and res.headers["location"] == f"/tickets/fake/{KEY}"
    text = text_of(maya.get(f"/tickets/fake/{KEY}").text)
    assert "Rejected by maya" in text  # the decision before it is kept
    assert "Withdrawn by maya" in text and "The ticket is a duplicate." in text
    assert "data-tl-withdraw" not in maya.get(f"/tickets/fake/{KEY}").text
    # A refused withdrawal from the timeline comes back to the timeline, saying why.
    res = maya.post(
        f"/fixes/{spec_id}/withdraw",
        data={"csrf": maya.cookies["fl_csrf"], "back_source": "fake", "back_key": KEY},
        follow_redirects=False,
    )
    assert res.status_code == 409
    assert "cannot be withdrawn" in res.text and SPEC["title"] in res.text


def test_timeline_has_no_fix_controls_once_opened(
    empty_db: Path, make_client: MakeClient, cfg: FirstlineConfig
) -> None:
    spec_id, _ = seed_built(empty_db, mode="auto", outcome="written")
    conn = connect(empty_db)
    conn.execute("UPDATE fix_specs SET status='opened' WHERE id=?", (spec_id,))
    conn.close()
    page = client_for(make_client, empty_db, cfg, "maya").get(f"/tickets/fake/{KEY}").text
    assert "data-tl-withdraw" not in page and "data-tl-open" not in page


def test_timeline_built_change_expired(
    empty_db: Path, make_client: MakeClient, cfg: FirstlineConfig
) -> None:
    spec_id, _ = seed_built(empty_db)
    conn = connect(empty_db)
    conn.execute(
        "UPDATE fix_specs SET status='expired', updated_at=? WHERE id=?", (_at(40), spec_id)
    )
    conn.close()
    text = text_of(make_client(empty_db).get(f"/tickets/fake/{KEY}").text)
    assert "Expired" in text
    assert "The built change was not opened in time" in text
    assert "Approved by maya" in text  # the approval it carried is kept
    assert text.index("Approved by maya") < text.index("Expired")


def test_timeline_withdrawn_built_change_keeps_its_approval(
    empty_db: Path, make_client: MakeClient, cfg: FirstlineConfig
) -> None:
    spec_id, _ = seed_built(empty_db)
    conn = connect(empty_db)
    FixStore(conn, clock=lambda: _parse(_at(50))).withdraw(spec_id, "maya")
    conn.close()
    text = text_of(make_client(empty_db).get(f"/tickets/fake/{KEY}").text)
    assert "Approved by maya" in text and "Withdrawn by maya" in text
    assert text.index("Approved by maya") < text.index("Withdrawn by maya")


# -- one reviewable row per fix ---------------------------------------------------------------


def test_inbox_shows_only_the_specs_own_draft_pr_row(
    empty_db: Path, make_client: MakeClient, cfg: FirstlineConfig
) -> None:
    from firstline.ui.queries.inbox import pending_count

    _, linked = seed_built(empty_db)
    conn = connect(empty_db)
    stray = _outbox(conn, run_id="fix_pr-run-9", mode="shadow", outcome="shadowed", stage="fix_pr")
    try:
        assert pending_count(conn) == 1
    finally:
        conn.close()
    html = client_for(make_client, empty_db, cfg, "maya").get("/inbox").text
    assert f'data-item="o{linked}"' in html
    assert f'data-item="o{stray}"' not in html
