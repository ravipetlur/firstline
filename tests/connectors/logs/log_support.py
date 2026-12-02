"""Canonical synthetic log dataset and configs shared by every LogSource backend test."""

from __future__ import annotations

import base64
import json
import re
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import respx

from firstline.config import LogsConfig
from firstline.connectors.logs.base import LogRecord
from firstline.ports.logs import LogQuery

START = datetime(2026, 12, 1, 8, 0, tzinfo=UTC)
END = START + timedelta(hours=2)
NOW = START + timedelta(hours=4)
TENANT = "acme"

TOTAL = 30
ERRORS = 20
KIND_PAYMENT = "payment declined for order <NUM> user <EMAIL> from <IP>"
KIND_TIMEOUT = "timeout after <NUM>ms calling <URL>"
KIND_REQUEST = "request <UUID> completed in <NUM>ms"
KIND_CACHE = "cache miss key=<ID>"

UUIDS = (
    "3f2b8c1e-9a4d-4e7b-8c21-5d6e7f8a9b0c",
    "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d",
    "b7e6d5c4-3a2f-4b1e-9d8c-7a6b5c4d3e2f",
    "c0ffee12-3456-4789-abcd-ef0123456789",
    "d4e5f6a7-b8c9-4d0e-a1b2-c3d4e5f6a7b8",
    "e9f8a7b6-c5d4-4e3f-b2a1-0f9e8d7c6b5a",
)


def _at(hour: int, minute: int, step: int, i: int) -> datetime:
    return datetime(2026, 12, 1, hour, minute, tzinfo=UTC) + timedelta(minutes=step * i)


def dataset() -> list[LogRecord]:
    records: list[LogRecord] = []
    for i in range(12):
        records.append(
            LogRecord(
                _at(8, 5, 5, i),
                f"payment declined for order {81230 + i} user buyer{i}@acme.example"
                f" from 203.0.113.{10 + i}",
                "error",
            )
        )
    for i in range(8):
        records.append(
            LogRecord(
                _at(9, 2, 7, i),
                "timeout after 3000ms calling https://billing.acme.example/v1/charges"
                f"?token=tok{i}A9f8e7d6c5",
                "error",
            )
        )
    for i, uuid in enumerate(UUIDS):
        records.append(
            LogRecord(_at(8, 10, 15, i), f"request {uuid} completed in {10 + i}ms", "info")
        )
    for i in range(4):
        records.append(
            LogRecord(_at(8, 30, 20, i), f"cache miss key=sess_{i}A1b2C3d4E5f6G7h8", "warn")
        )
    records.append(LogRecord(_at(7, 55, 0, 0), "disk pressure on node-1", "error"))
    records.append(LogRecord(_at(10, 5, 0, 0), "disk pressure on node-2", "error"))
    return records


