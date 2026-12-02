from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from firstline.connectors.base import PermanentError, RetryableError
from firstline.connectors.logs.base import (
    FetchResult,
    LogRecord,
    LogsPermanentError,
    LogsRetryableError,
    PreparedQuery,
)
from firstline.connectors.logs.fake import FakeLogBackend, fake_logs_config
from firstline.connectors.logs.source import NamedLogSource
from firstline.connectors.logs.summary import build_summary
from firstline.ports.logs import LogQuery, LogQueryError, LogSummary
from firstline.safety.redact import Redactor

START = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
END = START + timedelta(hours=1)
NOW = END + timedelta(hours=1)
WIDTH = 60


def prepared(*, samples: int = 0) -> PreparedQuery:
    return PreparedQuery(
        name="q",
        backend="b",
        kind="fake",
        query="{}",
        start=START,
        end=END,
        bucket_seconds=WIDTH,
        errors_only=False,
        max_records=1000,
        indexes=(),
        samples=samples,
    )


def rec(offset: int, message: str, level: str | None = None) -> LogRecord:
    return LogRecord(START + timedelta(seconds=offset), message, level)


def build(
    fetched: FetchResult,
    *,
    samples: int = 0,
    max_kinds: int = 10,
    redactor: Redactor | None = None,
) -> LogSummary:
    return build_summary(
        prepared(samples=samples), fetched, source="fake", max_kinds=max_kinds, redactor=redactor
    )


def test_build_summary_counts_and_kinds() -> None:
    records = [
        rec(10, "payment declined for order 17"),
        rec(70, "payment declined for order 18"),
        rec(130, "cache miss"),
        rec(200, "payment declined for order 19"),
    ]
    counts = {START: 1, START + timedelta(seconds=60): 1, START + timedelta(seconds=120): 2}
    summary = build(FetchResult(records, counts))
    assert summary.total == 4
    assert len(summary.buckets) == 60
    assert [b.count for b in summary.buckets[:3]] == [1, 1, 2]
    assert summary.buckets[0].start == START
    assert [k.count for k in summary.error_kinds] == [3, 1]
    top = summary.error_kinds[0]
    assert top.first_seen == START + timedelta(seconds=10)
    assert top.last_seen == START + timedelta(seconds=200)
    assert top.first_seen.utcoffset() == timedelta(0)
    assert summary.distinct_kinds == 2
    assert summary.sampled == 4
    assert summary.truncated is False
    assert summary.source == "fake"
    assert summary.bucket_seconds == WIDTH
    assert summary.samples == []


def test_build_summary_maps_and_drops_points() -> None:
    counts = {
        START - timedelta(seconds=1): 5,
        END: 7,
        START + timedelta(seconds=90): 1,
        START + timedelta(seconds=60): 1,
    }
    summary = build(FetchResult([], counts))
    assert [b.count for b in summary.buckets[:3]] == [0, 2, 0]
    assert summary.total == sum(b.count for b in summary.buckets) == 2


def test_build_summary_truncated_when_fewer_lines_than_total() -> None:
    summary = build(FetchResult([rec(1, "a"), rec(2, "a")], {START: 3}))
    assert summary.total == 3
    assert summary.truncated is True


def test_build_summary_truncated_when_fetch_truncated() -> None:
    summary = build(FetchResult([rec(1, "a")], {START: 1}, truncated=True))
    assert summary.truncated is True


def test_build_summary_samples() -> None:
    redactor = Redactor("case-1", b"secret")
    records = [
        rec(1, "login failed for old@acme.example"),
        rec(2, "login failed for ann@acme.example"),
        rec(3, "login failed for ann@acme.example"),
        rec(4, "cache miss on shard"),
        rec(5, "disk full"),
    ]
    summary = build(FetchResult(records, {START: 5}), samples=2, redactor=redactor)
    assert len(summary.samples) == 2
    joined = " ".join(summary.samples)
    assert "ann@acme.example" not in joined
    assert "old@acme.example" not in joined
    assert summary.samples[0].startswith("login failed for <EMAIL_")
    assert "<EMAIL_" in summary.samples[0] or "@" not in summary.samples[0]
    assert summary.samples[1] in {"cache miss on shard", "disk full"}


def test_build_summary_samples_need_redactor() -> None:
    with pytest.raises(LogQueryError):
        build(FetchResult([rec(1, "a")], {START: 1}), samples=2, redactor=None)


def test_build_summary_max_kinds() -> None:
    names = [f"kind{chr(97 + i)}" for i in range(15)]
    records = [rec(i, f"{name} happened") for i, name in enumerate(names)]
    summary = build(FetchResult(records, {START: 15}), max_kinds=10)
    assert len(summary.error_kinds) == 10
    assert summary.distinct_kinds == 15
    assert summary.sampled == 15


class Boom:
    kind = "boom"

    def __init__(self, error: Exception) -> None:
        self.error = error

    def fetch(self, q: PreparedQuery) -> FetchResult:
        raise self.error

    def check(self, now: datetime) -> str:
        return "boom"


def named_query(name: str = "app") -> LogQuery:
    return LogQuery(name=name, start=START, end=END)


def test_named_source_validates_before_fetch() -> None:
    cfg = fake_logs_config(["app"], samples=2)
    backend = FakeLogBackend({"app": [rec(1, "x")]})
    source = NamedLogSource(cfg, backends={"fake": backend}, clock=lambda: NOW)
    with pytest.raises(LogQueryError):
        source.summarize(named_query("nope"), redactor=Redactor("c", b"s"))
    assert backend.fetches == 0
    with pytest.raises(LogQueryError):
        source.summarize(named_query(), redactor=None)
    assert backend.fetches == 0
    summary = source.summarize(named_query(), redactor=Redactor("c", b"s"))
    assert backend.fetches == 1
    assert summary.source == "fake"
    assert summary.total == 1


def test_named_source_prefers_injected_backend() -> None:
    backend = FakeLogBackend({})
    source = NamedLogSource(fake_logs_config(["app"]), backends={"fake": backend})
    assert source.backend("fake") is backend


def test_named_source_wraps_backend_errors() -> None:
    cfg = fake_logs_config(["app"])
    for error, expected in (
        (RetryableError("down"), LogsRetryableError),
        (KeyError("x"), LogsPermanentError),
        (PermanentError("no"), LogsPermanentError),
    ):
        source = NamedLogSource(cfg, backends={"fake": Boom(error)}, clock=lambda: NOW)
        with pytest.raises(expected):
            source.summarize(named_query())
