from __future__ import annotations

import base64
import json
from collections.abc import Callable, Iterator
from contextlib import ExitStack
from datetime import timedelta
from typing import Any

import httpx
import pytest
import respx
from contract.log_source_contract import LogSourceContract
from log_support import END, NOW, START, TENANT, dataset, elastic_routes, logs_config, query

from firstline.config import ElasticBackendConfig
from firstline.connectors.logs import elastic
from firstline.connectors.logs.base import LogRecord, LogsPermanentError, LogsRetryableError
from firstline.connectors.logs.elastic import ElasticBackend
from firstline.connectors.logs.source import NamedLogSource
from firstline.ports.logs import LogSource

BASE = "https://search.example.com:9200"
SEARCH = "/logs-app/_search"
MS = 1000


@pytest.fixture(autouse=True)
def _keys(monkeypatch: pytest.MonkeyPatch) -> None:  # pyright: ignore[reportUnusedFunction]
    monkeypatch.setenv("ES_API_KEY", "synthetic-key")
    monkeypatch.setenv("ES_PASSWORD", "synthetic-password")


@pytest.fixture
def stack() -> Iterator[ExitStack]:
    with ExitStack() as s:
        yield s


def new_router(stack: ExitStack) -> respx.MockRouter:
    return stack.enter_context(respx.mock(base_url=BASE, assert_all_called=False))


def source_over(
    router: respx.MockRouter,
    records: list[LogRecord],
    *,
    max_records: int = 1000,
    **routes: Any,
) -> NamedLogSource:
    elastic_routes(router, records, **routes)
    return NamedLogSource(logs_config("elasticsearch", max_records=max_records), clock=lambda: NOW)


def calls(router: respx.MockRouter) -> list[httpx.Request]:
    return [c.request for c in router["search"].calls]


def body(request: httpx.Request) -> dict[str, Any]:
    return json.loads(request.content)


def respond(router: respx.MockRouter, payload: dict[str, Any]) -> NamedLogSource:
    router.post(SEARCH, name="search").respond(200, json=payload)
    return NamedLogSource(logs_config("elasticsearch"), clock=lambda: NOW)


class TestElasticContract(LogSourceContract):
    __test__ = True

    @pytest.fixture
    def kind(self) -> str:
        return "elasticsearch"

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
            elastic_routes(router, dataset(), fail_status=fail_status)
            cfg = logs_config("elasticsearch", max_records=max_records, samples=samples)
            return NamedLogSource(cfg, clock=lambda: NOW)

        return build

    @pytest.fixture
    def sent(self, routers: list[respx.MockRouter]) -> Callable[[], int]:
        return lambda: sum(r["search"].call_count for r in routers)


def test_requests_are_read_only_and_shaped(stack: ExitStack) -> None:
    router = new_router(stack)
    elastic_routes(router, dataset())
    source = NamedLogSource(logs_config("elasticsearch"), clock=lambda: NOW)
    source.summarize(query())
    source.summarize(query("tenant_lines", args={}, tenant=TENANT))

    sent = calls(router)
    assert [(r.method, r.url.path, r.url.query) for r in sent] == [("POST", SEARCH, b"")] * 2
    assert all(r.headers["Authorization"] == "ApiKey synthetic-key" for r in sent)
    rng = {
        "range": {
            "@timestamp": {
                "gte": "2026-12-01T08:00:00.000Z",
                "lt": "2026-12-01T10:00:00.000Z",
                "format": "strict_date_optional_time",
            }
        }
    }
    first = body(sent[0])
    assert first == {
        "size": 1000,
        "sort": [{"@timestamp": {"order": "desc"}}],
        "_source": ["@timestamp", "message", "log.level"],
        "track_total_hits": False,
        "query": {
            "bool": {
                "filter": [{"bool": {"filter": [{"term": {"service.name": "checkout"}}]}}, rng]
            }
        },
        "aggs": {
            "per_bucket": {
                "date_histogram": {
                    "field": "@timestamp",
                    "fixed_interval": "300s",
                    "min_doc_count": 0,
                    "extended_bounds": {
                        "min": int(START.timestamp()) * MS,
                        "max": int(END.timestamp()) * MS - 1,
                    },
                }
            }
        },
    }
    tenant = body(sent[1])["query"]["bool"]["filter"][0]
    assert {"term": {"tenant.id": "acme"}} in tenant["bool"]["filter"]

    backend = source.backend("main")
    assert isinstance(backend, ElasticBackend)
    client: httpx.Client = backend._client  # pyright: ignore[reportPrivateUsage]
    assert not {"authorization"} & {k.lower() for k in client.headers}
    assert "synthetic-key" not in str(sent[0].url)


def test_basic_auth(stack: ExitStack) -> None:
    router = new_router(stack)
    cfg = logs_config("elasticsearch")
    cfg.backends["main"] = ElasticBackendConfig.model_validate(
        {
            "type": "elasticsearch",
            "url": BASE,
            "username": "reader",
            "password": "env:ES_PASSWORD",
        }
    )
    elastic_routes(router, dataset())
    NamedLogSource(cfg, clock=lambda: NOW).summarize(query())
    header = calls(router)[0].headers["Authorization"]
    assert header == "Basic " + base64.b64encode(b"reader:synthetic-password").decode()
    assert "synthetic-password" not in str(calls(router)[0].url)


