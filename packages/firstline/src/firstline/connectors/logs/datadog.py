"""Datadog Logs backend: bucket counts from the aggregate API and the newest lines from search."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import httpx

from firstline.config import DatadogBackendConfig
from firstline.connectors.base import PermanentError, RetryableError
from firstline.connectors.logs.base import (
    MAX_PAGES,
    PAGE_LIMIT,
    FetchResult,
    HeaderAuth,
    LogRecord,
    PreparedQuery,
    iso_ms,
    make_client,
    parse_time,
)

SEARCH = "/api/v2/logs/events/search"
AGGREGATE = "/api/v2/logs/analytics/aggregate"


def _points(bucket: Any) -> list[dict[str, Any]]:
    """The `c0` timeseries of one aggregate bucket; a bucket without it contributes nothing."""
    computes: dict[str, Any] = bucket.get("computes") or {}
    points: list[dict[str, Any]] = computes.get("c0") or []
    return points


def _record(item: Any) -> LogRecord | None:
    """One search event; events lacking a message still count, events lacking a time are skipped."""
    event: dict[str, Any] = item
    attrs: dict[str, Any] = event.get("attributes") or {}
    try:
        timestamp = parse_time(attrs.get("timestamp"))
    except (TypeError, ValueError):
        return None
    message = attrs.get("message")
    status = attrs.get("status")
    return LogRecord(
        timestamp,
        message if isinstance(message, str) else "",
        status if isinstance(status, str) else None,
    )


def _with_reset_as_retry_after(response: httpx.Response) -> None:
    """Datadog may send only `X-RateLimit-Reset` (seconds until reset) on a 429."""
    if response.status_code != 429 or "Retry-After" in response.headers:
        return
    reset = response.headers.get("X-RateLimit-Reset")
    if reset is not None:
        response.headers["Retry-After"] = reset


def _interval(width: int) -> str:
    return f"{width // 60}m" if width < 3600 else f"{width // 3600}h"


class DatadogBackend:
    kind = "datadog"

    def __init__(
        self,
        cfg: DatadogBackendConfig,
        *,
        timeout: float = 20.0,
        client: httpx.Client | None = None,
    ) -> None:
        if client is None:
            auth = HeaderAuth(
                {
                    "DD-API-KEY": cfg.api_key.resolve("datadog api key"),
                    "DD-APPLICATION-KEY": cfg.app_key.resolve("datadog application key"),
                }
            )
            client = make_client(
                f"https://api.{cfg.site}",
                auth,
                allowed_post_paths=frozenset({SEARCH, AGGREGATE}),
                timeout=timeout,
            )
            # Runs before the shared status hook, which reads Retry-After when it raises.
            client.event_hooks["response"].insert(0, _with_reset_as_retry_after)
        self._client = client

    def _post(self, path: str, body: dict[str, Any]) -> Any:
        return self._client.post(path, json=body).json()

    @staticmethod
    def _require_complete(data: Any, endpoint: str) -> None:
        """A query that ran out of time answers HTTP 200 with part of the data.

        Ruling R23: partial counts or lines are wrong evidence, so the summary fails as
        retryable instead of looking exact.
        """
        meta: dict[str, Any] = data.get("meta") or {}
        if meta.get("status") == "timeout":
            raise RetryableError(f"datadog logs {endpoint} timed out")

    @staticmethod
    def _filter(q: PreparedQuery, query: str) -> dict[str, Any]:
        flt: dict[str, Any] = {"query": query, "from": iso_ms(q.start), "to": iso_ms(q.end)}
        if q.indexes:
            flt["indexes"] = list(q.indexes)
        return flt

    def fetch(self, q: PreparedQuery) -> FetchResult:
        if not isinstance(q.query, str):
            raise TypeError("datadog queries must be search text")
        counts = self._counts(q, q.query)
        records, truncated = self._records(q, q.query)
        return FetchResult(records=records, bucket_counts=counts, truncated=truncated)

    def _counts(self, q: PreparedQuery, query: str) -> dict[datetime, int]:
        data = self._post(
            AGGREGATE,
            {
                "compute": [
                    {
                        "aggregation": "count",
                        "type": "timeseries",
                        "interval": _interval(q.bucket_seconds),
                    }
                ],
                "filter": self._filter(q, query),
            },
        )
        self._require_complete(data, "aggregate")
        counts: dict[datetime, int] = {}
        for bucket in data["data"]["buckets"]:
            for point in _points(bucket):
                if point.get("value") is None:
                    continue
                start = parse_time(point["time"])
                counts[start] = counts.get(start, 0) + int(point["value"])
        return counts

    def _records(self, q: PreparedQuery, query: str) -> tuple[list[LogRecord], bool]:
        """Page through the newest-first search results until `max_records` or the last page."""
        records: list[LogRecord] = []
        seen: set[str] = set()
        cursor: str | None = None
        for _ in range(MAX_PAGES):
            page: dict[str, Any] = {"limit": min(PAGE_LIMIT, q.max_records - len(records))}
            if cursor is not None:
                page["cursor"] = cursor
            data = self._post(
                SEARCH, {"filter": self._filter(q, query), "sort": "-timestamp", "page": page}
            )
            self._require_complete(data, "search")
            for item in data["data"]:
                record = _record(item)
                if record is not None:
                    records.append(record)
            meta: dict[str, Any] = data.get("meta") or {}
            paging: dict[str, Any] = meta.get("page") or {}
            cursor = paging.get("after")
            if cursor is None:
                return records, False
            if cursor in seen:
                raise PermanentError("datadog paging made no progress (repeated cursor)")
            seen.add(cursor)
            if len(records) >= q.max_records:
                return records, True
        return records, True

    def check(self, now: datetime) -> str:
        self._post(
            SEARCH,
            {
                "filter": {
                    "query": "*",
                    "from": iso_ms(now - timedelta(minutes=1)),
                    "to": iso_ms(now),
                },
                "sort": "-timestamp",
                "page": {"limit": 1},
            },
        )
        return "OK (logs search reachable)"
