"""The LogSource port: read-only, bounded log summaries.

A `LogSource` turns a named, pre-configured query plus a time window into a
`LogSummary` (counts, time buckets, repeated message kinds). It never returns
raw log lines unless the operator enabled samples.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Protocol

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    StrictStr,
    field_validator,
    model_validator,
)

if TYPE_CHECKING:
    from firstline.safety.redact import Redactor

MAX_WINDOW_HARD: timedelta = timedelta(days=7)
QUERY_NAME_RE = re.compile(r"[a-z][a-z0-9_]{0,63}")

ArgValue = StrictStr | StrictInt


class LogQueryError(ValueError):
    """The query is invalid for this source (unknown name, bad args, bad window)."""


class LogSourceError(Exception):
    """The backend failed; `retryable` says whether trying again may help."""

    retryable: bool = False


def _require_aware(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("datetime must be timezone-aware (UTC)")
    return value


class LogQuery(BaseModel):
    """A request for one named query over a bounded window.

    `tenant` is set by code from `LogsConfig.tenant_for(case.reporter_org)`,
    never from model output.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    args: dict[str, ArgValue] = Field(default_factory=lambda: dict[str, ArgValue]())
    start: datetime
    end: datetime
    errors_only: bool = False
    tenant: str | None = None

    _aware = field_validator("start", "end")(_require_aware)

    @field_validator("name")
    @classmethod
    def _check_name(cls, value: str) -> str:
        if QUERY_NAME_RE.fullmatch(value) is None:
            raise ValueError("name must match [a-z][a-z0-9_]{0,63}")
        return value

    @field_validator("args")
    @classmethod
    def _check_arg_keys(cls, value: dict[str, ArgValue]) -> dict[str, ArgValue]:
        for key in value:
            if QUERY_NAME_RE.fullmatch(key) is None:
                raise ValueError(f"arg key {key!r} must match [a-z][a-z0-9_]{{0,63}}")
            if key == "tenant":
                raise ValueError("arg key 'tenant' is reserved")
        return value

    @model_validator(mode="after")
    def _check_window(self) -> LogQuery:
        if self.end <= self.start:
            raise ValueError("end must be after start")
        if self.end - self.start > MAX_WINDOW_HARD:
            raise ValueError("window exceeds the 7 day hard limit")
        return self


class TimeBucket(BaseModel):
    model_config = ConfigDict(frozen=True)

    start: datetime
    count: int = Field(ge=0)


class ErrorKind(BaseModel):
    model_config = ConfigDict(frozen=True)

    template: str
    count: int = Field(ge=1)
    first_seen: datetime
    last_seen: datetime


class LogSummary(BaseModel):
    """Aggregated result of a `LogQuery`.

    `error_kinds` are the most repeated message kinds of any level when
    `errors_only` is false. `samples` are empty unless the operator enabled them.
    """

    model_config = ConfigDict(frozen=True)

    query: str
    source: str
    start: datetime
    end: datetime
    errors_only: bool
    bucket_seconds: int
    total: int
    buckets: list[TimeBucket]
    error_kinds: list[ErrorKind]
    distinct_kinds: int
    sampled: int
    truncated: bool
    samples: list[str] = Field(default_factory=lambda: list[str]())


class LogSource(Protocol):
    def summarize(self, query: LogQuery, *, redactor: Redactor | None = None) -> LogSummary: ...
