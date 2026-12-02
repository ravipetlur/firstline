"""Grafana Loki log backend: bucket counts and the newest lines over `query_range` (GET only)."""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx

from firstline.config import LokiBackendConfig
from firstline.connectors.logs.base import (
    MAX_PAGES,
    PAGE_LIMIT,
    FetchResult,
    HeaderAuth,
    LogRecord,
    PreparedQuery,
    from_epoch,
    make_client,
)

QUERY_RANGE = "/loki/api/v1/query_range"
LABELS = "/loki/api/v1/labels"
LEVEL_LABELS = ("level", "detected_level")

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)

type _Line = tuple[int, str, str | None]


def _ns(moment: datetime) -> int:
    return (moment - _EPOCH) // timedelta(microseconds=1) * 1000


def _from_ns(value: int) -> datetime:
    return _EPOCH + timedelta(microseconds=value // 1000)


def _flatten(result: list[dict[str, Any]]) -> list[_Line]:
    """Merge all streams into (ns, line, level) tuples, newest first."""
    lines: list[_Line] = []
    for stream in result:
        labels: dict[str, str] = stream.get("stream", {})
        level = next((labels[k] for k in LEVEL_LABELS if k in labels), None)
        lines.extend((int(ts), line, level) for ts, line in stream["values"])
    lines.sort(key=lambda item: item[0], reverse=True)
    return lines


class LokiBackend:
    kind = "loki"

    def __init__(
        self,
        cfg: LokiBackendConfig,
        *,
        timeout: float = 20.0,
        client: httpx.Client | None = None,
    ) -> None:
        self._headers = {"X-Scope-OrgID": cfg.org_id} if cfg.org_id is not None else {}
        if client is None:
            auth: httpx.Auth
            if cfg.token is None:
                auth = HeaderAuth({})
            else:
                token = cfg.token.resolve("loki token")
                if cfg.username is not None:
                    auth = httpx.BasicAuth(cfg.username, token)
                else:
                    auth = HeaderAuth({"Authorization": f"Bearer {token}"})
            client = make_client(
                str(cfg.url), auth, allowed_post_paths=frozenset(), timeout=timeout
            )
        self._client = client

    def _get(self, path: str, params: dict[str, Any]) -> Any:
        response = self._client.get(path, params=params, headers=self._headers)
        return response.json(parse_float=Decimal)["data"]

    def fetch(self, q: PreparedQuery) -> FetchResult:
        if not isinstance(q.query, str):
            raise TypeError("loki queries must be LogQL text")
        counts = self._counts(q, q.query)
        records, truncated = self._lines(q, q.query)
        return FetchResult(records=records, bucket_counts=counts, truncated=truncated)

    def _counts(self, q: PreparedQuery, query: str) -> dict[datetime, int]:
        """Per-bucket counts from a range query evaluated 1ns before every bucket end.

        A Loki range vector is left-open and right-closed: the point at `t` counts lines with
        `t - w < ts <= t`. Evaluating at `bucket_end - 1ns` makes that exactly
        `[bucket_start, bucket_end)`, so lines on a bucket edge (and on `q.start`) land in the
        bucket that starts there. This assumes the query frontend does not align evaluation to
        the step (`align_queries_with_step`, off by default); enabling it would shift the points.
        """
        width = q.bucket_seconds
        data = self._get(
            QUERY_RANGE,
            {
                "query": f"sum(count_over_time({query} [{width}s]))",
                "start": _ns(q.start + timedelta(seconds=width)) - 1,
                "end": _ns(q.end) - 1,
                "step": f"{width}s",
            },
        )
        counts: dict[datetime, int] = {}
        for series in data["result"]:
            for t, n in series["values"]:
                # Exact nanosecond arithmetic: bucket start = t + 1ns - w. Servers that report
                # points at millisecond precision are off by under a ms, and bucket starts are
                # whole seconds, so round to the nearest second.
                start_ns = int(Decimal(t) * 10**9) + 1 - width * 10**9
                bucket = from_epoch(round(Decimal(start_ns) / 10**9))
                counts[bucket] = counts.get(bucket, 0) + int(Decimal(n))
        return counts

    def _lines(self, q: PreparedQuery, query: str) -> tuple[list[LogRecord], bool]:
        """Walk backwards from the window end, newest first.

        Loki's `end` is exclusive, so each later page ends one nanosecond past the oldest line
        seen, and the lines already taken at that edge are skipped when they come back.
        """
        start, end = _ns(q.start), _ns(q.end)
        records: list[LogRecord] = []
        edge: Counter[tuple[int, str]] = Counter()
        edge_ts: int | None = None
        for _ in range(MAX_PAGES):
            remaining = q.max_records - len(records)
            limit = min(PAGE_LIMIT, remaining + edge.total())
            data = self._get(
                QUERY_RANGE,
                {
                    "query": query,
                    "start": start,
                    "end": end,
                    "limit": limit,
                    "direction": "backward",
                },
            )
            page = _flatten(data["result"])
            fresh: list[_Line] = []
            for ts, line, level in page:
                if edge_ts is not None and ts > edge_ts:
                    continue
                if edge[(ts, line)] > 0:
                    edge[(ts, line)] -= 1
                    continue
                fresh.append((ts, line, level))
            records.extend(
                LogRecord(_from_ns(ts), line, level) for ts, line, level in fresh[:remaining]
            )
            full = len(page) >= limit
            if len(records) >= q.max_records or not full:
                return records, full and len(records) >= q.max_records
            oldest = page[-1][0]
            if not fresh:
                return records, True
            edge_ts = oldest
            edge = Counter((ts, line) for ts, line, _ in page if ts == oldest)
            end = oldest + 1
        return records, True

    def check(self, now: datetime) -> str:
        labels = self._get(LABELS, {"start": _ns(now - timedelta(minutes=5)), "end": _ns(now)})
        return f"OK ({len(labels)} labels in the last 5 minutes)"
