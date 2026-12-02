from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from contextlib import ExitStack
from datetime import timedelta
from typing import Any

import httpx
import pytest
import respx
from contract.log_source_contract import LogSourceContract
from log_support import END, NOW, START, TENANT, datadog_routes, dataset, logs_config, query

from firstline.connectors.logs import datadog
from firstline.connectors.logs.base import LogRecord, LogsPermanentError, LogsRetryableError
from firstline.connectors.logs.datadog import AGGREGATE, SEARCH, DatadogBackend
from firstline.connectors.logs.source import NamedLogSource
from firstline.ports.logs import LogSource

BASE = "https://api.datadoghq.com"


@pytest.fixture(autouse=True)
def _keys(monkeypatch: pytest.MonkeyPatch) -> None:  # pyright: ignore[reportUnusedFunction]
    monkeypatch.setenv("DD_API_KEY", "synthetic-api")
    monkeypatch.setenv("DD_APP_KEY", "synthetic-app")


@pytest.fixture
def stack() -> Iterator[ExitStack]:
    with ExitStack() as s:
        yield s


def new_router(stack: ExitStack) -> respx.MockRouter:
    return stack.enter_context(respx.mock(base_url=BASE, assert_all_called=False))


def source_over(
    router: respx.MockRouter, records: list[LogRecord], *, max_records: int = 1000
) -> NamedLogSource:
    datadog_routes(router, records)
    return NamedLogSource(logs_config("datadog", max_records=max_records), clock=lambda: NOW)


def search_calls(router: respx.MockRouter) -> list[httpx.Request]:
    return [c.request for c in router["search"].calls]


def body(request: httpx.Request) -> dict[str, Any]:
    return json.loads(request.content)


class TestDatadogContract(LogSourceContract):
    __test__ = True

    @pytest.fixture
    def kind(self) -> str:
        return "datadog"

    @pytest.fixture
    def routers(self) -> list[respx.MockRouter]:
        return []

    @pytest.fixture
    def make_source(
        self, stack: ExitStack, routers: list[respx.MockRouter]
    ) -> Callable[..., LogSource]:
        def build(
            *, max_records: int = 1000, samples: int = 0, fail_status: int | None = None
        ) -> LogSource:
            for previous in routers:
                previous.stop(clear=False, reset=False, quiet=True)
            router = new_router(stack)
            routers.append(router)
            datadog_routes(router, dataset(), fail_status=fail_status)
            cfg = logs_config("datadog", max_records=max_records, samples=samples)
            return NamedLogSource(cfg, clock=lambda: NOW)

        return build

    @pytest.fixture
    def sent(self, routers: list[respx.MockRouter]) -> Callable[[], int]:
        return lambda: sum(r["search"].call_count + r["aggregate"].call_count for r in routers)


def test_requests_are_read_only_and_shaped(stack: ExitStack) -> None:
    router = new_router(stack)
    datadog_routes(router, dataset())
    source = NamedLogSource(logs_config("datadog"), clock=lambda: NOW)
    source.summarize(query())
    source.summarize(query("tenant_lines", args={}, tenant=TENANT))

    calls = [c.request for c in router.calls]
    assert [(r.method, r.url.path) for r in calls] == [
        ("POST", AGGREGATE),
        ("POST", SEARCH),
        ("POST", AGGREGATE),
        ("POST", SEARCH),
    ]
    for r in calls:
        assert r.headers["DD-API-KEY"] == "synthetic-api"
        assert r.headers["DD-APPLICATION-KEY"] == "synthetic-app"
        assert not r.url.query
    flt = {
        "query": 'service:"checkout"',
        "from": "2026-12-01T08:00:00.000Z",
        "to": "2026-12-01T10:00:00.000Z",
    }
    assert body(calls[0]) == {
        "compute": [{"aggregation": "count", "type": "timeseries", "interval": "5m"}],
        "filter": flt,
    }
    assert body(calls[1]) == {"filter": flt, "sort": "-timestamp", "page": {"limit": 1000}}
    assert body(calls[2])["filter"]["query"] == '@tenant:"acme"'
    assert body(calls[3])["filter"]["query"] == '@tenant:"acme"'

    backend = source.backend("main")
    assert isinstance(backend, DatadogBackend)
    client: httpx.Client = backend._client  # pyright: ignore[reportPrivateUsage]
    assert not {"dd-api-key", "dd-application-key"} & {k.lower() for k in client.headers}


