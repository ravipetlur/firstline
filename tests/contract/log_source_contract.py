"""Contract every LogSource must satisfy; subclass and provide the fixtures below.

Fixtures: `make_source(max_records=, samples=, fail_status=)` builds a source over the
canonical dataset, `sent()` counts backend requests made so far, `kind` names the backend.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta

import pytest
from log_support import (
    END,
    ERRORS,
    KIND_CACHE,
    KIND_PAYMENT,
    KIND_REQUEST,
    KIND_TIMEOUT,
    START,
    TENANT,
    TOTAL,
    dataset,
    expected_buckets,
    query,
)

from firstline.connectors.logs.base import LogsPermanentError, LogsRetryableError
from firstline.ports.logs import LogQueryError, LogSource, LogSourceError
from firstline.safety.redact import Redactor

RAW_VALUES = ("@acme.example", "203.0.113.", "A9f8e7d6c5", "sess_", "billing.acme.example")


def _hm(hour: int, minute: int) -> datetime:
    return START.replace(hour=hour, minute=minute)


class LogSourceContract:
    __test__ = False

    @pytest.fixture
    def make_source(self) -> Callable[..., LogSource]:
        raise NotImplementedError("subclasses must provide a `make_source` fixture")

    @pytest.fixture
    def sent(self) -> Callable[[], int]:
        raise NotImplementedError("subclasses must provide a `sent` fixture")

    @pytest.fixture
    def kind(self) -> str:
        raise NotImplementedError("subclasses must provide a `kind` fixture")

    def test_counts_and_buckets(self, make_source: Callable[..., LogSource], kind: str) -> None:
        summary = make_source().summarize(query())
        assert summary.total == TOTAL
        assert summary.bucket_seconds == 300
        assert len(summary.buckets) == 24
        assert [b.start for b in summary.buckets] == [
            START + timedelta(seconds=300 * i) for i in range(24)
        ]
        assert [b.count for b in summary.buckets] == expected_buckets(dataset(), START, END, 300)
        assert (summary.start, summary.end) == (START, END)
        assert summary.source == kind

    def test_error_kinds(self, make_source: Callable[..., LogSource]) -> None:
        summary = make_source().summarize(query())
        got = [(k.template, k.count, k.first_seen, k.last_seen) for k in summary.error_kinds]
        assert got == [
            (KIND_PAYMENT, 12, _hm(8, 5), _hm(9, 0)),
            (KIND_TIMEOUT, 8, _hm(9, 2), _hm(9, 51)),
            (KIND_REQUEST, 6, _hm(8, 10), _hm(9, 25)),
            (KIND_CACHE, 4, _hm(8, 30), _hm(9, 30)),
        ]
        assert summary.distinct_kinds == 4
        assert summary.sampled == TOTAL
        assert summary.truncated is False

    def test_errors_only(self, make_source: Callable[..., LogSource]) -> None:
        summary = make_source().summarize(query(errors_only=True))
        assert summary.total == ERRORS
        assert [k.template for k in summary.error_kinds] == [KIND_PAYMENT, KIND_TIMEOUT]

    def test_truncation(self, make_source: Callable[..., LogSource]) -> None:
        summary = make_source(max_records=5).summarize(query())
        assert summary.sampled == 5
        assert summary.truncated is True
        assert summary.total == TOTAL

    def test_no_raw_values(self, make_source: Callable[..., LogSource]) -> None:
        dump = make_source().summarize(query()).model_dump_json()
        for raw in RAW_VALUES:
            assert raw not in dump

    def test_samples(self, make_source: Callable[..., LogSource], sent: Callable[[], int]) -> None:
        assert make_source().summarize(query()).samples == []
        source = make_source(samples=2)
        summary = source.summarize(query(), redactor=Redactor("SUP-1", b"k"))
        assert len(summary.samples) == 2
        assert "<EMAIL_" in summary.samples[0]
        assert "81241" in summary.samples[0]
        for sample in summary.samples:
            for raw in RAW_VALUES:
                assert raw not in sample
        before = sent()
        with pytest.raises(LogQueryError):
            source.summarize(query())
        assert sent() == before

    def test_invalid_queries_send_nothing(
        self, make_source: Callable[..., LogSource], sent: Callable[[], int]
    ) -> None:
        source = make_source()
        bad = [
            lambda: query("nope"),
            lambda: query(start=END - timedelta(hours=25)),
            lambda: query(args={"service": 'x" or 1=1'}),
            lambda: query("tenant_lines", args={}),
        ]
        for build in bad:
            with pytest.raises(LogQueryError):
                source.summarize(build())
        assert sent() == 0

    def test_tenant_scoped_query_runs_with_tenant(
        self, make_source: Callable[..., LogSource]
    ) -> None:
        summary = make_source().summarize(query("tenant_lines", args={}, tenant=TENANT))
        assert summary.total == TOTAL

    def test_backend_failures(self, make_source: Callable[..., LogSource]) -> None:
        with pytest.raises(LogsRetryableError) as retryable:
            make_source(fail_status=503).summarize(query())
        with pytest.raises(LogsPermanentError) as permanent:
            make_source(fail_status=401).summarize(query())
        assert isinstance(retryable.value, LogSourceError)
        assert isinstance(permanent.value, LogSourceError)
