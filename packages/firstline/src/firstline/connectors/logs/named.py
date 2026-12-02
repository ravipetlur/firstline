"""Turn a model-chosen query name and args into a validated backend query.

`prepare` is the trust boundary: args are coerced and checked against the operator's param
declarations, the tenant is attached by code, the window is clamped and aligned, and the
operator's template is rendered through `safety.logquery`. Every `LogQueryError` names the query
and arg but never echoes the value.
"""

from __future__ import annotations

import math
import re
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from firstline.config import (
    DatadogBackendConfig,
    ElasticBackendConfig,
    LogParamConfig,
    LogQueryConfig,
    LogsConfig,
    LokiBackendConfig,
)
from firstline.connectors.logs.base import PreparedQuery
from firstline.ports.logs import LogQuery, LogQueryError
from firstline.safety.logquery import TENANT, check_value, render_json, render_text

BUCKET_LADDER = (60, 300, 900, 1800, 3600, 10800, 21600, 43200)
MAX_BUCKETS = 24
LOKI_ERROR_FILTER = '|~ "(?i)(error|exception|fatal|panic|critical)"'
DATADOG_ERROR_FILTER = "status:(error OR critical OR alert OR emergency)"
ELASTIC_ERROR_LEVELS = ["error", "ERROR", "Error", "fatal", "FATAL", "critical", "CRITICAL"]

_INT_RE = re.compile(r"-?\d{1,18}")
_MAX_TENANT_LENGTH = 128


def bucket_seconds_for(span: timedelta) -> int:
    """The smallest ladder width that covers `span` in at most MAX_BUCKETS buckets."""
    seconds = span.total_seconds()
    for width in BUCKET_LADDER:
        if math.ceil(seconds / width) <= MAX_BUCKETS:
            return width
    return BUCKET_LADDER[-1]


def align(start: datetime, end: datetime, width: int) -> tuple[datetime, datetime]:
    """UTC window with `start` floored and `end` ceiled to multiples of `width` seconds."""
    start_s = math.floor(start.timestamp() / width) * width
    end_s = math.ceil(end.timestamp() / width) * width
    return datetime.fromtimestamp(start_s, UTC), datetime.fromtimestamp(end_s, UTC)


def _coerce(query: str, arg: str, param: LogParamConfig, value: str | int) -> str | int:
    where = f"query {query!r} arg {arg!r}"
    if param.type == "int":
        if isinstance(value, str):
            if _INT_RE.fullmatch(value) is None:
                raise LogQueryError(f"{where}: must be an integer")
            value = int(value)
        if param.minimum is not None and value < param.minimum:
            raise LogQueryError(f"{where}: below the minimum {param.minimum}")
        if param.maximum is not None and value > param.maximum:
            raise LogQueryError(f"{where}: above the maximum {param.maximum}")
        return value
    text = str(value)
    if param.type == "enum":
        if text not in param.values:
            raise LogQueryError(f"{where}: not one of the allowed values")
        return text
    try:
        return check_value(text, max_length=param.max_length, what=where)
    except ValueError:
        raise LogQueryError(
            f"{where}: must be 1-{param.max_length} characters from [A-Za-z0-9 _.:/@+=,-]"
        ) from None


def _args(cfg_query: LogQueryConfig, query: LogQuery) -> dict[str, str | int]:
    name = query.name
    for arg in query.args:
        if arg not in cfg_query.params:
            raise LogQueryError(f"query {name!r}: unknown arg {arg!r}")
    args: dict[str, str | int] = {}
    for arg, param in cfg_query.params.items():
        if arg not in query.args:
            raise LogQueryError(f"query {name!r}: missing arg {arg!r}")
        args[arg] = _coerce(name, arg, param, query.args[arg])
    return args


def _window(cfg: LogsConfig, query: LogQuery, now: datetime) -> tuple[datetime, datetime]:
    start = query.start.astimezone(UTC)
    end = min(query.end.astimezone(UTC), now.astimezone(UTC))
    if end <= start:
        raise LogQueryError(
            f"query {query.name!r}: window must end after it starts and not be in the future"
        )
    if end - start > timedelta(hours=cfg.max_window_hours):
        raise LogQueryError(
            f"query {query.name!r}: window exceeds the {cfg.max_window_hours} hour limit"
        )
    return start, end


def _compose(
    cfg: LogsConfig, cfg_query: LogQueryConfig, rendered: str | dict[str, Any], errors_only: bool
) -> str | dict[str, Any]:
    backend = cfg.backends[cfg_query.backend]
    custom = cfg_query.error_filter
    if isinstance(backend, ElasticBackendConfig):
        filters: list[Any] = [rendered]
        if errors_only:
            filters.append(
                custom
                if custom is not None
                else {"terms": {backend.level_field: ELASTIC_ERROR_LEVELS}}
            )
        return {"bool": {"filter": filters}}
    text = cast("str", rendered)
    if not errors_only:
        return text
    if isinstance(backend, LokiBackendConfig):
        return f"{text} {custom if custom is not None else LOKI_ERROR_FILTER}"
    assert isinstance(backend, DatadogBackendConfig)
    return f"({text}) {custom if custom is not None else DATADOG_ERROR_FILTER}"


def prepare(cfg: LogsConfig, query: LogQuery, *, now: datetime) -> PreparedQuery:
    cfg_query = cfg.queries.get(query.name)
    if cfg_query is None:
        raise LogQueryError(f"unknown query {query.name!r}")
    args = _args(cfg_query, query)

    tenant: str | None = None
    if cfg.is_tenant_scoped(query.name):
        if query.tenant is None:
            raise LogQueryError(f"query {query.name!r}: needs a tenant but none is known")
        try:
            tenant = check_value(query.tenant, max_length=_MAX_TENANT_LENGTH, what=TENANT)
        except ValueError:
            raise LogQueryError(f"query {query.name!r}: tenant is not allowed") from None

    start, end = _window(cfg, query, now)
    width = bucket_seconds_for(end - start)
    start, end = align(start, end, width)

    try:
        if isinstance(cfg_query.template, str):
            rendered: str | dict[str, Any] = render_text(cfg_query.template, args, tenant=tenant)
        else:
            rendered = cast("dict[str, Any]", render_json(cfg_query.template, args, tenant=tenant))
    except ValueError:
        raise LogQueryError(f"query {query.name!r}: could not render the template") from None

    backend = cfg.backends[cfg_query.backend]
    return PreparedQuery(
        name=query.name,
        backend=cfg_query.backend,
        kind=backend.type,
        query=_compose(cfg, cfg_query, rendered, query.errors_only),
        start=start,
        end=end,
        bucket_seconds=width,
        errors_only=query.errors_only,
        max_records=cfg.max_records,
        indexes=tuple(cfg_query.indexes),
        samples=cfg_query.samples,
    )
