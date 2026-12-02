"""Types shared by the log backends: prepared queries, fetch results, error mapping, HTTP setup."""

from __future__ import annotations

import json
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol

import httpx

from firstline.config import ConfigError
from firstline.connectors.base import PermanentError, RetryableError
from firstline.connectors.http import WriteAttemptError, read_only_client
from firstline.ports.logs import LogQueryError, LogSourceError

MAX_PAGES = 20
PAGE_LIMIT = 1000
ERROR_LEVELS = frozenset({"error", "fatal", "critical", "alert", "emergency"})


@dataclass(frozen=True)
class LogRecord:
    timestamp: datetime
    message: str
    level: str | None = None


@dataclass(frozen=True)
class PreparedQuery:
    """A validated, rendered query with an aligned UTC window, ready for a backend."""

    name: str
    backend: str
    kind: str
    query: str | dict[str, Any]
    start: datetime
    end: datetime
    bucket_seconds: int
    errors_only: bool
    max_records: int
    indexes: tuple[str, ...]
    samples: int


@dataclass(frozen=True)
class FetchResult:
    records: list[LogRecord]
    bucket_counts: dict[datetime, int]
    truncated: bool = False


class LogBackend(Protocol):
    kind: str

    def fetch(self, q: PreparedQuery) -> FetchResult: ...

    def check(self, now: datetime) -> str: ...


class LogsRetryableError(RetryableError, LogSourceError):
    retryable = True

    def __init__(self, message: str = "", *, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class LogsPermanentError(PermanentError, LogSourceError):
    pass


# Shapes a response can have that the parsers do not expect: a missing key, a list where an
# object belongs, a number that is not one or does not fit (`decimal.InvalidOperation` and
# `OverflowError` are `ArithmeticError`s), a body that does not decode.
_MALFORMED = (
    KeyError,
    TypeError,
    ValueError,
    IndexError,
    AttributeError,
    ArithmeticError,
    json.JSONDecodeError,
    httpx.DecodingError,
)


@contextmanager
def backend_errors(what: str) -> Generator[None]:
    """Map every failure of building, calling or parsing a backend to the port's error types.

    Spec L2: once a query is valid, a lane sees only `LogQueryError` or `LogSourceError`. A
    missing secret, a refused write and a malformed response are permanent; a transport
    failure (`OSError`) is retryable.
    """
    try:
        yield
    except (LogSourceError, LogQueryError):
        raise
    except RetryableError as exc:
        raise LogsRetryableError(str(exc), retry_after=getattr(exc, "retry_after", None)) from exc
    except PermanentError as exc:
        raise LogsPermanentError(str(exc)) from exc
    except (ConfigError, WriteAttemptError) as exc:
        raise LogsPermanentError(str(exc)) from exc  # names an env var or a method and path
    except _MALFORMED as exc:
        raise LogsPermanentError(f"malformed response from {what}") from exc
    except OSError as exc:
        raise LogsRetryableError(f"transport failure talking to {what}") from exc


def iso_ms(moment: datetime) -> str:
    """UTC ISO 8601 with milliseconds and a `Z` suffix, as Datadog and Elasticsearch take it."""
    return moment.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def from_epoch(seconds: Any) -> datetime:
    """An aware UTC datetime; a value the platform cannot represent is a `ValueError`."""
    try:
        return datetime.fromtimestamp(seconds, UTC)
    except (OverflowError, OSError, ValueError) as exc:
        raise ValueError("timestamp out of range") from exc


def parse_time(value: Any) -> datetime:
    """ISO 8601 text or epoch milliseconds as an aware UTC datetime.

    Anything else raises `TypeError` or `ValueError`, also for times out of range, so a
    per-record parser can skip the record (ruling R22) and a count parser fails as malformed.
    """
    if isinstance(value, bool):
        raise TypeError("timestamp must be a string or a number")
    if isinstance(value, int | float):
        try:
            seconds = value / 1000
        except OverflowError as exc:
            raise ValueError("timestamp out of range") from exc
        return from_epoch(seconds)
    parsed = datetime.fromisoformat(value)
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


class HeaderAuth(httpx.Auth):
    """Adds fixed headers to every request."""

    def __init__(self, headers: Mapping[str, str]) -> None:
        self._headers = dict(headers)

    def auth_flow(self, request: httpx.Request) -> Generator[httpx.Request, httpx.Response, None]:
        request.headers.update(self._headers)
        yield request


def make_client(
    base_url: str, auth: httpx.Auth, *, allowed_post_paths: frozenset[str], timeout: float
) -> httpx.Client:
    client = read_only_client(base_url, auth, allowed_post_paths=allowed_post_paths)
    client.timeout = httpx.Timeout(timeout)
    return client
