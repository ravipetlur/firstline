"""HTTP clients for ticket systems: a read-only client that cannot write, and a write client.

Both map 429 and 5xx to RetryableError and 4xx to PermanentError (404 to NotFoundError).
"""

from __future__ import annotations

from typing import Any

import httpx

from firstline.connectors.base import PermanentError, RetryableError


class WriteAttemptError(RuntimeError):
    """A read-only client was asked to send a request that could modify the remote system."""


class RateLimitedError(RetryableError):
    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class NotFoundError(PermanentError):
    """The remote resource does not exist (HTTP 404)."""


def _retry_after(response: httpx.Response) -> float | None:
    raw = response.headers.get("Retry-After")
    if raw is None:
        return None
    try:
        return max(0.0, float(raw))
    except ValueError:
        return None


def _raise_for_status(response: httpx.Response) -> None:
    status = response.status_code
    where = f"{response.request.method} {response.request.url.path}"
    if status == 429:
        raise RateLimitedError(f"rate limited: {where}", _retry_after(response))
    if status >= 500:
        raise RetryableError(f"server error {status}: {where}")
    if status == 404:
        raise NotFoundError(f"not found: {where}")
    if status >= 400:
        raise PermanentError(f"client error {status}: {where}")
    if status >= 300:
        raise PermanentError(f"unexpected redirect {status}: {where}")


class _Client(httpx.Client):
    """httpx client that reports transport failures (timeouts, connect errors) as retryable."""

    def send(self, request: httpx.Request, **kwargs: Any) -> httpx.Response:
        try:
            return super().send(request, **kwargs)
        except httpx.TransportError as exc:
            raise RetryableError(
                f"transport error on {request.method} {request.url.path}: {exc!r}"
            ) from exc


def read_only_client(
    base_url: str, auth: httpx.Auth, *, allowed_post_paths: frozenset[str]
) -> httpx.Client:
    """A client that only sends GET, plus POST to the exact paths in `allowed_post_paths`."""

    def guard(request: httpx.Request) -> None:
        if request.method == "GET":
            return
        if request.method == "POST" and request.url.path in allowed_post_paths:
            return
        raise WriteAttemptError(f"read-only client refused {request.method} {request.url.path}")

    return _Client(
        base_url=base_url,
        auth=auth,
        timeout=30.0,
        event_hooks={"request": [guard], "response": [_raise_for_status]},
    )


def write_client(base_url: str, auth: httpx.Auth) -> httpx.Client:
    return _Client(
        base_url=base_url,
        auth=auth,
        timeout=30.0,
        event_hooks={"response": [_raise_for_status]},
    )
