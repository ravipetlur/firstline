"""Request security for the admin UI.

- Local mode (no token): every request's Host must be loopback, which blocks DNS rebinding.
- Token mode: a signed session cookie from `/login`, or `Authorization: Bearer <token>`.
- Named users (`ui.users`): a user's own token logs in as that person (the verified `user`);
  the shared `auth_token` logs in as a self-declared reviewer with no `user`. Only a verified
  `user` can approve fix specs (see `ui.commands.require_approver`). A session with no
  verified user never shows a `ui.users` name as its reviewer (audits would name that person).
- Every POST: no `Sec-Fetch-Site: cross-site`, an `Origin` (if sent) matching `Host`, and a
  CSRF token (form `csrf` or header `X-CSRF-Token`) equal to the `fl_csrf` cookie, checked by
  `read_form`. Requests with a valid bearer token skip the CSRF token (browsers cannot send one
  cross-site without a CORS preflight, which this app never answers).
- Security headers (CSP without inline scripts, no framing) on every response.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import secrets
from collections.abc import Mapping
from typing import Literal, cast
from urllib.parse import parse_qsl, quote, urlsplit

from starlette.exceptions import HTTPException
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import PlainTextResponse, RedirectResponse, Response
from starlette.types import ASGIApp

from firstline.ui.net import (
    REVIEWER_RE,
    host_without_port,
    is_loopback,
    sanitize_reviewer,
    unverified_name,
)

__all__ = [
    "CSRF_COOKIE",
    "REVIEWER_RE",
    "SECURITY_HEADERS",
    "SESSION_COOKIE",
    "SecurityMiddleware",
    "Signer",
    "match_user",
    "read_form",
    "sanitize_reviewer",
    "session_cookie",
]

CSRF_COOKIE = "fl_csrf"
SESSION_COOKIE = "fl_session"
CSRF_HEADER = "x-csrf-token"
MAX_BODY = 64 * 1024
EXEMPT_PATHS = ("/login", "/healthz", "/favicon.ico")
EXEMPT_PREFIXES = ("/static/",)
UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; font-src 'self'; connect-src 'self'; frame-ancestors 'none'; "
        "base-uri 'none'; form-action 'self'"
    ),
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
}
_CSRF_ALPHABET = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_")
_SIGN_CONTEXT = b"firstline.ui.session\x00"
_DEFAULT_PORTS = {"http": 80, "https": 443}


def _b64encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class Signer:
    """HMAC-SHA256 signed, flat `{str: str}` payloads: `<base64 json>.<base64 mac>`."""

    def __init__(self, secret: bytes) -> None:
        if len(secret) < 16:
            raise ValueError("session secret must be at least 16 bytes")
        self._secret = secret

    def _mac(self, body: str) -> str:
        digest = hmac.new(self._secret, _SIGN_CONTEXT + body.encode("ascii"), hashlib.sha256)
        return _b64encode(digest.digest())

    def sign(self, payload: dict[str, str]) -> str:
        body = _b64encode(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode())
        return f"{body}.{self._mac(body)}"

    def unsign(self, token: str) -> dict[str, str] | None:
        parts = token.split(".")
        if len(parts) != 2 or not parts[0] or not parts[1]:
            return None
        body, mac = parts
        try:
            expected = self._mac(body)
        except UnicodeEncodeError:
            return None
        if not hmac.compare_digest(expected.encode("ascii"), mac.encode("utf-8")):
            return None
        try:
            data: object = json.loads(_b64decode(body))
        except (ValueError, binascii.Error):
            return None
        if not isinstance(data, dict):
            return None
        result: dict[str, str] = {}
        for key, value in cast("dict[object, object]", data).items():
            if not isinstance(key, str) or not isinstance(value, str):
                return None
            result[key] = value
        return result


def match_user(users: Mapping[str, str], sent: bytes) -> str | None:
    """The user whose token is `sent`, else None.

    Compares against every user's token in constant time per comparison and never exits
    early, so timing does not reveal which names exist or which token was close.
    """
    found: str | None = None
    for name, token in users.items():
        if hmac.compare_digest(sent, token.encode()):
            found = name
    return found


def session_cookie(
    response: Response,
    request: Request,
    signer: Signer,
    *,
    name: str,
    auth: bool,
    user: str = "",
) -> None:
    """Set `fl_session` to the signed `{"name", "auth", "user"}` for this reviewer.

    `user` is the verified `ui.users` name, or empty for a shared-token or local session.
    """
    response.set_cookie(
        SESSION_COOKIE,
        signer.sign({"name": name, "auth": "1" if auth else "0", "user": user}),
        httponly=True,
        samesite="strict",
        path="/",
        secure=request.url.scheme == "https",
    )


def _valid_csrf(value: str | None) -> bool:
    return value is not None and 32 <= len(value) <= 128 and set(value) <= _CSRF_ALPHABET


def _explicit_port(netloc: str) -> int | None | Literal[False]:
    """The port written in a netloc, None when there is none, False when it is malformed."""
    try:
        return urlsplit(f"//{netloc}").port
    except ValueError:
        return False


def _same_origin(origin: str, host_header: str) -> bool:
    """`Origin` names the host in `Host`, on the same port.

    With a port in `Host` the Origin's port (written, or its scheme's default) must equal it.
    Without one (a proxy, or a default port) the Origin must use its own scheme's default
    port, so `https://ui.example.com` matches `Host: ui.example.com` behind a TLS proxy even
    though this server itself speaks plain http. `null` never matches.
    """
    try:
        parts = urlsplit(origin)
    except ValueError:
        return False
    if parts.scheme not in _DEFAULT_PORTS or not parts.netloc:
        return False
    if host_without_port(parts.netloc) != host_without_port(host_header):
        return False
    origin_port = _explicit_port(parts.netloc)
    host_port = _explicit_port(host_header.strip())
    if origin_port is False or host_port is False:
        return False
    effective = origin_port if origin_port is not None else _DEFAULT_PORTS[parts.scheme]
    if host_port is not None:
        return effective == host_port
    return effective == _DEFAULT_PORTS[parts.scheme]


def _with_headers(response: Response) -> Response:
    for name, value in SECURITY_HEADERS.items():
        response.headers[name] = value
    return response


class SecurityMiddleware(BaseHTTPMiddleware):
    """Host check, authentication, cross-site POST refusal, CSRF cookie, security headers.

    Sets `request.state.reviewer` (bare name; a verified user's own name; never another
    `ui.users` name without that user's login), `request.state.user`
    (the verified `ui.users` name or None), `request.state.csrf` (the token pages embed),
    `request.state.bearer` (a valid bearer token was sent) and `request.state.session_auth`
    (the session cookie carries a login).
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        token: str | None,
        signer: Signer,
        default_reviewer: str,
        users: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__(app)
        if token is not None and not token.strip():
            raise ValueError("ui auth token is empty; set it or run without one (localhost only)")
        self._token = token
        self._users = dict(users or {})
        self._signer = signer
        self._default_reviewer = sanitize_reviewer(default_reviewer)

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        host_header = request.headers.get("host", "")
        if self._token is None and not is_loopback(host_without_port(host_header)):
            return _with_headers(PlainTextResponse("Host not allowed", status_code=400))

        cookie = request.cookies.get(CSRF_COOKIE)
        fresh_csrf = None if _valid_csrf(cookie) else secrets.token_urlsafe(32)
        csrf = fresh_csrf or cookie or ""
        session = self._session(request)
        bearer, bearer_user = self._bearer(request)
        name = session.get("name", "") if session else ""
        session_user = session.get("user", "") if session else ""
        authed = bool(session and session.get("auth") == "1")
        user = bearer_user or (session_user if authed and session_user in self._users else None)
        request.state.csrf = csrf
        request.state.bearer = bearer
        request.state.session_auth = authed
        request.state.user = user
        request.state.reviewer = user or unverified_name(
            name if REVIEWER_RE.fullmatch(name) else self._default_reviewer, self._users
        )

        response = self._refusal(request, host_header)
        if response is None:
            response = await call_next(request)
        if fresh_csrf is not None:
            response.set_cookie(
                CSRF_COOKIE,
                fresh_csrf,
                httponly=True,
                samesite="strict",
                path="/",
                secure=request.url.scheme == "https",
            )
        return _with_headers(response)

    def _session(self, request: Request) -> dict[str, str] | None:
        raw = request.cookies.get(SESSION_COOKIE)
        return self._signer.unsign(raw) if raw else None

    def _bearer(self, request: Request) -> tuple[bool, str | None]:
        """Whether a valid bearer token was sent, and the user it names (None: shared token)."""
        scheme, _, value = request.headers.get("authorization", "").partition(" ")
        sent = value.strip().encode()
        if scheme.lower() != "bearer" or not sent:
            return False, None
        user = match_user(self._users, sent)
        shared = self._token is not None and hmac.compare_digest(sent, self._token.encode())
        return (user is not None or shared), user

    def _refusal(self, request: Request, host_header: str) -> Response | None:
        """The early response for a request that may not proceed, else None."""
        method = request.method.upper()
        if method in UNSAFE_METHODS:
            if request.headers.get("sec-fetch-site", "").lower() == "cross-site":
                return PlainTextResponse("Cross-site request refused", status_code=403)
            origin = request.headers.get("origin")
            if origin is not None and not _same_origin(origin, host_header):
                return PlainTextResponse("Cross-origin request refused", status_code=403)
        if self._token is None or self._exempt(request.url.path):
            return None
        if request.state.bearer or request.state.session_auth:
            return None
        if method in ("GET", "HEAD"):
            target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
            return RedirectResponse(f"/login?next={quote(target, safe='/')}", status_code=303)
        return PlainTextResponse("Login required", status_code=401)

    @staticmethod
    def _exempt(path: str) -> bool:
        return path in EXEMPT_PATHS or path.startswith(EXEMPT_PREFIXES)


async def _read_body(request: Request) -> bytes:
    """The request body, refused with 413 as soon as it passes `MAX_BODY`.

    Reads the stream chunk by chunk with a running total, so a chunked body without a
    `Content-Length` cannot make the process buffer more than the limit.
    """
    declared = request.headers.get("content-length")
    if declared is not None and (not declared.isdigit() or int(declared) > MAX_BODY):
        raise HTTPException(413, "Request body too large.")
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > MAX_BODY:
            raise HTTPException(413, "Request body too large.")
        chunks.append(chunk)
    return b"".join(chunks)


def _form_value(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str | int | float):
        return str(value)
    if value is None:
        return ""
    raise HTTPException(400, "Form values must be text.")


async def read_form(request: Request) -> dict[str, str]:
    """The POST body as `{name: value}` (urlencoded or JSON), after the CSRF check.

    The token comes from form field `csrf` or header `X-CSRF-Token` and must equal the
    `fl_csrf` cookie (constant-time). A valid bearer token skips the check. Raises
    `HTTPException(403)` on failure, 400/413/415 on a malformed, oversized or unknown body.
    """
    body = await _read_body(request)
    ctype = request.headers.get("content-type", "").split(";")[0].strip().lower()
    form: dict[str, str] = {}
    if ctype == "application/json":
        try:
            data: object = json.loads(body or b"{}")
        except ValueError:
            raise HTTPException(400, "Request body is not valid JSON.") from None
        if not isinstance(data, dict):
            raise HTTPException(400, "Request body must be a JSON object.")
        for key, value in cast("dict[object, object]", data).items():
            form[str(key)] = _form_value(value)
    elif ctype in ("application/x-www-form-urlencoded", ""):
        try:
            text = body.decode("utf-8")
            pairs = parse_qsl(text, keep_blank_values=True, max_num_fields=200)
        except (UnicodeDecodeError, ValueError):
            raise HTTPException(400, "Request body is not a valid form.") from None
        form = dict(pairs)
    else:
        raise HTTPException(415, "Send the form as urlencoded or JSON.")

    sent = form.pop("csrf", "") or request.headers.get(CSRF_HEADER, "")
    if not getattr(request.state, "bearer", False):
        cookie = request.cookies.get(CSRF_COOKIE)
        if cookie is None or not _valid_csrf(cookie) or not sent:
            raise HTTPException(403, "The form expired or came from another site. Reload.")
        if not hmac.compare_digest(sent.encode(), cookie.encode()):
            raise HTTPException(403, "The form expired or came from another site. Reload.")
    return form
