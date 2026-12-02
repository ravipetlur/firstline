"""Elasticsearch/OpenSearch log backend: paged `_search`, a date histogram on the first page."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from typing import Any

import httpx

from firstline.config import ElasticBackendConfig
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

AGG = "per_bucket"


def _ms(moment: datetime) -> int:
    return int(moment.timestamp()) * 1000 + moment.microsecond // 1000


def _field(source: dict[str, Any], dotted: str) -> Any:
    """A dotted field as a flat key first (`{"log.level": ..}`), then nested (`{"log": {..}}`)."""
    if dotted in source:
        return source[dotted]
    node: Any = source
    for part in dotted.split("."):
        if not isinstance(node, dict):
            return None
        node = node.get(part)  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
    return node  # pyright: ignore[reportUnknownVariableType]


class ElasticBackend:
    kind = "elasticsearch"

    def __init__(
        self,
        cfg: ElasticBackendConfig,
        *,
        index_groups: Iterable[tuple[str, ...]],
        timeout: float = 20.0,
        client: httpx.Client | None = None,
    ) -> None:
        self._ts = cfg.timestamp_field
        self._message = cfg.message_field
        self._level = cfg.level_field
        groups = list(index_groups)
        self._check_path = self._path(groups[0]) if groups else None
        if client is None:
            auth: httpx.Auth
            if cfg.api_key is not None:
                auth = HeaderAuth(
                    {"Authorization": f"ApiKey {cfg.api_key.resolve('elasticsearch api key')}"}
                )
            else:
                assert cfg.username is not None and cfg.password is not None
                auth = httpx.BasicAuth(cfg.username, cfg.password.resolve("elasticsearch password"))
            # The request path includes any path prefix of the configured URL (a proxy mount).
            prefix = (cfg.url.path or "").rstrip("/")
            client = make_client(
                str(cfg.url),
                auth,
                allowed_post_paths=frozenset(prefix + self._path(g) for g in groups),
                timeout=timeout,
            )
        self._client = client

    @staticmethod
    def _path(indexes: tuple[str, ...]) -> str:
        return f"/{','.join(indexes)}/_search"

    def _post(self, path: str, body: dict[str, Any]) -> Any:
        return self._client.post(path, json=body).json()

    def fetch(self, q: PreparedQuery) -> FetchResult:
        if not isinstance(q.query, dict):
            raise TypeError("elasticsearch queries must be query objects")
        path = self._path(q.indexes)
        counts: dict[datetime, int] = {}
        records: list[LogRecord] = []
        after: list[Any] | None = None
        for page in range(MAX_PAGES):
            size = min(PAGE_LIMIT, q.max_records - len(records))
            data = self._post(path, self._body(q, size, after, with_aggs=page == 0))
            self._require_complete(data)
            if page == 0:
                counts = self._counts(data)
            hits = self._hits(data)
            records.extend(r for r in map(self._record, hits) if r is not None)
            if len(hits) < size:
                return FetchResult(records, counts, False)
            cursor: Any = hits[-1].get("sort")
            if not cursor or cursor == after or len(records) >= q.max_records:
                return FetchResult(records, counts, True)
            after = cursor
        return FetchResult(records, counts, True)

    def _body(
        self, q: PreparedQuery, size: int, after: list[Any] | None, *, with_aggs: bool
    ) -> dict[str, Any]:
        window = {
            "gte": iso_ms(q.start),
            "lt": iso_ms(q.end),
            "format": "strict_date_optional_time",
        }
        body: dict[str, Any] = {
            "size": size,
            "sort": [{self._ts: {"order": "desc"}}],
            "_source": [self._ts, self._message, self._level],
            "track_total_hits": False,
            "query": {"bool": {"filter": [q.query, {"range": {self._ts: window}}]}},
        }
        if with_aggs:
            body["aggs"] = {
                AGG: {
                    "date_histogram": {
                        "field": self._ts,
                        "fixed_interval": f"{q.bucket_seconds}s",
                        "min_doc_count": 0,
                        "extended_bounds": {"min": _ms(q.start), "max": _ms(q.end) - 1},
                    }
                }
            }
        if after is not None:
            body["search_after"] = after
        return body

    @staticmethod
    def _require_complete(data: Any) -> None:
        """Partial results come back as HTTP 200; their hits and buckets are not the counts.

        Ruling R23: a timed-out search may succeed on a retry; failed shards (an index in the
        pattern without the timestamp mapping, say) fail the same way every time.
        """
        if data.get("timed_out") is True:
            raise RetryableError("elasticsearch search timed out")
        shards: dict[str, Any] = data.get("_shards") or {}
        failed = shards.get("failed")
        if isinstance(failed, int) and not isinstance(failed, bool) and failed > 0:
            raise PermanentError(f"elasticsearch search failed on {failed} shards")

    @staticmethod
    def _hits(data: Any) -> list[dict[str, Any]]:
        hits: Any = data["hits"]["hits"]
        if not isinstance(hits, list) or not all(isinstance(h, dict) for h in hits):  # pyright: ignore[reportUnknownVariableType]
            raise TypeError("hits.hits must be a list of objects")
        return hits  # pyright: ignore[reportUnknownVariableType]

    @staticmethod
    def _counts(data: Any) -> dict[datetime, int]:
        """Histogram buckets (`key` in epoch ms); one without `key` or `doc_count` is skipped."""
        aggregations: dict[str, Any] = data.get("aggregations") or {}
        per_bucket: dict[str, Any] = aggregations.get(AGG) or {}
        buckets: list[Any] = per_bucket.get("buckets") or []
        counts: dict[datetime, int] = {}
        for bucket in buckets:
            if not isinstance(bucket, dict):
                continue
            item: dict[str, Any] = bucket  # pyright: ignore[reportUnknownVariableType]
            key, n = item.get("key"), item.get("doc_count")
            if isinstance(key, bool) or isinstance(n, bool):
                continue
            if not isinstance(key, int | float) or not isinstance(n, int | float):
                continue
            start = parse_time(key)
            counts[start] = counts.get(start, 0) + int(n)
        return counts

    def _record(self, hit: dict[str, Any]) -> LogRecord | None:
        """One hit; a hit lacking a message still counts, one lacking a usable time is skipped."""
        source: Any = hit.get("_source")
        if not isinstance(source, dict):
            return None
        try:
            timestamp = parse_time(_field(source, self._ts))  # pyright: ignore[reportUnknownArgumentType]
        except (TypeError, ValueError):
            return None
        message = _field(source, self._message)  # pyright: ignore[reportUnknownArgumentType]
        level = _field(source, self._level)  # pyright: ignore[reportUnknownArgumentType]
        return LogRecord(
            timestamp,
            message if isinstance(message, str) else "",
            level if isinstance(level, str) else None,
        )

    def check(self, now: datetime) -> str:
        if self._check_path is None:
            raise PermanentError("no queries use this elasticsearch backend, so no index is known")
        self._post(self._check_path, {"size": 0, "terminate_after": 1, "track_total_hits": False})
        return "OK (index reachable)"
