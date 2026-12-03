"""Host and reviewer-name checks (stdlib only: usable without the `[ui]` extra)."""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Collection, Mapping

from firstline.config import REVIEWER_RE as REVIEWER_RE

DEFAULT_REVIEWER = "reviewer"
_NOT_REVIEWER_CHAR = re.compile(r"[^A-Za-z0-9._-]")
_MAX_REVIEWER = 32


def host_without_port(host_header: str) -> str:
    """The host part of a `Host` header, lowercased. IPv6 literals keep their brackets."""
    host = host_header.strip().lower()
    if host.startswith("["):
        end = host.find("]")
        return host[: end + 1] if end != -1 else host
    if host.count(":") == 1:
        return host.split(":", 1)[0]
    return host


def is_loopback(host: str) -> bool:
    """True for `localhost`, `127.0.0.0/8` and `::1` (bracketed or not); no port allowed."""
    name = host.strip().lower()
    if name.startswith("[") and name.endswith("]"):
        name = name[1:-1]
    if name == "localhost":
        return True
    try:
        return ipaddress.ip_address(name).is_loopback
    except ValueError:
        return False


def sanitize_reviewer(name: str) -> str:
    """Keep only `[A-Za-z0-9._-]`, at most 32 characters; `reviewer` when nothing is left."""
    cleaned = _NOT_REVIEWER_CHAR.sub("", name)[:_MAX_REVIEWER]
    return cleaned or DEFAULT_REVIEWER


def name_taken(name: str, users: Collection[str]) -> bool:
    """`name` is a `ui.users` name (ignoring case): only that person's own login may use it."""
    folded = name.casefold()
    return any(folded == user.casefold() for user in users)


def unverified_name(name: str, users: Collection[str]) -> str:
    """The reviewer name for a session that names no verified user: `name`, unless it is a
    `ui.users` name, which only that person's own login may show."""
    if not name_taken(name, users):
        return name
    for fallback in (DEFAULT_REVIEWER, "unverified", "guest"):
        if not name_taken(fallback, users):
            return fallback
    return "-"


def check_ui_tokens(auth_token: str | None, users: Mapping[str, str]) -> None:
    """Refuse empty user tokens, two users with one token, or a user token equal to the shared
    one: each would let one secret log in as someone else. Messages name users, never tokens.
    """
    seen: dict[str, str] = {}
    for name, token in users.items():
        if not token.strip():
            raise ValueError(f"ui.users.{name}: the login token is empty; refusing to start")
        if auth_token is not None and token == auth_token:
            raise ValueError(f"ui.users.{name} has the same token as ui.auth_token")
        if token in seen:
            raise ValueError(f"ui.users {seen[token]} and {name} share one login token")
        seen[token] = name
