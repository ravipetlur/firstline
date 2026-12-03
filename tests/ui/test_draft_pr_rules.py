"""`draft_pr` labels and mode changes are approver-only; other kinds are unchanged."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from pathlib import Path

from starlette.testclient import TestClient

from firstline.autonomy import ActionKind
from firstline.config import FirstlineConfig
from firstline.ui.db import connect

from .conftest import MakeClient, approver_config

SHARED = "shared-ui-token"
USERS = {"maya": "maya-ui-token-0001", "sam": "sam-ui-token-0002"}
JSON = {"Accept": "application/json"}


def _client(make_client: MakeClient, db: Path, cfg: FirstlineConfig, who: str) -> TestClient:
    client = make_client(db, token=SHARED, users=USERS, cfg=approver_config(cfg, "maya"))
    client.get("/login")
    token = USERS.get(who, SHARED)
    client.post(
        "/login",
        data={"token": token, "name": "ana", "next": "/inbox", "csrf": client.cookies["fl_csrf"]},
        follow_redirects=False,
    )
    return client


def _label(client: TestClient, outbox_id: int) -> int:
    res = client.post(
        "/reviews",
        data={"outbox_id": str(outbox_id), "label": "useful", "csrf": client.cookies["fl_csrf"]},
        headers=JSON,
    )
    return res.status_code


def _mode(client: TestClient, kind: str, mode: str) -> tuple[int, str]:
    res = client.post(
        f"/autonomy/{kind}",
        data={"mode": mode, "csrf": client.cookies["fl_csrf"]},
        headers=JSON,
        follow_redirects=False,
    )
    return res.status_code, res.text


def _audit(db: Path, action_like: str) -> list[sqlite3.Row]:
    conn = connect(db)
    try:
        return conn.execute(
            "SELECT * FROM audit WHERE event LIKE ? ORDER BY id", (action_like,)
        ).fetchall()
    finally:
        conn.close()


def test_draft_pr_label_needs_approver(
    db: Path, make_client: MakeClient, cfg: FirstlineConfig, add_draft_pr: Callable[[Path], int]
) -> None:
    row = add_draft_pr(db)
    shared = _client(make_client, db, cfg, "shared")
    assert _label(shared, row) == 409
    sam = _client(make_client, db, cfg, "sam")
    assert _label(sam, row) == 409
    res = shared.post(
        "/reviews",
        data={"outbox_id": str(row), "label": "useful", "csrf": shared.cookies["fl_csrf"]},
        headers=JSON,
    )
    assert res.json()["error"] == "Only a named fix approver can do this."
    assert _audit(db, "review.label") == [] or all(
        r["actor"] != "ui:ana" for r in _audit(db, "review.label")
    )
    maya = _client(make_client, db, cfg, "maya")
    assert _label(maya, row) == 200
    last = _audit(db, "review.label")[-1]
    assert last["actor"] == "ui:maya"


def test_draft_pr_mode_change_needs_approver(
    db: Path, make_client: MakeClient, cfg: FirstlineConfig
) -> None:
    shared = _client(make_client, db, cfg, "shared")
    status, text = _mode(shared, "draft_pr", "suggest")
    assert status == 409 and "Only a named fix approver can do this." in text
    sam = _client(make_client, db, cfg, "sam")
    assert _mode(sam, "draft_pr", "suggest")[0] == 409
    maya = _client(make_client, db, cfg, "maya")
    assert _mode(maya, "draft_pr", "suggest")[0] == 200
    last = _audit(db, "autonomy.set")[-1]
    assert last["actor"] == "ui:maya"


def test_other_kinds_unchanged(
    db: Path, make_client: MakeClient, cfg: FirstlineConfig, add_reviews: Callable[..., list[int]]
) -> None:
    shared = _client(make_client, db, cfg, "shared")
    assert _mode(shared, "internal_note", "suggest")[0] == 200
    (note,) = add_reviews(db, ActionKind.INTERNAL_NOTE, 1, 0)[:1]
    assert _label(shared, note) == 200
    assert _audit(db, "autonomy.set")[-1]["actor"] == "ui:ana"


def test_session_naming_an_unknown_user_is_no_approver(
    db: Path, make_client: MakeClient, cfg: FirstlineConfig, add_draft_pr: Callable[[Path], int]
) -> None:
    from firstline.ui.security import SESSION_COOKIE, Signer

    from .conftest import TEST_SECRET

    # zed is a configured approver, but the running app holds no login token for zed.
    client = make_client(db, token=SHARED, users=USERS, cfg=approver_config(cfg, "zed"))
    client.get("/login")
    stale = Signer(TEST_SECRET).sign({"name": "zed", "auth": "1", "user": "zed"})
    client.cookies.set(SESSION_COOKIE, stale)
    assert _label(client, add_draft_pr(db)) == 409
