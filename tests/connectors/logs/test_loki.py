from __future__ import annotations

import base64
from collections.abc import Callable, Iterator
from contextlib import ExitStack
from datetime import timedelta

import httpx
import pytest
import respx
from contract.log_source_contract import LogSourceContract
from log_support import END, NOW, START, TENANT, dataset, logs_config, loki_routes, query

from firstline.config import LokiBackendConfig
from firstline.connectors.logs import loki
from firstline.connectors.logs.base import LogRecord, LogsPermanentError, LogsRetryableError
from firstline.connectors.logs.loki import LokiBackend
from firstline.connectors.logs.source import NamedLogSource
from firstline.ports.logs import LogSource

BASE = "https://loki.example.com"


@pytest.fixture(autouse=True)
def _token(monkeypatch: pytest.MonkeyPatch) -> None:  # pyright: ignore[reportUnusedFunction]
    monkeypatch.setenv("LOKI_TOKEN", "synthetic")


@pytest.fixture
def stack() -> Iterator[ExitStack]:
    with ExitStack() as s:
        yield s


def new_router(stack: ExitStack) -> respx.MockRouter:
    return stack.enter_context(respx.mock(base_url=BASE, assert_all_called=False))


def source_over(
    router: respx.MockRouter, records: list[LogRecord], *, max_records: int = 1000
) -> NamedLogSource:
    loki_routes(router, records)
    return NamedLogSource(logs_config("loki", max_records=max_records), clock=lambda: NOW)


def line_calls(router: respx.MockRouter) -> list[httpx.Request]:
    return [
        c.request
        for c in router["query_range"].calls
        if not c.request.url.params["query"].startswith("sum(")
    ]


class TestLokiContract(LogSourceContract):
    __test__ = True

    @pytest.fixture
    def kind(self) -> str:
        return "loki"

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
            loki_routes(router, dataset(), fail_status=fail_status)
            cfg = logs_config("loki", max_records=max_records, samples=samples)
            return NamedLogSource(cfg, clock=lambda: NOW)

        return build

    @pytest.fixture
    def sent(self, routers: list[respx.MockRouter]) -> Callable[[], int]:
        return lambda: sum(r["query_range"].call_count + r["labels"].call_count for r in routers)


def test_requests_are_read_only_and_shaped(stack: ExitStack) -> None:
    router = new_router(stack)
    loki_routes(router, dataset())
    cfg = LokiBackendConfig.model_validate(
        {"type": "loki", "url": BASE, "token": "env:LOKI_TOKEN", "org_id": "acme-org"}
    )
    source = NamedLogSource(
        logs_config("loki"), backends={"main": LokiBackend(cfg)}, clock=lambda: NOW
    )
    source.summarize(query())
    source.summarize(query("tenant_lines", args={}, tenant=TENANT))

    calls = [c.request for c in router["query_range"].calls]
    assert len(calls) == 4
    assert all(r.method == "GET" for r in calls)
    for r in calls:
        assert r.headers["Authorization"] == "Bearer synthetic"
        assert r.headers["X-Scope-OrgID"] == "acme-org"
    metric, lines = calls[0].url.params, calls[1].url.params
    assert metric["query"] == 'sum(count_over_time({app="checkout"} [300s]))'
    assert metric["step"] == "300s"
    # evaluated 1ns before each bucket end, so (t-w, t] covers [bucket start, bucket end)
    assert int(metric["start"]) == int((START + timedelta(seconds=300)).timestamp()) * 10**9 - 1
    assert int(metric["end"]) == int(END.timestamp()) * 10**9 - 1
    assert lines["query"] == '{app="checkout"}'
    assert lines["direction"] == "backward"
    assert lines["limit"] == "1000"
    assert int(lines["start"]) == int(START.timestamp()) * 10**9
    assert '{tenant="acme"}' in calls[2].url.params["query"]
    assert '{tenant="acme"}' in calls[3].url.params["query"]


def test_basic_auth_with_username(stack: ExitStack) -> None:
    router = new_router(stack)
    loki_routes(router, dataset())
    cfg = LokiBackendConfig.model_validate(
        {"type": "loki", "url": BASE, "token": "env:LOKI_TOKEN", "username": "12345"}
    )
    backend = LokiBackend(cfg)
    assert backend.check(NOW) == "OK (3 labels in the last 5 minutes)"
    sent = router["labels"].calls.last.request.headers["Authorization"]
    assert sent == "Basic " + base64.b64encode(b"12345:synthetic").decode()
    assert "X-Scope-OrgID" not in router["labels"].calls.last.request.headers


def test_429_carries_retry_after(stack: ExitStack) -> None:
    router = new_router(stack)
    router.get("/loki/api/v1/query_range").respond(429, headers={"Retry-After": "7"})
    source = NamedLogSource(logs_config("loki"), clock=lambda: NOW)
    with pytest.raises(LogsRetryableError) as caught:
        source.summarize(query())
    assert caught.value.retry_after == 7.0


