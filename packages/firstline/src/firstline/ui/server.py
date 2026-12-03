"""The admin UI application: routes, page rendering and per-request database access.

Every page goes through `render`, which adds the status strip; every database read or write
goes through `db_call`, which runs it on a worker thread with its own short-lived connection
and turns a locked database into HTTP 503.
"""

from __future__ import annotations

import hmac
import mimetypes
import secrets
import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from importlib import resources
from pathlib import Path
from typing import Any, cast
from urllib.parse import quote, urlsplit

import uvicorn
from jinja2 import Environment, PackageLoader, StrictUndefined
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import (
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
)
from starlette.routing import BaseRoute, Mount, Route
from starlette.staticfiles import StaticFiles

from firstline.autonomy import MODE_CAPS, ActionKind, Mode
from firstline.clock import utcnow
from firstline.config import FirstlineConfig
from firstline.eval.agreement import pct, pct1_floor
from firstline.ui import db
from firstline.ui.commands import (
    NAME_TAKEN,
    Refused,
    approve_draft_pr,
    approve_spec,
    change_mode,
    record_label,
    reject_spec,
    set_kill,
    whoami,
    withdraw_spec,
)
from firstline.ui.filters import age_tag, clock, short_rev, time_tag, usd
from firstline.ui.kinds import kind_label, kind_short
from firstline.ui.net import check_ui_tokens, name_taken
from firstline.ui.queries.autonomy import AutonomyRow, autonomy_rows
from firstline.ui.queries.fixes import SpecItem, approver_refusal, draft_pr_mode
from firstline.ui.queries.inbox import (
    InboxItem,
    ReviewSession,
    inbox_queue,
    pending_count,
    receipt_text,
    review_session,
    stays_queued,
)
from firstline.ui.queries.metrics import read_metrics
from firstline.ui.queries.spend import spend_report
from firstline.ui.queries.status import read_status
from firstline.ui.queries.timeline import (
    TICKET_LIMIT,
    TicketRow,
    Timeline,
    find_ticket,
    ticket_count,
    ticket_list,
    timeline,
)
from firstline.ui.security import (
    SESSION_COOKIE,
    SecurityMiddleware,
    Signer,
    match_user,
    read_form,
    sanitize_reviewer,
    session_cookie,
)

BUSY = "Database busy, try again."
HOME = "/inbox"
MAX_ID = 2**63  # SQLite integers are 64-bit
VIEWS: dict[str, str] = {
    "inbox": "Review Inbox",
    "tickets": "Tickets",
    "autonomy": "Autonomy",
    "metrics": "Metrics",
    "spend": "Spend",
}
_FRIENDLY_ERRORS = {
    404: "Nothing lives at this address.",
    405: "That action is not available here.",
}

mimetypes.add_type("font/woff2", ".woff2")


@dataclass(frozen=True)
class UIContext:
    cfg: FirstlineConfig
    db_path: Path
    clock: Callable[[], datetime]
    templates: Environment
    signer: Signer
    token: str | None
    default_reviewer: str
    users: Mapping[str, str]


def ctx(request: Request) -> UIContext:
    """The app's `UIContext` (set once by `create_app`)."""
    return cast(UIContext, request.app.state.ctx)


def wants_json(request: Request) -> bool:
    return "application/json" in request.headers.get("accept", "")


def view_of(path: str) -> str:
    """The view a path belongs to: `/tickets/jira/SUP-1` -> `tickets`; unknown -> ``."""
    first = path.strip("/").split("/", 1)[0]
    return first if first in VIEWS else ""


async def db_call[T](request: Request, fn: Callable[[sqlite3.Connection], T]) -> T:
    """Run `fn` on a worker thread with a fresh connection, closed afterwards.

    A locked or busy database (the engine holding the write lock past the busy timeout)
    becomes `HTTPException(503, "Database busy, try again.")`, never a 500 or a hang.
    """
    path = ctx(request).db_path

    def run() -> T:
        conn = db.connect(path)
        try:
            return fn(conn)
        finally:
            conn.close()

    try:
        return await run_in_threadpool(run)
    except sqlite3.OperationalError as exc:
        text = str(exc).lower()
        if "locked" in text or "busy" in text:
            raise HTTPException(503, BUSY, headers={"Retry-After": "1"}) from exc
        raise


