"""Host check, token login, CSRF, cross-site POSTs, signed sessions and security headers."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.testclient import TestClient
from starlette.types import Message

from firstline.config import FirstlineConfig
from firstline.ui.net import host_without_port, is_loopback
from firstline.ui.net import sanitize_reviewer as net_sanitize
from firstline.ui.security import MAX_BODY, REVIEWER_RE, Signer, read_form, sanitize_reviewer
from firstline.ui.server import create_app

from .conftest import TEST_SECRET, MakeClient

TOKEN = "s3cret-ui-token"
CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; font-src 'self'; connect-src 'self'; frame-ancestors 'none'; "
    "base-uri 'none'; form-action 'self'"
)


def test_is_loopback() -> None:
    for host in ["localhost", "127.0.0.1", "127.8.9.1", "::1", "[::1]", "LOCALHOST"]:
        assert is_loopback(host), host
    for host in [
        "0.0.0.0",
        "10.0.0.1",
        "example.com",
        "",
        "localhost.example.com",
        "127.0.0.1.example.com",
        "[::2]",
    ]:
        assert not is_loopback(host), host


def test_host_without_port() -> None:
    assert host_without_port("localhost:8765") == "localhost"
    assert host_without_port("127.0.0.1") == "127.0.0.1"
    assert host_without_port("[::1]:8765") == "[::1]"
    assert host_without_port("[::1]") == "[::1]"
    assert host_without_port("Example.COM:80") == "example.com"
    assert host_without_port("") == ""


def test_local_mode_rejects_foreign_host(make_client: MakeClient, empty_db: Path) -> None:
    client = make_client(empty_db)
    bad = client.get("/inbox", headers={"Host": "evil.example"})
    assert bad.status_code == 400
    assert "Host not allowed" in bad.text
    assert client.get("/healthz", headers={"Host": "evil.example"}).status_code == 400
    assert client.get("/inbox", headers={"Host": "localhost:8765"}).status_code == 200
    assert client.get("/inbox", headers={"Host": "[::1]:8765"}).status_code == 200
    assert client.get("/inbox").status_code == 200


def test_security_headers(make_client: MakeClient, empty_db: Path) -> None:
    client = make_client(empty_db)
    for path in ["/inbox", "/static/app.css", "/healthz"]:
        res = client.get(path)
        assert res.headers["content-security-policy"] == CSP, path
        assert res.headers["x-frame-options"] == "DENY"
        assert res.headers["x-content-type-options"] == "nosniff"
        assert res.headers["referrer-policy"] == "same-origin"
    bad = client.get("/inbox", headers={"Host": "evil.example"})
    assert bad.headers["x-frame-options"] == "DENY"


def test_csrf_cookie_attributes(make_client: MakeClient, empty_db: Path) -> None:
    client = make_client(empty_db)
    res = client.get("/inbox")
    cookie = res.headers["set-cookie"].lower()
    assert cookie.startswith("fl_csrf=")
    assert "httponly" in cookie and "samesite=strict" in cookie and "path=/" in cookie
    token = client.cookies.get("fl_csrf")
    assert token and len(token) >= 40
    assert f'<meta name="csrf-token" content="{token}">' in res.text
    # The cookie is stable once set.
    assert "set-cookie" not in client.get("/inbox").headers


def test_post_without_csrf_is_403(
    make_client: MakeClient, empty_db: Path, csrf: Callable[[TestClient], str]
) -> None:
    client = make_client(empty_db)
    csrf(client)
    res = client.post("/whoami", data={"name": "maya"}, follow_redirects=False)
    assert res.status_code == 403
    wrong = client.post("/whoami", data={"name": "maya", "csrf": "nope"}, follow_redirects=False)
    assert wrong.status_code == 403
    header = client.post(
        "/whoami", data={"name": "maya"}, headers={"X-CSRF-Token": "nope"}, follow_redirects=False
    )
    assert header.status_code == 403
    # A token without the matching cookie is not enough either.
    fresh = make_client(empty_db)
    token = csrf(client)
    res = fresh.post("/whoami", data={"name": "maya", "csrf": token}, follow_redirects=False)
    assert res.status_code == 403
    assert 'data-reviewer="sam"' in client.get("/inbox").text


def test_post_with_csrf_header_ok(
    make_client: MakeClient, empty_db: Path, csrf: Callable[[TestClient], str]
) -> None:
    client = make_client(empty_db)
    token = csrf(client)
    assert 'data-reviewer="sam"' in client.get("/inbox").text
    res = client.post(
        "/whoami", data={"name": "maya"}, headers={"X-CSRF-Token": token}, follow_redirects=False
    )
    assert res.status_code == 303
    assert res.headers["location"] == "/inbox"
    session = res.headers["set-cookie"].lower()
    assert session.startswith("fl_session=")
    assert "httponly" in session and "samesite=strict" in session and "path=/" in session
    assert 'data-reviewer="maya"' in client.get("/inbox").text
    # The form field works as well as the header; JSON bodies are accepted too.
    res = client.post("/whoami", data={"name": "ana", "csrf": token}, follow_redirects=False)
    assert res.status_code == 303
    assert 'data-reviewer="ana"' in client.get("/inbox").text
    res = client.post(
        "/whoami", json={"name": "lee"}, headers={"X-CSRF-Token": token}, follow_redirects=False
    )
    assert res.status_code == 303
    assert 'data-reviewer="lee"' in client.get("/inbox").text


def test_whoami_sanitizes_and_refuses_empty(
    make_client: MakeClient, empty_db: Path, csrf: Callable[[TestClient], str]
) -> None:
    client = make_client(empty_db)
    token = csrf(client)
    headers = {"X-CSRF-Token": token}
    res = client.post(
        "/whoami", data={"name": "<b>maya</b> x"}, headers=headers, follow_redirects=False
    )
    assert res.status_code == 303
    assert 'data-reviewer="bmayabx"' in client.get("/inbox").text
    res = client.post("/whoami", data={"name": "  !!  "}, headers=headers, follow_redirects=False)
    assert res.status_code == 400
    assert "letters, digits" in res.text


def test_cross_site_post_is_403(
    make_client: MakeClient, empty_db: Path, csrf: Callable[[TestClient], str]
) -> None:
    client = make_client(empty_db)
    token = csrf(client)
    form = {"name": "maya", "csrf": token}
    cross = client.post(
        "/whoami", data=form, headers={"Sec-Fetch-Site": "cross-site"}, follow_redirects=False
    )
    assert cross.status_code == 403
    origin = client.post(
        "/whoami", data=form, headers={"Origin": "http://evil.example"}, follow_redirects=False
    )
    assert origin.status_code == 403
    port = client.post(
        "/whoami", data=form, headers={"Origin": "http://127.0.0.1:9999"}, follow_redirects=False
    )
    assert port.status_code == 403
    null = client.post("/whoami", data=form, headers={"Origin": "null"}, follow_redirects=False)
    assert null.status_code == 403
    same = client.post(
        "/whoami",
        data=form,
        headers={"Origin": "http://127.0.0.1", "Sec-Fetch-Site": "same-origin"},
        follow_redirects=False,
    )
    assert same.status_code == 303


def test_token_mode_requires_login(make_client: MakeClient, empty_db: Path) -> None:
    client = make_client(empty_db, token=TOKEN)
    res = client.get("/inbox", follow_redirects=False)
    assert res.status_code == 303
    assert res.headers["location"] == "/login?next=/inbox"
    assert client.post("/whoami", data={"name": "x"}, follow_redirects=False).status_code == 401

    page = client.get("/login?next=/inbox")
    assert page.status_code == 200
    token = client.cookies.get("fl_csrf")
    assert token
    wrong = client.post(
        "/login",
        data={"token": "nope", "name": "maya", "next": "/inbox", "csrf": token},
        follow_redirects=False,
    )
    assert wrong.status_code == 401
    assert "Wrong token" in wrong.text
    no_csrf = client.post(
        "/login", data={"token": TOKEN, "name": "maya", "next": "/inbox"}, follow_redirects=False
    )
    assert no_csrf.status_code == 403
    ok = client.post(
        "/login",
        data={"token": TOKEN, "name": "maya", "next": "/inbox", "csrf": token},
        follow_redirects=False,
    )
    assert ok.status_code == 303
    assert ok.headers["location"] == "/inbox"
    inbox = client.get("/inbox")
    assert inbox.status_code == 200
    assert 'data-reviewer="maya"' in inbox.text

    # Changing the name keeps the login.
    res = client.post(
        "/whoami", data={"name": "ana"}, headers={"X-CSRF-Token": token}, follow_redirects=False
    )
    assert res.status_code == 303
    assert 'data-reviewer="ana"' in client.get("/inbox").text

    # Logging out ends the session.
    out = client.post("/logout", data={"csrf": token}, follow_redirects=False)
    assert out.status_code == 303
    assert client.get("/inbox", follow_redirects=False).status_code == 303

    # A bearer token works without any cookie, and skips the CSRF check.
    bot = make_client(empty_db, token=TOKEN)
    bearer = {"Authorization": f"Bearer {TOKEN}"}
    assert bot.get("/inbox", headers=bearer).status_code == 200
    bad = {"Authorization": "Bearer nope"}
    assert bot.get("/inbox", headers=bad, follow_redirects=False).status_code == 303
    assert bot.post("/whoami", data={"name": "x"}, headers=bad).status_code == 401
    res = bot.post("/whoami", data={"name": "bot"}, headers=bearer, follow_redirects=False)
    assert res.status_code == 303

    # Exempt paths, and any Host is accepted in token mode.
    anon = make_client(empty_db, token=TOKEN)
    health = anon.get("/healthz", headers={"Host": "ui.example.com"})
    assert health.status_code == 200 and health.text == "ok"
    assert anon.get("/static/app.css").status_code == 200
    assert anon.get("/login").status_code == 200
    remote = anon.get("/inbox", headers={"Host": "ui.example.com", **bearer})
    assert remote.status_code == 200


def test_login_next_stays_local(make_client: MakeClient, empty_db: Path) -> None:
    client = make_client(empty_db, token=TOKEN)
    client.get("/login")
    token = client.cookies.get("fl_csrf")
    for target in ["//evil.example/x", "https://evil.example", "/\\evil.example", "inbox", ""]:
        res = client.post(
            "/login",
            data={"token": TOKEN, "name": "maya", "next": target, "csrf": token},
            follow_redirects=False,
        )
        assert res.status_code == 303
        assert res.headers["location"] == "/inbox", target
    res = client.post(
        "/login",
        data={"token": TOKEN, "name": "maya", "next": "/autonomy", "csrf": token},
        follow_redirects=False,
    )
    assert res.headers["location"] == "/autonomy"


def test_login_in_local_mode_redirects(make_client: MakeClient, empty_db: Path) -> None:
    client = make_client(empty_db)
    res = client.get("/login", follow_redirects=False)
    assert res.status_code == 303
    assert res.headers["location"] == "/inbox"


def test_forged_session_cookie_is_ignored(make_client: MakeClient, empty_db: Path) -> None:
    client = make_client(empty_db, token=TOKEN)
    forged = Signer(b"some-other-secret-0123456789abcdef").sign({"name": "eve", "auth": "1"})
    client.cookies.set("fl_session", forged)
    assert client.get("/inbox", follow_redirects=False).status_code == 303


def test_signer_rejects_tampering() -> None:
    signer = Signer(b"k" * 32)
    token = signer.sign({"name": "maya", "auth": "1"})
    assert signer.unsign(token) == {"name": "maya", "auth": "1"}
    body, mac = token.split(".")
    other = signer.sign({"name": "eve", "auth": "1"})
    assert signer.unsign(other.split(".")[0] + "." + mac) is None
    assert signer.unsign(body + "." + other.split(".")[1]) is None
    flipped = body[:-1] + ("A" if body[-1] != "A" else "B")
    assert signer.unsign(flipped + "." + mac) is None
    assert Signer(b"j" * 32).unsign(token) is None
    for junk in ["", ".", "abc", "a.b.c", token + ".x", "!!!.???"]:
        assert signer.unsign(junk) is None
    # Only flat string payloads round-trip.
    assert signer.unsign(signer.sign({})) == {}


def test_sanitize_reviewer() -> None:
    assert sanitize_reviewer is net_sanitize
    assert sanitize_reviewer("maya") == "maya"
    assert sanitize_reviewer("maya.k_2-x") == "maya.k_2-x"
    assert sanitize_reviewer("maya smith!") == "mayasmith"
    assert sanitize_reviewer("<script>") == "script"
    assert sanitize_reviewer("x" * 40) == "x" * 32
    assert sanitize_reviewer("") == "reviewer"
    assert sanitize_reviewer("!!! ") == "reviewer"
    assert sanitize_reviewer("ünïcode") == "ncode"
    for name in ["maya", "a" * 32, "a.b-c_d"]:
        assert REVIEWER_RE.fullmatch(name)
    for name in ["", "a" * 33, "a b", "ü"]:
        assert not REVIEWER_RE.fullmatch(name)


def test_chunked_body_over_limit_is_413(make_client: MakeClient, empty_db: Path) -> None:
    """An unauthenticated client cannot make /login buffer an unbounded chunked body."""
    client = make_client(empty_db, token=TOKEN)

    def chunks() -> Iterator[bytes]:
        for _ in range(4 * MAX_BODY // 1024):
            yield b"x" * 1024

    res = client.post(
        "/login",
        content=chunks(),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        follow_redirects=False,
    )
    assert res.status_code == 413
    declared = client.post(
        "/login",
        content=b"token=x",
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Content-Length": str(MAX_BODY + 1),
        },
        follow_redirects=False,
    )
    assert declared.status_code == 413


def test_read_form_stops_reading_at_the_limit() -> None:
    """The body is consumed chunk by chunk and abandoned as soon as it passes MAX_BODY."""
    chunk = b"x" * 1024
    total_chunks = 10_000  # 10 MiB if it were all read
    consumed = 0

    async def receive() -> Message:
        nonlocal consumed
        consumed += 1
        return {"type": "http.request", "body": chunk, "more_body": consumed < total_chunks}

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/login",
        "headers": [(b"content-type", b"application/x-www-form-urlencoded")],
        "query_string": b"",
    }

    async def run() -> None:
        await read_form(Request(scope, receive))

    with pytest.raises(HTTPException) as caught:
        asyncio.run(run())
    assert caught.value.status_code == 413
    assert consumed <= MAX_BODY // len(chunk) + 1


def test_empty_token_is_refused(cfg: FirstlineConfig, empty_db: Path) -> None:
    for token in ["", "   ", "\n"]:
        with pytest.raises(ValueError, match="token"):
            create_app(
                cfg, db_path=empty_db, default_reviewer="sam", token=token, secret=TEST_SECRET
            )


def test_login_behind_https_proxy(make_client: MakeClient, empty_db: Path) -> None:
    """A TLS-terminating proxy sends Host without a port and the browser's Origin is https."""
    client = make_client(empty_db, token=TOKEN)
    client.get("/login")
    token = client.cookies.get("fl_csrf")
    res = client.post(
        "/login",
        data={"token": TOKEN, "name": "maya", "next": "/inbox", "csrf": token},
        headers={
            "Host": "ui.example.com",
            "Origin": "https://ui.example.com",
            "Sec-Fetch-Site": "same-origin",
        },
        follow_redirects=False,
    )
    assert res.status_code == 303
    assert res.headers["location"] == "/inbox"