def test_indexes_are_sent_when_configured(stack: ExitStack) -> None:
    router = new_router(stack)
    cfg = logs_config("datadog")
    cfg.queries["checkout"].indexes = ["main", "audit"]
    datadog_routes(router, dataset())
    NamedLogSource(cfg, clock=lambda: NOW).summarize(query())
    for r in router.calls:
        assert body(r.request)["filter"]["indexes"] == ["main", "audit"]


def test_errors_only_uses_the_status_filter(stack: ExitStack) -> None:
    router = new_router(stack)
    summary = source_over(router, dataset()).summarize(query(errors_only=True))
    assert summary.total == 20
    sent_query = body(router["aggregate"].calls.last.request)["filter"]["query"]
    assert sent_query == '(service:"checkout") status:(error OR critical OR alert OR emergency)'


def test_cursor_paging(stack: ExitStack, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(datadog, "PAGE_LIMIT", 7)
    router = new_router(stack)
    summary = source_over(router, dataset()).summarize(query())
    assert summary.total == 30
    assert summary.sampled == 30
    assert summary.truncated is False
    pages = [body(r) for r in search_calls(router)]
    assert len(pages) == 5
    assert "cursor" not in pages[0]["page"]
    assert all("cursor" in p["page"] for p in pages[1:])
    assert all(p["page"]["limit"] == 7 for p in pages[:4])


def test_page_cap_truncates(stack: ExitStack, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(datadog, "PAGE_LIMIT", 7)
    monkeypatch.setattr(datadog, "MAX_PAGES", 2)
    router = new_router(stack)
    summary = source_over(router, dataset()).summarize(query())
    assert len(search_calls(router)) == 2
    assert summary.sampled == 14
    assert summary.truncated is True
    assert summary.total == 30


def test_paging_stops_without_progress(stack: ExitStack) -> None:
    router = new_router(stack)
    row = {
        "attributes": {"timestamp": "2026-12-01T08:05:00.000Z", "message": "m", "status": "error"}
    }
    stuck = {"data": [row], "meta": {"page": {"after": "same"}}}
    router.post(AGGREGATE).respond(200, json={"data": {"buckets": []}})
    router.post(SEARCH).respond(200, json=stuck)
    source = NamedLogSource(logs_config("datadog"), clock=lambda: NOW)
    with pytest.raises(LogsPermanentError):
        source.summarize(query())
    assert router.calls.call_count == 3  # aggregate, the page, then its repeated cursor


def test_empty_response_gives_zero_summary(stack: ExitStack) -> None:
    router = new_router(stack)
    router.post(AGGREGATE).respond(200, json={"data": {"buckets": []}})
    router.post(SEARCH).respond(200, json={"data": []})
    summary = NamedLogSource(logs_config("datadog"), clock=lambda: NOW).summarize(query())
    assert summary.total == 0
    assert [b.count for b in summary.buckets] == [0] * 24
    assert summary.error_kinds == []
    assert summary.truncated is False


def test_epoch_ms_bucket_times(stack: ExitStack) -> None:
    router = new_router(stack)
    first = int(START.timestamp()) * 1000
    series = [{"time": first, "value": 2}, {"time": first + 300_000, "value": 3}]
    aggregate = {"data": {"buckets": [{"by": {}, "computes": {"c0": series}}]}}
    router.post(AGGREGATE).respond(200, json=aggregate)
    router.post(SEARCH).respond(200, json={"data": []})
    summary = NamedLogSource(logs_config("datadog"), clock=lambda: NOW).summarize(query())
    assert [b.count for b in summary.buckets][:3] == [2, 3, 0]
    assert summary.total == 5


def test_records_on_window_edges(stack: ExitStack) -> None:
    edge = [
        LogRecord(START, "at window start", "info"),
        LogRecord(START + timedelta(seconds=299), "just before", "info"),
        LogRecord(START + timedelta(seconds=300), "at bucket start", "info"),
        LogRecord(END - timedelta(seconds=1), "last second", "info"),
        LogRecord(END, "at window end", "info"),
    ]
    summary = source_over(new_router(stack), edge).summarize(query())
    counts = [b.count for b in summary.buckets]
    assert counts[0] == 2
    assert counts[1] == 1
    assert counts[23] == 1
    assert summary.total == 4  # the record at END is outside the window


def test_rate_limit_is_retryable(stack: ExitStack) -> None:
    router = new_router(stack)
    router.post(AGGREGATE).respond(429, headers={"Retry-After": "7"})
    with pytest.raises(LogsRetryableError) as caught:
        NamedLogSource(logs_config("datadog"), clock=lambda: NOW).summarize(query())
    assert caught.value.retry_after == 7.0


def test_timeout_is_retryable(stack: ExitStack) -> None:
    router = new_router(stack)
    router.post(AGGREGATE).mock(side_effect=httpx.ReadTimeout("slow"))
    with pytest.raises(LogsRetryableError):
        NamedLogSource(logs_config("datadog"), clock=lambda: NOW).summarize(query())


def test_malformed_json_is_permanent(stack: ExitStack) -> None:
    router = new_router(stack)
    router.post(AGGREGATE).respond(200, text="<html>not json</html>")
    with pytest.raises(LogsPermanentError):
        NamedLogSource(logs_config("datadog"), clock=lambda: NOW).summarize(query())


def test_build_backend_makes_a_datadog_backend() -> None:
    backend = NamedLogSource(logs_config("datadog"), clock=lambda: NOW).backend("main")
    assert isinstance(backend, DatadogBackend)
    assert backend.kind == "datadog"


def test_check(stack: ExitStack) -> None:
    router = new_router(stack)
    datadog_routes(router, [])
    backend = NamedLogSource(logs_config("datadog"), clock=lambda: NOW).backend("main")
    assert backend.check(NOW) == "OK (logs search reachable)"
    sent = body(router["search"].calls.last.request)
    assert sent["page"] == {"limit": 1}
    assert sent["filter"]["from"] == "2026-12-01T11:59:00.000Z"
    assert sent["filter"]["to"] == "2026-12-01T12:00:00.000Z"


def test_rate_limit_reset_header_is_the_fallback(stack: ExitStack) -> None:
    router = new_router(stack)
    router.post(AGGREGATE).respond(429, headers={"X-RateLimit-Reset": "12"})
    with pytest.raises(LogsRetryableError) as caught:
        NamedLogSource(logs_config("datadog"), clock=lambda: NOW).summarize(query())
    assert caught.value.retry_after == 12.0


def test_retry_after_wins_over_reset_header(stack: ExitStack) -> None:
    router = new_router(stack)
    router.post(AGGREGATE).respond(429, headers={"Retry-After": "7", "X-RateLimit-Reset": "12"})
    with pytest.raises(LogsRetryableError) as caught:
        NamedLogSource(logs_config("datadog"), clock=lambda: NOW).summarize(query())
    assert caught.value.retry_after == 7.0


def test_partial_events_and_points_are_tolerated(stack: ExitStack) -> None:
    router = new_router(stack)
    iso = "2026-12-01T08:05:00.000Z"
    series = [
        {"time": "2026-12-01T08:00:00.000Z", "value": 2},
        {"time": "2026-12-01T08:05:00.000Z", "value": None},
        {"time": "2026-12-01T08:10:00.000Z", "value": 3},
    ]
    aggregate = {
        "data": {"buckets": [{"by": {}, "computes": {}}, {"by": {}, "computes": {"c0": series}}]}
    }
    events = [
        {"attributes": {"timestamp": iso, "status": "error"}},
        {"attributes": {"timestamp": iso, "message": "", "status": "error"}},
        {"attributes": {"timestamp": iso, "message": "kept", "status": "error"}},
        {"attributes": {"message": "no timestamp"}},
        {"attributes": {"timestamp": "not a time", "message": "bad timestamp"}},
    ]
    router.post(AGGREGATE).respond(200, json=aggregate)
    router.post(SEARCH).respond(200, json={"data": events})
    summary = NamedLogSource(logs_config("datadog"), clock=lambda: NOW).summarize(query())
    assert summary.total == 5
    assert [b.count for b in summary.buckets][:3] == [2, 0, 3]
    assert summary.sampled == 3


def test_response_without_data_is_permanent(stack: ExitStack) -> None:
    router = new_router(stack)
    router.post(AGGREGATE).respond(200, json={"errors": ["nope"]})
    with pytest.raises(LogsPermanentError):
        NamedLogSource(logs_config("datadog"), clock=lambda: NOW).summarize(query())


@pytest.mark.parametrize("endpoint", ["aggregate", "search"])
def test_timed_out_query_is_retryable(stack: ExitStack, endpoint: str) -> None:
    # Ruling R23: `meta.status: "timeout"` comes with partial buckets or events; partial
    # counts are wrong evidence, so the summary fails instead of looking exact.
    router = new_router(stack)
    datadog_routes(router, dataset(), timeout_on=endpoint)
    source = NamedLogSource(logs_config("datadog"), clock=lambda: NOW)
    with pytest.raises(LogsRetryableError, match=f"datadog logs {endpoint} timed out"):
        source.summarize(query())