def _sign_in_href(request: Request) -> str | None:
    """`/login?next=<this page>` when a person could sign in with their own token here: named
    logins exist and this session is not signed in."""
    if getattr(request.state, "session_auth", False) or getattr(request.state, "bearer", False):
        return None
    if not ctx(request).users or request.url.path == "/login":
        return None
    target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
    return f"/login?next={quote(safe_next(target), safe='/')}"


def _base_context(request: Request) -> dict[str, Any]:
    return {
        "csrf": getattr(request.state, "csrf", ""),
        "reviewer": getattr(request.state, "reviewer", ""),
        "view": view_of(request.url.path),
        "signed_in": bool(getattr(request.state, "session_auth", False)),
        "sign_in_href": _sign_in_href(request),
    }


def _page(
    request: Request, template: str, context: dict[str, Any], *, status_code: int = 200
) -> HTMLResponse:
    """A page without the status strip (login, errors): no database access."""
    html = (
        ctx(request)
        .templates.get_template(template)
        .render({**_base_context(request), "killed": False, **context})
    )
    return HTMLResponse(html, status_code=status_code, headers={"Cache-Control": "no-store"})


async def render(
    request: Request, template: str, context: dict[str, Any], *, status_code: int = 200
) -> HTMLResponse:
    """Render a view inside the shell. Adds `status`, `view`, `csrf`, `reviewer`, `killed`
    (and `now`) to the context; `context` may set `view` itself."""
    c = ctx(request)
    now = c.clock()
    status = await db_call(request, lambda conn: read_status(conn, c.cfg, now))
    page = {
        **_base_context(request),
        **context,
        "status": status,
        "killed": status.kill.on,
        "now": now,
        "csrf": getattr(request.state, "csrf", ""),
        "reviewer": getattr(request.state, "reviewer", ""),
    }
    html = c.templates.get_template(template).render(page)
    return HTMLResponse(html, status_code=status_code, headers={"Cache-Control": "no-store"})


def safe_next(target: str | None) -> str:
    """A same-site path to return to after login; anything else goes to the inbox."""
    if not target or not target.startswith("/") or target.startswith("//"):
        return HOME
    if "\\" in target or any(ch.isspace() or not ch.isprintable() for ch in target):
        return HOME
    parts = urlsplit(target)
    return HOME if parts.scheme or parts.netloc else target


async def _http_error(request: Request, exc: Exception) -> Response:
    error = exc if isinstance(exc, HTTPException) else HTTPException(500)
    detail = str(error.detail)
    if detail == HTTPException(error.status_code).detail:
        detail = _FRIENDLY_ERRORS.get(error.status_code, detail)
    if wants_json(request):
        return JSONResponse(
            {"ok": False, "error": detail}, status_code=error.status_code, headers=error.headers
        )
    response = _page(
        request,
        "error.html",
        {"code": error.status_code, "message": detail},
        status_code=error.status_code,
    )
    for name, value in (error.headers or {}).items():
        response.headers[name] = value
    return response


# --- endpoints -------------------------------------------------------------------------


async def home(request: Request) -> Response:
    return RedirectResponse(HOME, status_code=303)


async def placeholder(request: Request) -> Response:
    """Temporary body for views a later build step fills in."""
    return await render(request, "placeholder.html", {})


def _reviewer(request: Request) -> str:
    return str(getattr(request.state, "reviewer", ""))


def _user(request: Request) -> str | None:
    """The verified `ui.users` name for this request, or None."""
    user = getattr(request.state, "user", None)
    return user if isinstance(user, str) and user else None


def _receipt(session: ReviewSession, pending: int) -> str | None:
    """The receipt once the queue is empty and this session labelled something."""
    return receipt_text(session) if pending == 0 and session.reviewed else None


async def inbox(request: Request) -> Response:
    return await _inbox_page(request)