def test_paging_walks_backwards(stack: ExitStack, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(loki, "PAGE_LIMIT", 7)
    router = new_router(stack)
    summary = source_over(router, dataset()).summarize(query())
    assert summary.total == 30
    assert summary.sampled == 30
    assert summary.truncated is False
    pages = line_calls(router)
    ends = [int(p.url.params["end"]) for p in pages]
    assert ends == sorted(ends, reverse=True)
    assert len(set(ends)) == len(ends)
    assert all(p.url.params["direction"] == "backward" for p in pages)


def test_paging_keeps_lines_tied_at_a_page_edge(
    stack: ExitStack, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(loki, "PAGE_LIMIT", 4)
    tied = [LogRecord(START + timedelta(minutes=1), f"line {i}", "error") for i in range(3)]
    tied.append(LogRecord(START + timedelta(minutes=2), "newest", "error"))
    tied.append(LogRecord(START, "oldest", "error"))
    summary = source_over(new_router(stack), tied).summarize(query())
    assert summary.sampled == 5
    assert summary.truncated is False


def test_page_cap_truncates(stack: ExitStack, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(loki, "PAGE_LIMIT", 7)
    monkeypatch.setattr(loki, "MAX_PAGES", 2)
    router = new_router(stack)
    summary = source_over(router, dataset()).summarize(query())
    assert len(line_calls(router)) == 2
    assert 7 < summary.sampled <= 14  # lines tied at a page edge come back once and are skipped
    assert summary.truncated is True
    assert summary.total == 30


def test_paging_stops_without_progress(stack: ExitStack, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(loki, "PAGE_LIMIT", 3)
    router = new_router(stack)
    stuck = [
        {"stream": {"level": "error"}, "values": [["1796112300000000000", f"m{i}"]]}
        for i in range(3)
    ]

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.params["query"].startswith("sum("):
            data = {"resultType": "matrix", "result": []}
        else:
            data = {"resultType": "streams", "result": stuck}
        return httpx.Response(200, json={"status": "success", "data": data})

    router.get("/loki/api/v1/query_range").mock(side_effect=answer)
    source = NamedLogSource(logs_config("loki"), clock=lambda: NOW)
    summary = source.summarize(query())
    assert summary.truncated is True
    assert summary.sampled == 3
    assert router.calls.call_count == 3  # one metric request, then the page and its repeat


def test_empty_response_gives_zero_summary(stack: ExitStack) -> None:
    router = new_router(stack)
    empty = {"status": "success", "data": {"resultType": "matrix", "result": []}}
    router.get("/loki/api/v1/query_range").respond(200, json=empty)
    summary = NamedLogSource(logs_config("loki"), clock=lambda: NOW).summarize(query())
    assert summary.total == 0
    assert [b.count for b in summary.buckets] == [0] * 24
    assert summary.error_kinds == []
    assert summary.truncated is False


def test_timeout_is_retryable(stack: ExitStack) -> None:
    router = new_router(stack)
    router.get("/loki/api/v1/query_range").mock(side_effect=httpx.ReadTimeout("slow"))
    with pytest.raises(LogsRetryableError):
        NamedLogSource(logs_config("loki"), clock=lambda: NOW).summarize(query())


def test_malformed_json_is_permanent(stack: ExitStack) -> None:
    router = new_router(stack)
    router.get("/loki/api/v1/query_range").respond(200, text="<html>not json</html>")
    with pytest.raises(LogsPermanentError):
        NamedLogSource(logs_config("loki"), clock=lambda: NOW).summarize(query())


def test_lines_on_bucket_and_window_edges_are_counted_where_they_start(stack: ExitStack) -> None:
    edge = [
        LogRecord(START, "at window start", "info"),
        LogRecord(START + timedelta(seconds=300), "at bucket start", "info"),
        LogRecord(START + timedelta(seconds=299), "just before", "info"),
        LogRecord(START + timedelta(seconds=300, milliseconds=1), "just after", "info"),
        LogRecord(END - timedelta(seconds=300), "last bucket start", "info"),
        LogRecord(END, "at window end", "info"),
    ]
    summary = source_over(new_router(stack), edge).summarize(query())
    counts = [b.count for b in summary.buckets]
    assert counts[0] == 2  # START and START+299s
    assert counts[1] == 2  # START+300s and START+300.001s
    assert counts[23] == 1
    assert sum(counts) == summary.total == 5  # the line at END is outside the window


def test_default_error_filter_matches_message_text(stack: ExitStack) -> None:
    mixed = [
        LogRecord(START + timedelta(minutes=1), "retrying after Error in handler", "info"),
        LogRecord(START + timedelta(minutes=2), "unhandled EXCEPTION", "info"),
        LogRecord(START + timedelta(minutes=3), "the sky is falling", "error"),
        LogRecord(START + timedelta(minutes=4), "all quiet", None),
    ]
    loki_routes(new_router(stack), mixed)
    source = NamedLogSource(logs_config("loki", loki_default_filter=True), clock=lambda: NOW)
    summary = source.summarize(query(errors_only=True))
    assert summary.total == 2
    assert summary.sampled == 2
    assert source.summarize(query()).total == 4


def test_build_backend_makes_a_loki_backend() -> None:
    backend = NamedLogSource(logs_config("loki"), clock=lambda: NOW).backend("main")
    assert isinstance(backend, LokiBackend)
    assert backend.kind == "loki"


def test_check_reports_labels(stack: ExitStack) -> None:
    router = new_router(stack)
    loki_routes(router, [])
    backend = NamedLogSource(logs_config("loki"), clock=lambda: NOW).backend("main")
    assert backend.check(NOW) == "OK (3 labels in the last 5 minutes)"
    assert router["labels"].calls.last.request.method == "GET"
