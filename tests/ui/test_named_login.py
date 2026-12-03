"""Named UI logins: a `ui.users` token logs in as its person; the shared token does not."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from firstline.ui.net import check_ui_tokens
from firstline.ui.security import SESSION_COOKIE, Signer
from firstline.ui.server import create_app

from .conftest import TEST_SECRET, MakeClient, approver_config

SHARED = "shared-ui-token"
MAYA = "maya-ui-token-0001"
SAM = "sam-ui-token-0002"
USERS = {"maya": MAYA, "sam": SAM}
Csrf = Callable[[TestClient], str]


def _login(client: TestClient, csrf: Csrf, token: str, name: str = "") -> int:
    client.get("/login")
    data = {"token": token, "next": "/inbox", "csrf": client.cookies.get("fl_csrf") or ""}
    if name:
        data["name"] = name
    return client.post("/login", data=data, follow_redirects=False).status_code


def _session(client: TestClient) -> dict[str, str]:
    raw = client.cookies.get(SESSION_COOKIE)
    assert raw
    found = Signer(TEST_SECRET).unsign(raw)
    assert found is not None
    return found


def test_user_token_login_sets_verified_user(
    make_client: MakeClient, empty_db: Path, csrf: Csrf
) -> None:
    client = make_client(empty_db, token=SHARED, users=USERS)
    assert _login(client, csrf, MAYA, name="someone-else") == 303
    assert _session(client)["user"] == "maya"
    page = client.get("/inbox")
    assert page.status_code == 200
    assert 'data-reviewer="maya"' in page.text  # the verified name, not the typed one


def test_wrong_token_is_refused(make_client: MakeClient, empty_db: Path, csrf: Csrf) -> None:
    client = make_client(empty_db, token=SHARED, users=USERS)
    assert _login(client, csrf, "nope") == 401
    assert SESSION_COOKIE not in client.cookies
    assert _login(client, csrf, "maya") == 401  # a name is not a token


def test_shared_token_login_has_no_user(
    make_client: MakeClient, empty_db: Path, csrf: Csrf
) -> None:
    client = make_client(empty_db, token=SHARED, users=USERS)
    assert _login(client, csrf, SHARED, name="ana") == 303
    assert _session(client)["user"] == ""
    assert 'data-reviewer="ana"' in client.get("/inbox").text


def test_whoami_cannot_set_user(make_client: MakeClient, empty_db: Path, csrf: Csrf) -> None:
    shared = make_client(empty_db, token=SHARED, users=USERS)
    _login(shared, csrf, SHARED, name="ana")
    token = shared.cookies.get("fl_csrf") or ""
    # A named login's name is refused to an unverified session (audits would show ui:maya).
    res = shared.post("/whoami", data={"name": "maya", "csrf": token}, follow_redirects=False)
    assert res.status_code == 400
    shared.post("/whoami", data={"name": "lee", "csrf": token}, follow_redirects=False)
    assert _session(shared)["user"] == ""
    assert _session(shared)["name"] == "lee"

    named = make_client(empty_db, token=SHARED, users=USERS)
    _login(named, csrf, SAM)
    token = named.cookies.get("fl_csrf") or ""
    named.post("/whoami", data={"name": "maya", "csrf": token}, follow_redirects=False)
    assert _session(named)["user"] == "sam"
    assert 'data-reviewer="sam"' in named.get("/inbox").text


def test_forged_user_in_session_is_ignored(make_client: MakeClient, empty_db: Path) -> None:
    client = make_client(empty_db, token=SHARED, users=USERS)
    forged = Signer(b"some-other-secret-0123456789abcdef").sign(
        {"name": "maya", "auth": "1", "user": "maya"}
    )
    client.cookies.set(SESSION_COOKIE, forged)
    assert client.get("/inbox", follow_redirects=False).status_code == 303


def test_bearer_user_token(
    make_client: MakeClient, db: Path, cfg: object, add_draft_pr: Callable[[Path], int]
) -> None:
    from firstline.config import FirstlineConfig

    assert isinstance(cfg, FirstlineConfig)
    client = make_client(db, token=SHARED, users=USERS, cfg=approver_config(cfg, "maya"))
    row = add_draft_pr(db)
    body = {"outbox_id": str(row), "label": "useful"}
    accept = {"Accept": "application/json"}
    shared = client.post(
        "/reviews", data=body, headers={"Authorization": f"Bearer {SHARED}", **accept}
    )
    assert shared.status_code == 409
    sam = client.post("/reviews", data=body, headers={"Authorization": f"Bearer {SAM}", **accept})
    assert sam.status_code == 409  # a named user who is not an approver
    maya = client.post("/reviews", data=body, headers={"Authorization": f"Bearer {MAYA}", **accept})
    assert maya.status_code == 200, maya.text
    bad = client.get("/inbox", headers={"Authorization": "Bearer nope"}, follow_redirects=False)
    assert bad.status_code == 303


def test_local_mode_named_login(make_client: MakeClient, empty_db: Path, csrf: Csrf) -> None:
    client = make_client(empty_db, users=USERS)  # no shared token: loopback only
    assert client.get("/inbox").status_code == 200  # browsing needs no login
    page = client.get("/login")
    assert page.status_code == 200  # the login page is offered because users exist
    assert _login(client, csrf, MAYA) == 303
    assert _session(client)["user"] == "maya"
    assert 'data-reviewer="maya"' in client.get("/inbox").text
    assert client.get("/login", follow_redirects=False).status_code == 303
    assert _login(make_client(empty_db, users=USERS), csrf, "nope") == 401
    foreign = client.get("/inbox", headers={"Host": "evil.example"})
    assert foreign.status_code == 400


def test_local_mode_without_users_ignores_login(
    make_client: MakeClient, empty_db: Path, csrf: Csrf
) -> None:
    client = make_client(empty_db)
    assert client.get("/login", follow_redirects=False).status_code == 303
    assert _login(client, csrf, "anything") == 303
    assert SESSION_COOKIE not in client.cookies


def test_check_ui_tokens() -> None:
    check_ui_tokens(SHARED, USERS)
    check_ui_tokens(None, USERS)
    with pytest.raises(ValueError, match="maya and sam"):
        check_ui_tokens(SHARED, {"maya": "same-token-value", "sam": "same-token-value"})
    with pytest.raises(ValueError, match="maya.*ui.auth_token"):
        check_ui_tokens(SHARED, {"maya": SHARED})
    with pytest.raises(ValueError, match="maya.*empty"):
        check_ui_tokens(SHARED, {"maya": "  "})


def test_create_app_refuses_clashing_tokens(db: Path, cfg: object) -> None:
    from firstline.config import FirstlineConfig

    assert isinstance(cfg, FirstlineConfig)
    with pytest.raises(ValueError, match="ui.auth_token"):
        create_app(cfg, db_path=db, default_reviewer="sam", token=SHARED, users={"maya": SHARED})