async def _inbox_page(
    request: Request, *, error: str | None = None, status_code: int = 200
) -> HTMLResponse:
    """The Review Inbox: the pending queue (proposals and fix specs, details rendered in), the
    HUD or the receipt."""
    c = ctx(request)
    now = c.clock()
    reviewer = _reviewer(request)

    def read(
        conn: sqlite3.Connection,
    ) -> tuple[list[InboxItem | SpecItem], int, ReviewSession, Mode]:
        mode = draft_pr_mode(conn, c.cfg)
        entries, total = inbox_queue(conn, keep_openable=mode is Mode.SUGGEST)
        return entries, total, review_session(conn, reviewer, now), mode

    entries, total, session, pr_mode = await db_call(request, read)
    context = {
        "view": "inbox",
        "entries": entries,
        "specs": sum(1 for entry in entries if entry.is_spec),
        "total": total,
        "session": session,
        "elapsed_s": session.elapsed_s(now),
        "receipt": _receipt(session, total),
        "error": error,
        "fix": _fix_context(request, pr_mode),
    }
    return await render(request, "inbox.html", context, status_code=status_code)


def _fix_context(request: Request, pr_mode: Mode) -> dict[str, Any]:
    """What the fix lane controls need: who may act (and why not), the mode a click opens
    in, and the build cap an approval spends up to."""
    c = ctx(request)
    user = _user(request)
    return {
        "why": approver_refusal(user, c.cfg, bool(c.users)),
        "user": user,
        "pr_mode": pr_mode,
        "build_cap": c.cfg.lanes.fix.max_usd_per_build,
    }


async def tickets(request: Request) -> Response:
    """The tickets list: newest activity first, at most 200."""

    def read(conn: sqlite3.Connection) -> tuple[list[TicketRow], int]:
        return ticket_list(conn, limit=TICKET_LIMIT), ticket_count(conn)

    rows, total = await db_call(request, read)
    return await render(request, "tickets.html", {"tickets": rows, "total": total})


async def ticket_find(request: Request) -> Response:
    """`/tickets/find?key=`: the newest ticket with that key (any case), or a 404 page."""
    key = request.query_params.get("key", "").strip()
    found = await db_call(request, lambda conn: find_ticket(conn, key)) if key else None
    if found is None:
        raise HTTPException(404, f"No ticket {key} in this database.")
    source, name = found
    return RedirectResponse(f"/tickets/{quote(source, safe='')}/{quote(name, safe='/')}", 303)


async def ticket_timeline(request: Request) -> Response:
    source = str(request.path_params["source"])
    key = str(request.path_params["key"])
    return await _timeline_page(request, source, key)


async def _timeline_page(
    request: Request,
    source: str,
    key: str,
    *,
    error: str | None = None,
    status_code: int = 200,
) -> HTMLResponse:
    """One ticket's timeline, with the fix controls an approver may use on it."""
    c = ctx(request)

    def read(conn: sqlite3.Connection) -> tuple[Timeline | None, Mode]:
        return timeline(conn, source, key), draft_pr_mode(conn, c.cfg)

    found, pr_mode = await db_call(request, read)
    if found is None:
        raise HTTPException(404, f"No ticket {key} in this database.")
    context = {"tl": found, "fix": _fix_context(request, pr_mode), "error": error}
    return await render(request, "timeline.html", context, status_code=status_code)


def _back(form: Mapping[str, str]) -> tuple[str, str] | None:
    """The ticket a timeline form came from (`back_source`, `back_key`), to answer there."""
    source = form.get("back_source", "").strip()
    key = form.get("back_key", "").strip()
    if not source or not key or len(source) > 64 or len(key) > 256:
        return None
    if any(not ch.isprintable() or ch.isspace() for ch in source + key):
        return None
    return source, key


def _ticket_href(source: str, key: str) -> str:
    return f"/tickets/{quote(source, safe='')}/{quote(key, safe='/')}"


async def _fix_refused(request: Request, back: tuple[str, str] | None, exc: Refused) -> Response:
    """A refused fix command: JSON for the script, else the page the form came from."""
    if wants_json(request):
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=409)
    if back is not None:
        return await _timeline_page(request, *back, error=str(exc), status_code=409)
    return await _inbox_page(request, error=str(exc), status_code=409)