def expected_buckets(
    records: list[LogRecord], start: datetime, end: datetime, width: int
) -> list[int]:
    counts = [0] * (int((end - start).total_seconds()) // width)
    for r in records:
        if start <= r.timestamp < end:
            counts[int((r.timestamp - start).total_seconds()) // width] += 1
    return counts


LOKI_LEVEL_FILTER = '| level=~"(?i)error|fatal|critical"'


def logs_config(
    kind: str, *, max_records: int = 1000, samples: int = 0, loki_default_filter: bool = False
) -> LogsConfig:
    """Config for `kind`.

    Loki queries get an operator `error_filter` on the level label (the dataset's levels are
    labels, not words in the message) unless `loki_default_filter` keeps the built-in regex.
    """
    backend: dict[str, Any]
    checkout: Any
    tenant_lines: Any
    extra: dict[str, Any] = {}
    if kind == "loki":
        backend = {"type": "loki", "url": "https://loki.example.com", "token": "env:LOKI_TOKEN"}
        checkout, tenant_lines = '{app="${service}"}', '{tenant="${tenant}"}'
        if not loki_default_filter:
            extra = {"error_filter": LOKI_LEVEL_FILTER}
    elif kind == "fake":
        backend = {"type": "loki", "url": "http://logs.invalid"}
        checkout, tenant_lines = '{app="${service}"}', '{tenant="${tenant}"}'
    elif kind == "datadog":
        backend = {
            "type": "datadog",
            "site": "datadoghq.com",
            "api_key": "env:DD_API_KEY",
            "app_key": "env:DD_APP_KEY",
        }
        checkout, tenant_lines = 'service:"${service}"', '@tenant:"${tenant}"'
    elif kind == "elasticsearch":
        backend = {
            "type": "elasticsearch",
            "url": "https://search.example.com:9200",
            "api_key": "env:ES_API_KEY",
        }
        checkout = {"term": {"service.name": "${service}"}}
        tenant_lines = {"term": {"tenant.id": "${tenant}"}}
        extra = {"indexes": ["logs-app"]}
    else:
        raise ValueError(f"unknown log backend kind {kind!r}")
    return LogsConfig.model_validate(
        {
            "max_records": max_records,
            "tenants": {"acme-org": TENANT},
            "backends": {"main": backend},
            "queries": {
                "checkout": {
                    "backend": "main",
                    "description": "checkout service logs",
                    "template": checkout,
                    "params": {"service": {"type": "string"}},
                    "samples": samples,
                    **extra,
                },
                "tenant_lines": {
                    "backend": "main",
                    "description": "tenant scoped logs",
                    "template": tenant_lines,
                    "samples": samples,
                    **extra,
                },
            },
        }
    )


def query(name: str = "checkout", **kw: Any) -> LogQuery:
    fields: dict[str, Any] = {"name": name, "start": START, "end": END}
    if name == "checkout":
        fields["args"] = {"service": "checkout"}
    fields.update(kw)
    return LogQuery(**fields)


def _ns(moment: datetime) -> int:
    return int(moment.timestamp()) * 10**9 + moment.microsecond * 1000


_LINE_FILTER = re.compile(r'\|~ "((?:[^"\\]|\\.)*)"')
_LABEL_FILTER = re.compile(r'\| (?:level|detected_level)=~"((?:[^"\\]|\\.)*)"')


def _unquote(raw: str) -> str:
    return re.sub(r"\\(.)", r"\1", raw)


def _passes(query: str, record: LogRecord) -> bool:
    """Apply the LogQL filters in `query`: `|~` searches the line, label matchers are anchored."""
    for raw in _LINE_FILTER.findall(query):
        if re.search(_unquote(raw), record.message) is None:
            return False
    for raw in _LABEL_FILTER.findall(query):
        if re.fullmatch(_unquote(raw), record.level or "") is None:
            return False
    return True


def loki_routes(
    router: respx.MockRouter, records: list[LogRecord], *, fail_status: int | None = None
) -> None:
    """Answer Loki's `query_range` and `labels` from `records`, like the real API would.

    Range vectors are left-open and right-closed: a point at `t` counts `t - w < ts <= t`, and
    its timestamp has millisecond precision. `|~ "re"` searches the message and
    `| level=~"re"` matches the whole level label. Lines honour `limit`, an exclusive `end` and
    `direction=backward`.
    """

    def query_range(request: httpx.Request) -> httpx.Response:
        if fail_status is not None:
            return httpx.Response(fail_status, text="failure")
        params = request.url.params
        query = params["query"]
        start, end = int(params["start"]), int(params["end"])
        kept = [r for r in records if _passes(query, r)]
        stats = {"summary": {"bytesProcessedPerSecond": 0, "totalLinesProcessed": len(kept)}}
        if query.startswith("sum(count_over_time("):
            width = int(params["step"].removesuffix("s")) * 10**9
            values: list[list[Any]] = []
            for t in range(start, end + 1, width):
                n = sum(1 for r in kept if t - width < _ns(r.timestamp) <= t)
                if n:
                    values.append([t // 10**6 / 1000, str(n)])
            matrix: list[dict[str, Any]] = [{"metric": {}, "values": values}] if values else []
            data = {"resultType": "matrix", "result": matrix, "stats": stats}
            return httpx.Response(200, json={"status": "success", "data": data})
        assert params["direction"] == "backward"
        window = sorted(
            (r for r in kept if start <= _ns(r.timestamp) < end),
            key=lambda r: r.timestamp,
            reverse=True,
        )[: int(params["limit"])]
        grouped: dict[str | None, list[list[str]]] = {}
        for r in window:
            grouped.setdefault(r.level, []).append([str(_ns(r.timestamp)), r.message])
        streams = [
            {"stream": {"app": "checkout", **({"level": lvl} if lvl else {})}, "values": vals}
            for lvl, vals in grouped.items()
        ]
        data = {"resultType": "streams", "result": streams, "stats": stats}
        return httpx.Response(200, json={"status": "success", "data": data})

    def labels(request: httpx.Request) -> httpx.Response:
        if fail_status is not None:
            return httpx.Response(fail_status, text="failure")
        return httpx.Response(200, json={"status": "success", "data": ["app", "level", "tenant"]})

    router.get("/loki/api/v1/query_range", name="query_range").mock(side_effect=query_range)
    router.get("/loki/api/v1/labels", name="labels").mock(side_effect=labels)


_DD_STATUS = re.compile(r"status:\(([^)]*)\)")
_DD_INTERVAL = re.compile(r"(\d+)([mh])")


def _dd_iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _dd_matches(query: str, record: LogRecord) -> bool:
    """`status:(a OR b)` filters by the record's status, case-insensitively.

    `service:"x"` and `@tenant:"x"` clauses are accepted without filtering: every dataset
    record belongs to the queried service and tenant.
    """
    for group in _DD_STATUS.findall(query):
        wanted = {w.strip().lower() for w in re.split(r"\bOR\b", group) if w.strip()}
        if (record.level or "").lower() not in wanted:
            return False
    return True


def datadog_routes(
    router: respx.MockRouter,
    records: list[LogRecord],
    *,
    fail_status: int | None = None,
    timeout_on: str | None = None,
) -> None:
    """Answer Datadog's logs search and aggregate endpoints from `records`.

    `from` is inclusive and `to` exclusive. Search is newest first with an opaque cursor
    (`meta.page.after`, absent on the last page). Aggregate buckets start on interval-aligned
    times and empty buckets are omitted. Both need the API and application key headers.
    `timeout_on` ("search" or "aggregate") makes that endpoint answer like a query that ran
    out of time: HTTP 200, `meta.status: "timeout"` and only part of the data.
    """

    def window(body: dict[str, Any]) -> list[LogRecord]:
        flt = body["filter"]
        start = datetime.fromisoformat(flt["from"])
        end = datetime.fromisoformat(flt["to"])
        return [r for r in records if start <= r.timestamp < end and _dd_matches(flt["query"], r)]

    def rejected(request: httpx.Request) -> httpx.Response | None:
        if fail_status is not None:
            return httpx.Response(fail_status, text="failure")
        if not request.headers.get("DD-API-KEY") or not request.headers.get("DD-APPLICATION-KEY"):
            return httpx.Response(403, json={"errors": ["Forbidden"]})
        return None

    def search(request: httpx.Request) -> httpx.Response:
        if (bad := rejected(request)) is not None:
            return bad
        body = json.loads(request.content)
        assert body["sort"] == "-timestamp"
        page = body["page"]
        offset = int(base64.b64decode(page["cursor"]).decode()) if "cursor" in page else 0
        matched = sorted(window(body), key=lambda r: r.timestamp, reverse=True)
        chunk = matched[offset : offset + page["limit"]]
        meta: dict[str, Any] = {"elapsed": 12, "status": "done", "request_id": "synthetic"}
        if timeout_on == "search":
            chunk = chunk[: max(1, len(chunk) // 2)]
            meta["status"] = "timeout"
        if offset + len(chunk) < len(matched):
            after = base64.b64encode(str(offset + len(chunk)).encode()).decode()
            meta["page"] = {"after": after}
        data = [
            {
                "id": f"log-{offset + i}",
                "type": "log",
                "attributes": {
                    "timestamp": _dd_iso(r.timestamp),
                    "message": r.message,
                    **({"status": r.level} if r.level else {}),
                    "tags": ["service:checkout"],
                },
            }
            for i, r in enumerate(chunk)
        ]
        return httpx.Response(200, json={"data": data, "meta": meta})

    def aggregate(request: httpx.Request) -> httpx.Response:
        if (bad := rejected(request)) is not None:
            return bad
        body = json.loads(request.content)
        match = _DD_INTERVAL.fullmatch(body["compute"][0]["interval"])
        assert match is not None
        width = int(match[1]) * (60 if match[2] == "m" else 3600)
        counts: dict[int, int] = {}
        for r in window(body):
            slot = int(r.timestamp.timestamp()) // width * width
            counts[slot] = counts.get(slot, 0) + 1
        series = [
            {"time": _dd_iso(datetime.fromtimestamp(t, UTC)), "value": n}
            for t, n in sorted(counts.items())
        ]
        meta = {"elapsed": 9, "status": "done", "request_id": "synthetic"}
        if timeout_on == "aggregate":
            series = series[: len(series) // 2]
            meta["status"] = "timeout"
        buckets = [{"by": {}, "computes": {"c0": series}}] if series else []
        return httpx.Response(200, json={"data": {"buckets": buckets}, "meta": meta})

    router.post("/api/v2/logs/events/search", name="search").mock(side_effect=search)
    router.post("/api/v2/logs/analytics/aggregate", name="aggregate").mock(side_effect=aggregate)


_ES_LEVEL = "log.level"


def _es_ms(moment: datetime) -> int:
    return int(moment.timestamp() * 1000)


def _es_parse(value: Any) -> int:
    """A `range` bound: ISO 8601 text (strict_date_optional_time) or epoch milliseconds."""
    if isinstance(value, int | float):
        return int(value)
    parsed = datetime.fromisoformat(value)
    return _es_ms(parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC))


def _es_match(clause: dict[str, Any], record: LogRecord) -> bool:
    """Evaluate one filter clause like Elasticsearch would.

    `range` on the timestamp uses `gte` inclusive and `lt` exclusive. `term`/`terms` on the level
    field are exact, case-sensitive keyword matches. `term` clauses on other fields (service,
    tenant) are accepted without filtering: every dataset record belongs to the queried service
    and tenant.
    """
    ((kind, spec),) = clause.items()
    if kind == "bool":
        return all(_es_match(c, record) for c in spec.get("filter", []))
    if kind == "range":
        ((field, bounds),) = spec.items()
        assert field == "@timestamp"
        moment = _es_ms(record.timestamp)
        if "gte" in bounds and moment < _es_parse(bounds["gte"]):
            return False
        return not ("lt" in bounds and moment >= _es_parse(bounds["lt"]))
    if kind in ("term", "terms"):
        ((field, wanted),) = spec.items()
        if field != _ES_LEVEL:
            return True
        values = wanted if kind == "terms" else [wanted]
        return record.level is not None and record.level in values
    raise AssertionError(f"unsupported clause {kind!r}")


def elastic_routes(
    router: respx.MockRouter,
    records: list[LogRecord],
    *,
    index: str = "logs-app",
    fail_status: int | None = None,
    flat: bool = False,
    epoch_ms: bool = False,
    total_as_int: bool = False,
    timed_out_page: int | None = None,
    failed_shards: int = 0,
) -> None:
    """Answer Elasticsearch's `_search` for `index` from `records`, like the real API would.

    The body's `bool.filter` clauses are applied; hits come newest first with a `sort` array
    (epoch milliseconds) and honour `size` and `search_after` (strictly after the given value).
    `_source` is trimmed to the requested fields, nested (`{"log": {"level": ..}}`) or `flat`
    (`{"log.level": ..}`); timestamps are ISO text or, with `epoch_ms`, epoch milliseconds. A
    `date_histogram` aggregation comes back on the request that asked for it, with `key` in epoch
    milliseconds and empty buckets filled within `extended_bounds` when `min_doc_count` is 0.
    Requests need an `Authorization` header.

    Partial results still answer HTTP 200: from request number `timed_out_page` (0-based) on,
    the search reports `timed_out: true`; with `failed_shards`, that many of the index's shards
    report a failure. Either way hits and buckets cover only part of the data.
    """
    served = 0

    def source(record: LogRecord, wanted: list[str]) -> dict[str, Any]:
        stamp: Any = _es_ms(record.timestamp) if epoch_ms else record.timestamp.isoformat()
        fields: dict[str, Any] = {"@timestamp": stamp, "message": record.message}
        if record.level is not None:
            fields[_ES_LEVEL] = record.level
        out: dict[str, Any] = {}
        for name, value in fields.items():
            if name not in wanted:
                continue
            if flat:
                out[name] = value
                continue
            node = out
            *parents, leaf = name.split(".")
            for part in parents:
                node = node.setdefault(part, {})
            node[leaf] = value
        return out

    def histogram(spec: dict[str, Any], matched: list[LogRecord]) -> dict[str, Any]:
        assert spec["field"] == "@timestamp"
        width = int(spec["fixed_interval"].removesuffix("s")) * 1000
        counts: dict[int, int] = {}
        for r in matched:
            slot = _es_ms(r.timestamp) // width * width
            counts[slot] = counts.get(slot, 0) + 1
        if spec.get("min_doc_count", 1) == 0:
            bounds = spec["extended_bounds"]
            for slot in range(bounds["min"] // width * width, bounds["max"] + 1, width):
                counts.setdefault(slot, 0)
        buckets = [{"key": k, "doc_count": n} for k, n in sorted(counts.items())]
        return {"buckets": buckets}

    def search(request: httpx.Request) -> httpx.Response:
        nonlocal served
        if fail_status is not None:
            return httpx.Response(fail_status, text="failure")
        if not request.headers.get("Authorization"):
            return httpx.Response(401, json={"error": "missing authentication credentials"})
        body = json.loads(request.content)
        flt = body.get("query", {"bool": {"filter": []}})
        everything = [r for r in records if _es_match(flt, r)]
        timed_out = timed_out_page is not None and served >= timed_out_page
        served += 1
        if timed_out or failed_shards:
            everything = everything[: len(everything) // 2]
        everything.sort(key=lambda r: r.timestamp, reverse=True)
        assert body.get("sort", [{"@timestamp": {"order": "desc"}}]) == [
            {"@timestamp": {"order": "desc"}}
        ]
        matched = everything
        if "search_after" in body:
            (after,) = body["search_after"]
            matched = [r for r in everything if _es_ms(r.timestamp) < after]
        page = matched[: body.get("size", 10)]
        hits: list[dict[str, Any]] = [
            {
                "_index": index,
                "_id": f"doc-{i}",
                "_score": None,
                "_source": source(r, body.get("_source", [])),
                "sort": [_es_ms(r.timestamp)],
            }
            for i, r in enumerate(page)
        ]
        total: Any = len(matched) if total_as_int else {"value": len(matched), "relation": "eq"}
        shards: dict[str, Any] = {
            "total": failed_shards + 1,
            "successful": 1,
            "skipped": 0,
            "failed": failed_shards,
        }
        if failed_shards:
            reason = {"type": "query_shard_exception", "reason": "No mapping for [@timestamp]"}
            shards["failures"] = [
                {"shard": n, "index": index, "reason": reason} for n in range(failed_shards)
            ]
        result: dict[str, Any] = {
            "took": 3,
            "timed_out": timed_out,
            "_shards": shards,
            "hits": {"total": total, "max_score": None, "hits": hits},
        }
        if "aggs" in body:
            # Aggregations see every document the query matches, not just the page.
            result["aggregations"] = {
                name: histogram(agg["date_histogram"], everything)
                for name, agg in body["aggs"].items()
            }
        return httpx.Response(200, json=result)

    router.post(url__regex=rf"/{re.escape(index)}/_search$", name="search").mock(side_effect=search)
