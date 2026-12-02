from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import pytest
from contract.log_source_contract import LogSourceContract
from log_support import NOW as CONTRACT_NOW
from log_support import dataset, logs_config

from firstline.connectors.logs.base import LogRecord, LogsPermanentError, LogsRetryableError
from firstline.connectors.logs.fake import FakeLogSource, fake_logs_config
from firstline.ports.logs import LogQuery, LogSource

START = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
END = START + timedelta(hours=1)
NOW = END + timedelta(hours=1)


def query(*, errors_only: bool = False) -> LogQuery:
    return LogQuery(name="app", start=START, end=END, errors_only=errors_only)


def test_fake_log_source_records_calls_and_errors() -> None:
    source = FakeLogSource({}, config=fake_logs_config(["app"]), clock=lambda: NOW)
    q = query()
    source.summarize(q)
    assert source.calls == [q]
    failing = FakeLogSource({}, error=LogsRetryableError("down"), clock=lambda: NOW)
    with pytest.raises(LogsRetryableError):
        failing.summarize(q)
    assert failing.calls == [q]
    assert failing.backend.fetches == 0


def test_fake_log_source_errors_only() -> None:
    records = {
        "app": [
            LogRecord(START + timedelta(seconds=1), "boom", "ERROR"),
            LogRecord(START + timedelta(seconds=2), "careful", "warn"),
            LogRecord(START + timedelta(seconds=3), "plain", None),
        ]
    }
    source = FakeLogSource(records, clock=lambda: NOW)
    assert source.summarize(query()).total == 3
    summary = source.summarize(query(errors_only=True))
    assert summary.total == 1
    assert summary.errors_only is True
    assert source.backend.fetches == 2


def test_fake_log_source_window_and_max_records() -> None:
    records = {
        "app": [LogRecord(START + timedelta(seconds=i), f"m{i}") for i in range(5)]
        + [LogRecord(START - timedelta(seconds=1), "early"), LogRecord(END, "late")]
    }
    source = FakeLogSource(
        records, config=fake_logs_config(["app"], max_records=2), clock=lambda: NOW
    )
    summary = source.summarize(query())
    assert summary.total == 5
    assert summary.sampled == 2
    assert summary.truncated is True
    assert source.backend.check(NOW) == "fake: OK"


class TestFakeLogSourceContract(LogSourceContract):
    __test__ = True

    @pytest.fixture
    def kind(self) -> str:
        return "fake"

    @pytest.fixture
    def built(self) -> list[FakeLogSource]:
        return []

    @pytest.fixture
    def make_source(self, built: list[FakeLogSource]) -> Callable[..., LogSource]:
        def build(
            *, max_records: int = 1000, samples: int = 0, fail_status: int | None = None
        ) -> LogSource:
            error: Exception | None = None
            if fail_status is not None:
                retryable = fail_status >= 500 or fail_status == 429
                error = (LogsRetryableError if retryable else LogsPermanentError)(
                    f"status {fail_status}"
                )
            source = FakeLogSource(
                {"checkout": dataset(), "tenant_lines": dataset()},
                config=logs_config("fake", max_records=max_records, samples=samples),
                clock=lambda: CONTRACT_NOW,
                error=error,
            )
            built.append(source)
            return source

        return build

    @pytest.fixture
    def sent(self, built: list[FakeLogSource]) -> Callable[[], int]:
        return lambda: sum(s.backend.fetches for s in built)