async def post_review(request: Request) -> Response:
    """`POST /reviews` (`outbox_id`, `label`, optional `reason`): label one proposal.

    JSON callers get the new queue depth and session; forms are sent back to the inbox.
    """
    form = await read_form(request)
    c = ctx(request)
    reviewer = _reviewer(request)
    user = _user(request)
    try:
        outbox_id = int(form.get("outbox_id", "").strip())
    except ValueError:
        outbox_id = 0
    if not 0 < outbox_id < MAX_ID:
        raise HTTPException(400, "Pick a proposal to label.")
    label = form.get("label", "").strip()
    reason = form.get("reason", "").strip() or None

    def write(conn: sqlite3.Connection) -> tuple[int, ReviewSession, bool]:
        record_label(
            conn,
            outbox_id=outbox_id,
            label=label,
            reason=reason,
            reviewer=reviewer,
            clock=c.clock,
            cfg=c.cfg,
            user=user,
        )
        # A built change waiting for its "Open draft PR" click stays in the queue.
        kept = stays_queued(
            conn, outbox_id, keep_openable=draft_pr_mode(conn, c.cfg) is Mode.SUGGEST
        )
        return pending_count(conn), review_session(conn, reviewer, c.clock()), kept

    try:
        pending, session, kept = await db_call(request, write)
    except Refused as exc:
        if wants_json(request):
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=409)
        return await _inbox_page(request, error=str(exc), status_code=409)
    if not wants_json(request):
        return RedirectResponse("/inbox", status_code=303)
    return JSONResponse(_queue_json(pending, session, kept=kept))


def _queue_json(pending: int, session: ReviewSession, *, kept: bool = False) -> dict[str, Any]:
    """The queue depth and the reviewer's session, for the inbox script after a change.
    `kept`: the item stays in the queue (a labelled built change waiting for its PR click)."""
    return {
        "ok": True,
        "kept": kept,
        "pending": pending,
        "session": {
            "reviewed": session.reviewed,
            "useful": session.useful,
            "started_at": session.started_at,
            "last_at": session.last_at,
            "duration": clock(session.duration_s),
            "receipt": _receipt(session, pending),
        },
    }


def _path_id(request: Request, name: str) -> int:
    value = int(request.path_params[name])
    if not 0 < value < MAX_ID:
        raise HTTPException(404, "Nothing lives at this address.")
    return value


async def _decide(request: Request, decision: str) -> Response:
    """`POST /fixes/{spec_id}/approve` and `/reject` (optional `reason`): an approver's
    decision on a pending spec. Answers like `POST /reviews`."""
    form = await read_form(request)
    spec_id = _path_id(request, "spec_id")
    c = ctx(request)
    user = _user(request)
    reviewer = _reviewer(request)
    reason = form.get("reason")

    def write(conn: sqlite3.Connection) -> tuple[int, ReviewSession]:
        if decision == "approve":
            approve_spec(conn, c.cfg, spec_id=spec_id, user=user, clock=c.clock)
        else:
            reject_spec(conn, c.cfg, spec_id=spec_id, user=user, reason=reason, clock=c.clock)
        return pending_count(conn), review_session(conn, reviewer, c.clock())

    try:
        pending, session = await db_call(request, write)
    except Refused as exc:
        if wants_json(request):
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=409)
        return await _inbox_page(request, error=str(exc), status_code=409)
    if not wants_json(request):
        return RedirectResponse("/inbox", status_code=303)
    return JSONResponse(_queue_json(pending, session))


async def post_approve(request: Request) -> Response:
    return await _decide(request, "approve")


async def post_reject(request: Request) -> Response:
    return await _decide(request, "reject")


