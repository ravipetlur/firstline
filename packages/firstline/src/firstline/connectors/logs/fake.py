"""In-memory log backend and `LogSource` for tests and local runs."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from firstline.clock import utcnow
from firstline.config import LogsConfig
from firstline.connectors.logs.base import ERROR_LEVELS, FetchResult, LogRecord, PreparedQuery
from firstline.connectors.logs.source import NamedLogSource
from firstline.ports.logs import LogQuery, LogSummary

if TYPE_CHECKING:
    from firstline.safety.redact import Redactor


class FakeLogBackend:
    kind = "fake"

    def __init__(self, records: Mapping[str, Sequence[LogRecord]]) -> None:
        self._records = {name: list(items) for name, items in records.items()}
        self.fetches = 0

    def fetch(self, q: PreparedQuery) -> FetchResult:
        self.fetches += 1
        width = timedelta(seconds=q.bucket_seconds)
        kept = [
            r
            for r in self._records.get(q.name, [])
            if q.start <= r.timestamp < q.end
            and (not q.errors_only or (r.level or "").casefold() in ERROR_LEVELS)
        ]
        counts: Counter[datetime] = Counter(
            q.start + width * ((r.timestamp - q.start) // width) for r in kept
        )
        newest = sorted(kept, key=lambda r: r.timestamp, reverse=True)[: q.max_records]
        return FetchResult(records=newest, bucket_counts=dict(counts), truncated=False)

    def check(self, now: datetime) -> str:
        return "fake: OK"


def fake_logs_config(
    names: Iterable[str], *, samples: int = 0, max_records: int = 1000
) -> LogsConfig:
    return LogsConfig.model_validate(
        {
            "max_records": max_records,
            "backends": {"fake": {"type": "loki", "url": "http://logs.invalid"}},
            "queries": {
                name: {
                    "backend": "fake",
                    "description": f"fake query {name}",
                    "template": '{app="fake"}',
                    "samples": samples,
                }
                for name in names
            },
        }
    )


class FakeLogSource:
    def __init__(
        self,
        records: Mapping[str, Sequence[LogRecord]],
        *,
        config: LogsConfig | None = None,
        error: Exception | None = None,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self.calls: list[LogQuery] = []
        self.backend = FakeLogBackend(records)
        self._error = error
        cfg = config or fake_logs_config(records)
        self._source = NamedLogSource(
            cfg, backends={name: self.backend for name in cfg.backends}, clock=clock
        )

    def summarize(self, query: LogQuery, *, redactor: Redactor | None = None) -> LogSummary:
        self.calls.append(query)
        if self._error is not None:
            raise self._error
        return self._source.summarize(query, redactor=redactor)