def test_pages_beyond_the_first_have_no_aggregation(
    stack: ExitStack, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(elastic, "PAGE_LIMIT", 7)
    router = new_router(stack)
    source_over(router, dataset()).summarize(query())
    pages = [body(r) for r in calls(router)]
    assert "aggs" in pages[0]
    assert all("aggs" not in p for p in pages[1:])
    assert "search_after" not in pages[0]


@pytest.mark.parametrize("flat", [False, True])
@pytest.mark.parametrize("epoch_ms", [False, True])
def test_nested_and_flat_fields(stack: ExitStack, flat: bool, epoch_ms: bool) -> None:
    router = new_router(stack)
    source = source_over(router, dataset(), flat=flat, epoch_ms=epoch_ms)
    summary = source.summarize(query(errors_only=True))
    assert summary.total == 20
    assert summary.sampled == 20
    assert [k.count for k in summary.error_kinds] == [12, 8]


def test_errors_only_filters_on_the_level_field(stack: ExitStack) -> None:
    router = new_router(stack)
    source_over(router, dataset()).summarize(query(errors_only=True))
    flt = body(calls(router)[0])["query"]["bool"]["filter"][0]["bool"]["filter"]
    assert flt[-1]["terms"]["log.level"][0] == "error"


def test_search_after_paging(stack: ExitStack, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(elastic, "PAGE_LIMIT", 7)
    router = new_router(stack)
    # Distinct instants, so a strictly-after cursor loses nothing at page boundaries.
    records = [LogRecord(START + timedelta(minutes=i), f"m{i}", "error") for i in range(30)]
    summary = source_over(router, records).summarize(query())
    assert summary.total == 30
    assert summary.sampled == 30
    assert summary.truncated is False
    pages = [body(r) for r in calls(router)]
    assert len(pages) == 5
    assert [p["size"] for p in pages] == [7, 7, 7, 7, 7]
    assert "search_after" not in pages[0]
    seventh_newest = int((START + timedelta(minutes=23)).timestamp()) * MS
    assert pages[1]["search_after"] == [seventh_newest]


def test_page_cap_truncates(stack: ExitStack, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(elastic, "PAGE_LIMIT", 7)
    monkeypatch.setattr(elastic, "MAX_PAGES", 2)
    router = new_router(stack)
    records = [LogRecord(START + timedelta(minutes=i), f"m{i}", "error") for i in range(30)]
    summary = source_over(router, records).summarize(query())
    assert len(calls(router)) == 2
    assert summary.sampled == 14
    assert summary.truncated is True
    assert summary.total == 30


def test_paging_stops_without_progress(stack: ExitStack) -> None:
    router = new_router(stack)
    hit = {"_source": {"@timestamp": "2026-12-01T08:05:00Z", "message": "m", "log.level": "error"}}
    hits = [hit, dict(hit)]
    router.post(SEARCH, name="search").respond(200, json={"hits": {"hits": hits}})
    summary = NamedLogSource(
        logs_config("elasticsearch", max_records=2), clock=lambda: NOW
    ).summarize(query())
    assert len(calls(router)) == 1  # no `sort` to continue from
    assert summary.sampled == 2
    assert summary.truncated is True


def test_paging_stops_when_the_cursor_does_not_advance(
    stack: ExitStack, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(elastic, "PAGE_LIMIT", 2)
    router = new_router(stack)
    hit = {
        "_source": {"@timestamp": "2026-12-01T08:05:00Z", "message": "m"},
        "sort": [1_796_112_300_000],
    }
    summary = respond(router, {"hits": {"hits": [hit, hit]}}).summarize(query())
    assert len(calls(router)) == 2  # the second page repeats the cursor, so paging stops
    assert summary.sampled == 4
    assert summary.truncated is True


def test_empty_response_gives_zero_summary(stack: ExitStack) -> None:
    router = new_router(stack)
    summary = respond(router, {"hits": {"hits": []}}).summarize(query())
    assert summary.total == 0
    assert [b.count for b in summary.buckets] == [0] * 24
    assert summary.error_kinds == []
    assert summary.truncated is False


def test_opensearch_shape(stack: ExitStack) -> None:
    router = new_router(stack)
    summary = source_over(router, dataset(), total_as_int=True).summarize(query())
    assert summary.total == 30
    assert summary.sampled == 30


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


def test_level_match_is_case_sensitive(stack: ExitStack) -> None:
    records = [
        LogRecord(START + timedelta(minutes=1), "lower", "error"),
        LogRecord(START + timedelta(minutes=2), "shouting", "ERROR"),
        LogRecord(START + timedelta(minutes=3), "mixed", "Error"),
        LogRecord(START + timedelta(minutes=4), "unlisted", "Warning"),
    ]
    summary = source_over(new_router(stack), records).summarize(query(errors_only=True))
    assert summary.total == 3


def test_rate_limit_is_retryable(stack: ExitStack) -> None:
    router = new_router(stack)
    router.post(SEARCH, name="search").respond(429, headers={"Retry-After": "7"})
    with pytest.raises(LogsRetryableError) as caught:
        NamedLogSource(logs_config("elasticsearch"), clock=lambda: NOW).summarize(query())
    assert caught.value.retry_after == 7.0


def test_timeout_is_retryable(stack: ExitStack) -> None:
    router = new_router(stack)
    router.post(SEARCH, name="search").mock(side_effect=httpx.ReadTimeout("slow"))
    with pytest.raises(LogsRetryableError):
        NamedLogSource(logs_config("elasticsearch"), clock=lambda: NOW).summarize(query())


def test_malformed_json_is_permanent(stack: ExitStack) -> None:
    router = new_router(stack)
    router.post(SEARCH, name="search").respond(200, text="<html>not json</html>")
    with pytest.raises(LogsPermanentError):
        NamedLogSource(logs_config("elasticsearch"), clock=lambda: NOW).summarize(query())


def test_response_without_hits_is_permanent(stack: ExitStack) -> None:
    router = new_router(stack)
    with pytest.raises(LogsPermanentError):
        respond(router, {"error": "nope"}).summarize(query())


def test_partial_hits_and_buckets_are_tolerated(stack: ExitStack) -> None:
    router = new_router(stack)
    iso = "2026-12-01T08:05:00Z"
    first = int(START.timestamp()) * MS
    buckets = [
        {"key": first, "doc_count": 2},
        {"doc_count": 9},
        {"key": first + 300_000},
        {"key": first + 600_000, "doc_count": 3},
    ]
    hits = [
        {"_source": {"@timestamp": iso, "log.level": "error"}, "sort": [3]},
        {"_source": {"@timestamp": iso, "message": "kept", "log.level": "error"}, "sort": [2]},
        {"_source": {"message": "no timestamp"}, "sort": [1]},
        {"_source": {"@timestamp": "not a time", "message": "bad timestamp"}, "sort": [0]},
        {"sort": [-1]},
    ]
    payload = {"hits": {"hits": hits}, "aggregations": {"per_bucket": {"buckets": buckets}}}
    summary = respond(router, payload).summarize(query())
    assert summary.total == 5
    assert [b.count for b in summary.buckets][:3] == [2, 0, 3]
    assert summary.sampled == 2


@pytest.mark.parametrize("page", [0, 1])
def test_timed_out_search_is_retryable(
    stack: ExitStack, monkeypatch: pytest.MonkeyPatch, page: int
) -> None:
    # Ruling R23: a timed-out search returns 200 with partial hits and buckets; partial
    # counts are wrong evidence, so the summary fails instead of looking exact.
    monkeypatch.setattr(elastic, "PAGE_LIMIT", 7)
    router = new_router(stack)
    source = source_over(router, dataset(), timed_out_page=page)
    with pytest.raises(LogsRetryableError, match="elasticsearch search timed out"):
        source.summarize(query())
    assert len(calls(router)) == page + 1


def test_failed_shards_are_permanent(stack: ExitStack) -> None:
    # Ruling R23: some shards failed (say an index without the timestamp mapping), so the
    # hits and the histogram cover only part of the data.
    router = new_router(stack)
    source = source_over(router, dataset(), failed_shards=2)
    with pytest.raises(LogsPermanentError, match="elasticsearch search failed on 2 shards"):
        source.summarize(query())


def test_index_patterns_are_posted_to_the_exact_path(stack: ExitStack) -> None:
    router = new_router(stack)
    cfg = logs_config("elasticsearch")
    cfg.queries["checkout"].indexes = ["logs-*", "audit-2026.12"]
    router.post(url__regex=r"/logs-\*,audit-2026\.12/_search$", name="search").respond(
        200, json={"hits": {"hits": []}}
    )
    NamedLogSource(cfg, clock=lambda: NOW).summarize(query())
    assert calls(router)[0].url.path == "/logs-*,audit-2026.12/_search"


def test_unlisted_index_group_is_refused(stack: ExitStack) -> None:
    backend = NamedLogSource(logs_config("elasticsearch"), clock=lambda: NOW).backend("main")
    assert isinstance(backend, ElasticBackend)
    client: httpx.Client = backend._client  # pyright: ignore[reportPrivateUsage]
    with pytest.raises(Exception, match="read-only"):
        client.post("/other/_search", json={})


def test_build_backend_makes_an_elastic_backend() -> None:
    backend = NamedLogSource(logs_config("elasticsearch"), clock=lambda: NOW).backend("main")
    assert isinstance(backend, ElasticBackend)
    assert backend.kind == "elasticsearch"


def test_check(stack: ExitStack) -> None:
    router = new_router(stack)
    elastic_routes(router, [])
    backend = NamedLogSource(logs_config("elasticsearch"), clock=lambda: NOW).backend("main")
    assert backend.check(NOW) == "OK (index reachable)"
    assert body(calls(router)[-1]) == {"size": 0, "terminate_after": 1, "track_total_hits": False}