async def post_open_pr(request: Request) -> Response:
    """`POST /fixes/pr/{outbox_id}/open`: an approver's "Open draft PR" click on a built
    change waiting in `suggest` (from the inbox, or from a ticket's timeline: `back_source`
    and `back_key` answer there). The PR opens when the worker runs the `fix_pr` job."""
    form = await read_form(request)
    outbox_id = _path_id(request, "outbox_id")
    c = ctx(request)
    user = _user(request)
    back = _back(form)

    def write(conn: sqlite3.Connection) -> None:
        approve_draft_pr(conn, c.cfg, outbox_id=outbox_id, user=user, clock=c.clock)

    try:
        await db_call(request, write)
    except Refused as exc:
        return await _fix_refused(request, back, exc)
    if not wants_json(request):
        return RedirectResponse(_ticket_href(*back) if back else "/inbox", status_code=303)
    return JSONResponse({"ok": True, "outbox_id": outbox_id, "approver": user})


async def post_withdraw(request: Request) -> Response:
    """`POST /fixes/{spec_id}/withdraw` (optional `reason`): an approver withdraws a spec that
    cannot or should not go on, freeing its ticket. Answers like `POST /reviews`, or back on
    the timeline it came from (`back_source`, `back_key`)."""
    form = await read_form(request)
    spec_id = _path_id(request, "spec_id")
    c = ctx(request)
    user = _user(request)
    reviewer = _reviewer(request)
    reason = form.get("reason")
    back = _back(form)

    def write(conn: sqlite3.Connection) -> tuple[int, ReviewSession]:
        withdraw_spec(conn, c.cfg, spec_id=spec_id, user=user, reason=reason, clock=c.clock)
        return pending_count(conn), review_session(conn, reviewer, c.clock())

    try:
        pending, session = await db_call(request, write)
    except Refused as exc:
        return await _fix_refused(request, back, exc)
    if not wants_json(request):
        return RedirectResponse(_ticket_href(*back) if back else "/inbox", status_code=303)
    return JSONResponse(_queue_json(pending, session))


async def autonomy(request: Request) -> Response:
    return await _autonomy_page(request)


async def _autonomy_page(
    request: Request, *, error: str | None = None, status_code: int = 200
) -> HTMLResponse:
    """The Autonomy screen: one row per action kind, then the kill switch panel."""
    c = ctx(request)
    rows: list[AutonomyRow] = await db_call(request, lambda conn: autonomy_rows(conn, c.cfg))
    return await render(
        request, "autonomy.html", {"rows": rows, "error": error}, status_code=status_code
    )


async def metrics(request: Request) -> Response:
    """Review agreement per kind, per reviewer, and the latest reasons proposals were wrong."""
    c = ctx(request)
    found = await db_call(request, lambda conn: read_metrics(conn, c.cfg))
    return await render(request, "metrics.html", {"m": found})


async def spend(request: Request) -> Response:
    """Spend against the day and month caps, and by day, lane and model."""
    c = ctx(request)
    report = await db_call(request, lambda conn: spend_report(conn, c.cfg.llm.budget, c.clock()))
    return await render(request, "spend.html", {"report": report})


async def post_autonomy(request: Request) -> Response:
    """`POST /autonomy/{kind}` (`mode`): move one action kind to a mode, or say why not."""
    form = await read_form(request)
    try:
        kind = ActionKind(str(request.path_params["kind"]))
    except ValueError:
        raise HTTPException(404, "No such action kind.") from None
    try:
        target = Mode(form.get("mode", "").strip())
    except ValueError:
        raise HTTPException(400, "Pick one of off, shadow, suggest or auto.") from None
    c = ctx(request)
    reviewer = _reviewer(request)
    user = _user(request)

    def write(conn: sqlite3.Connection) -> None:
        change_mode(conn, c.cfg, kind=kind, target=target, reviewer=reviewer, user=user)

    try:
        await db_call(request, write)
    except Refused as exc:
        if wants_json(request):
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=409)
        return await _autonomy_page(request, error=str(exc), status_code=409)
    if wants_json(request):
        return JSONResponse({"ok": True, "kind": kind.value, "mode": target.value})
    return RedirectResponse("/autonomy", status_code=303)


def _referer_path(request: Request) -> str:
    """The path of a same-origin `Referer`, else `/autonomy`."""
    fallback = "/autonomy"
    parts = urlsplit(request.headers.get("referer", ""))
    path = parts.path
    if parts.netloc != request.url.netloc or not path.startswith("/") or path.startswith("//"):
        return fallback
    if "\\" in path or any(ch.isspace() or not ch.isprintable() for ch in path):
        return fallback
    return path


