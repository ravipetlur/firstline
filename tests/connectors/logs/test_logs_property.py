from __future__ import annotations

from datetime import UTC, datetime, timedelta

from contract.log_strategies import log_lines_with_sensitive
from hypothesis import given, settings
from hypothesis import strategies as st

from firstline.connectors.logs.base import LogRecord
from firstline.connectors.logs.fake import FakeLogSource, fake_logs_config
from firstline.ports.logs import LogQuery
from firstline.safety.redact import Redactor

START = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
END = START + timedelta(hours=1)
NOW = END + timedelta(hours=1)


@settings(deadline=None, max_examples=200)
@given(
    st.lists(st.tuples(log_lines_with_sensitive(), st.integers(0, 3599)), min_size=1, max_size=20)
)
def test_summary_never_contains_raw_values(items: list[tuple[tuple[str, list[str]], int]]) -> None:
    records = [LogRecord(START + timedelta(seconds=sec), line) for (line, _), sec in items]
    source = FakeLogSource(
        {"app": records}, config=fake_logs_config(["app"], samples=10), clock=lambda: NOW
    )
    summary = source.summarize(
        LogQuery(name="app", start=START, end=END), redactor=Redactor("case-1", b"secret")
    )
    dumped = summary.model_dump_json().casefold()
    for (line, chunks), _ in items:
        for chunk in chunks:
            assert chunk.casefold() not in dumped, f"{chunk!r} leaked from line {line!r}"