@pytest.mark.parametrize(
    ("host", "origin", "allowed"),
    [
        ("ui.example.com", "https://ui.example.com", True),
        ("ui.example.com", "http://ui.example.com", True),
        ("ui.example.com", "https://ui.example.com:443", True),
        ("ui.example.com:443", "https://ui.example.com", True),
        ("ui.example.com:8443", "https://ui.example.com:8443", True),
        ("ui.example.com", "https://ui.example.com:8443", False),
        ("ui.example.com:8443", "https://ui.example.com", False),
        ("ui.example.com", "https://evil.example", False),
        ("ui.example.com", "null", False),
        ("localhost:8765", "http://localhost:3000", False),
        ("localhost:8765", "http://localhost:8765", True),
    ],
)
def test_origin_must_match_host(
    make_client: MakeClient, empty_db: Path, host: str, origin: str, allowed: bool
) -> None:
    client = make_client(empty_db, token=TOKEN)
    res = client.post(
        "/whoami",
        data={"name": "maya"},
        headers={"Host": host, "Origin": origin, "Authorization": f"Bearer {TOKEN}"},
        follow_redirects=False,
    )
    assert res.status_code == (303 if allowed else 403), (host, origin)


def test_local_mode_refuses_other_local_ports(
    make_client: MakeClient, empty_db: Path, csrf: Callable[[TestClient], str]
) -> None:
    client = make_client(empty_db)
    token = csrf(client)
    res = client.post(
        "/whoami",
        data={"name": "maya", "csrf": token},
        headers={"Host": "localhost:8765", "Origin": "http://localhost:3000"},
        follow_redirects=False,
    )
    assert res.status_code == 403