async def post_kill(request: Request) -> Response:
    """`POST /kill` (`state=on|off`, `confirm`): engage the kill switch, or resume writing."""
    form = await read_form(request)
    state = form.get("state", "").strip()
    if state not in ("on", "off"):
        raise HTTPException(400, "state must be on or off.")
    c = ctx(request)
    reviewer = _reviewer(request)
    on = state == "on"
    confirm = form.get("confirm")

    def write(conn: sqlite3.Connection) -> None:
        set_kill(conn, c.cfg, on=on, confirm=confirm, reviewer=reviewer)

    try:
        await db_call(request, write)
    except Refused as exc:
        if wants_json(request):
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=409)
        return await _autonomy_page(request, error=str(exc), status_code=409)
    if wants_json(request):
        return JSONResponse({"ok": True, "on": on})
    return RedirectResponse(_referer_path(request), status_code=303)


def _login_enabled(c: UIContext) -> bool:
    """A login exists when there is a shared token or any named user."""
    return c.token is not None or bool(c.users)


async def login_page(request: Request) -> Response:
    c = ctx(request)
    target = safe_next(request.query_params.get("next"))
    if not _login_enabled(c) or request.state.session_auth:
        return RedirectResponse(target, status_code=303)
    return _page(
        request, "login.html", {"next": target, "error": None, "name": request.state.reviewer}
    )


async def login_submit(request: Request) -> Response:
    c = ctx(request)
    form = await read_form(request)
    target = safe_next(form.get("next"))
    if not _login_enabled(c):
        return RedirectResponse(target, status_code=303)
    sent = form.get("token", "").strip().encode()
    user = match_user(c.users, sent) if sent else None
    shared = c.token is not None and bool(sent) and hmac.compare_digest(sent, c.token.encode())
    if user is None and not shared:
        context = {"next": target, "error": "Wrong token.", "name": form.get("name", "")}
        return _page(request, "login.html", context, status_code=401)
    # A user's token names them; only the shared token lets the person type a name, and never
    # a named login's (audits would show ui:<that person>).
    name = user or sanitize_reviewer(form.get("name") or c.default_reviewer)
    if user is None and name_taken(name, c.users):
        context = {"next": target, "error": NAME_TAKEN, "name": ""}
        return _page(request, "login.html", context, status_code=400)
    response = RedirectResponse(target, status_code=303)
    session_cookie(response, request, c.signer, name=name, auth=True, user=user or "")
    return response


async def logout(request: Request) -> Response:
    await read_form(request)
    response = RedirectResponse(
        "/login" if ctx(request).token is not None else HOME, status_code=303
    )
    response.delete_cookie(SESSION_COOKIE, path="/", httponly=True, samesite="strict")
    return response


async def set_reviewer(request: Request) -> Response:
    """`POST /whoami` (`name`): keep a new display name in the session.

    The verified `user` is carried over unchanged (a named login keeps its own name). A session
    without one may not take a `ui.users` name.
    """
    form = await read_form(request)
    taken = () if _user(request) else tuple(ctx(request).users)
    try:
        name = whoami(form.get("name", ""), taken=taken)
    except Refused as exc:
        raise HTTPException(400, str(exc)) from exc
    response = RedirectResponse(HOME, status_code=303)
    session_cookie(
        response,
        request,
        ctx(request).signer,
        name=name,
        auth=request.state.session_auth,
        user=_user(request) or "",
    )
    return response


async def healthz(request: Request) -> Response:
    return PlainTextResponse("ok")


async def favicon(request: Request) -> Response:
    """`/favicon.ico` for clients that ask for it by habit: the same SVG pages link to."""
    icon = resources.files("firstline.ui").joinpath("static/favicon.svg").read_bytes()
    return Response(icon, media_type="image/svg+xml", headers={"Cache-Control": "max-age=86400"})


def routes() -> list[BaseRoute]:
    """The routing table. Later views replace their placeholder entry here."""
    return [
        Route("/", home, methods=["GET"]),
        Route("/inbox", inbox, methods=["GET"]),
        Route("/reviews", post_review, methods=["POST"]),
        Route("/fixes/{spec_id:int}/approve", post_approve, methods=["POST"]),
        Route("/fixes/{spec_id:int}/reject", post_reject, methods=["POST"]),
        Route("/fixes/{spec_id:int}/withdraw", post_withdraw, methods=["POST"]),
        Route("/fixes/pr/{outbox_id:int}/open", post_open_pr, methods=["POST"]),
        Route("/tickets", tickets, methods=["GET"]),
        Route("/tickets/find", ticket_find, methods=["GET"]),
        Route("/tickets/{source}/{key:path}", ticket_timeline, methods=["GET"]),
        Route("/autonomy", autonomy, methods=["GET"]),
        Route("/autonomy/{kind}", post_autonomy, methods=["POST"]),
        Route("/kill", post_kill, methods=["POST"]),
        Route("/metrics", metrics, methods=["GET"]),
        Route("/spend", spend, methods=["GET"]),
        Route("/login", login_page, methods=["GET"]),
        Route("/login", login_submit, methods=["POST"]),
        Route("/logout", logout, methods=["POST"]),
        Route("/whoami", set_reviewer, methods=["POST"]),
        Route("/healthz", healthz, methods=["GET"]),
        Route("/favicon.ico", favicon, methods=["GET"]),
        Mount("/static", app=StaticFiles(packages=[("firstline.ui", "static")]), name="static"),
    ]


def _templates() -> Environment:
    env = Environment(
        loader=PackageLoader("firstline.ui", "templates"),
        autoescape=True,
        undefined=StrictUndefined,
        trim_blocks=True,
        lstrip_blocks=True,
    )
    env.filters.update(
        usd=usd, clock=clock, time=time_tag, ago=age_tag, pct=pct, pct1=pct1_floor, rev=short_rev
    )
    shared: dict[str, Any] = {
        "VIEWS": VIEWS,
        "kind_short": kind_short,
        "kind_label": kind_label,
        "MODES": list(Mode),
        "MODE_CAPS": MODE_CAPS,
        "HOME": HOME,
    }
    env.globals.update(shared)
    return env


def create_app(
    cfg: FirstlineConfig,
    *,
    db_path: Path,
    default_reviewer: str,
    token: str | None = None,
    clock: Callable[[], datetime] = utcnow,
    secret: bytes | None = None,
    users: Mapping[str, str] | None = None,
) -> Starlette:
    """The admin UI app. Migrates `db_path` once; `secret` defaults to a per-process random
    key, so sessions end when the server restarts.

    `users` maps each `ui.users` name to its resolved login token.

    Raises `ValueError` for an empty or blank `token` (an env var set to ""): it would let
    anyone log in with an empty field. The same goes for an empty user token, two users with
    one token, or a user token equal to `token`.
    """
    if token is not None and not token.strip():
        raise ValueError("ui.auth_token resolved to an empty token; refusing to start")
    named = {name: tok.strip() for name, tok in (users or {}).items()}
    check_ui_tokens(token, named)
    db.ensure_schema(Path(db_path))
    signer = Signer(secret if secret is not None else secrets.token_bytes(32))
    reviewer = sanitize_reviewer(default_reviewer)
    app = Starlette(
        routes=routes(),
        middleware=[
            Middleware(
                SecurityMiddleware,
                token=token,
                signer=signer,
                default_reviewer=reviewer,
                users=named,
            )
        ],
        exception_handlers={HTTPException: _http_error},
    )
    app.state.ctx = UIContext(
        cfg=cfg,
        db_path=Path(db_path),
        clock=clock,
        templates=_templates(),
        signer=signer,
        token=token,
        default_reviewer=reviewer,
        users=named,
    )
    return app


def serve(app: Starlette, *, host: str, port: int) -> None:
    """Run the app with uvicorn (no Server header; proxy headers are not trusted)."""
    uvicorn.run(app, host=host, port=port, server_header=False, proxy_headers=False)
