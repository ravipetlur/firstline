"""Spec L2: once a query passes validation, only the port's error types leave `summarize`.

A lane holding only `firstline.ports` catches `LogQueryError` and `LogSourceError`; anything
else would fail the whole job instead of degrading to "logs unavailable" (final review I1).
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
import respx
from log_support import NOW, logs_config, query

from firstline.config import ConfigError
from firstline.connectors.http import WriteAttemptError
from firstline.connectors.logs import doctor
from firstline.connectors.logs.base import (
    LogsPermanentError,
    LogsRetryableError,
    backend_errors,
    parse_time,
)
from firstline.connectors.logs.doctor import check_logs
from firstline.connectors.logs.source import NamedLogSource
from firstline.ports.logs import LogSourceError

SECRETS = {
    "loki": ("LOKI_TOKEN",),
    "datadog": ("DD_API_KEY", "DD_APP_KEY"),
    "elasticsearch": ("ES_API_KEY",),
}
KINDS = tuple(SECRETS)

type Responder = Callable[[httpx.Request], httpx.Response]


@pytest.fixture(autouse=True)
def _secrets(monkeypatch: pytest.MonkeyPatch) -> None:  # pyright: ignore[reportUnusedFunction]
    for names in SECRETS.values():
        for name in names:
            monkeypatch.setenv(name, "synthetic")


def _json(payload: Any) -> Responder:
    return lambda request: httpx.Response(200, json=payload)


def _raw(content: bytes, **headers: str) -> Responder:
    return lambda request: httpx.Response(
        200, content=content, headers={"Content-Type": "application/json", **headers}
    )


def _summarize(kind: str, responder: Responder) -> None:
    source = NamedLogSource(logs_config(kind), clock=lambda: NOW)
    with respx.mock(assert_all_called=False) as router:
        router.route().mock(side_effect=responder)
        source.summarize(query())


@pytest.mark.parametrize(
    ("kind", "missing"),
    [(kind, name) for kind, names in SECRETS.items() for name in names],
)
def test_missing_secret_at_summarize_time_is_permanent(
    kind: str, missing: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The doctor shell may have the variable while the worker's environment does not.
    monkeypatch.delenv(missing)
    with pytest.raises(LogsPermanentError, match=f"missing env var {missing}") as caught:
        _summarize(kind, _json({}))
    assert isinstance(caught.value, LogSourceError)
    assert isinstance(caught.value.__cause__, ConfigError)


_LOKI_POINT = 1_796_112_300.0

MALFORMED: list[tuple[str, str, Responder]] = [
    (
        "loki",
        "metric value is not a number",
        _json(
            {
                "status": "success",
                "data": {"result": [{"metric": {}, "values": [[_LOKI_POINT, "abc"]]}]},
            }
        ),
    ),
    (
        "loki",
        "metric time is not a number",
        _json({"status": "success", "data": {"result": [{"metric": {}, "values": [["zz", "1"]]}]}}),
    ),
    (
        "loki",
        "metric time out of range",
        _json({"status": "success", "data": {"result": [{"metric": {}, "values": [[1e20, "1"]]}]}}),
    ),
    ("loki", "stream is not an object", _json({"status": "success", "data": {"result": ["x"]}})),
    ("datadog", "aggregate bucket is not an object", _json({"data": {"buckets": ["x"]}})),
    (
        "datadog",
        "point time out of range",
        _json({"data": {"buckets": [{"computes": {"c0": [{"time": 10**20, "value": 1}]}}]}}),
    ),
    (
        "datadog",
        "point value is infinite",
        _raw(
            b'{"data": {"buckets": [{"computes": {"c0":'
            b' [{"time": "2026-12-01T08:00:00Z", "value": Infinity}]}}]}}'
        ),
    ),
    ("datadog", "body is a list", _json([])),
    ("elasticsearch", "body is a list", _json([])),
    ("elasticsearch", "body is a string", _json("oops")),
    (
        "elasticsearch",
        "histogram key out of range",
        _json(
            {
                "hits": {"hits": []},
                "aggregations": {"per_bucket": {"buckets": [{"key": 1e20, "doc_count": 1}]}},
            }
        ),
    ),
    (
        "elasticsearch",
        "histogram doc_count is infinite",
        _raw(
            b'{"hits": {"hits": []}, "aggregations": {"per_bucket": {"buckets":'
            b' [{"key": 1796112000000, "doc_count": Infinity}]}}}'
        ),
    ),
]


@pytest.mark.parametrize(
    ("kind", "responder"),
    [pytest.param(kind, responder, id=f"{kind}: {what}") for kind, what, responder in MALFORMED],
)
def test_malformed_response_is_permanent(kind: str, responder: Responder) -> None:
    with pytest.raises(LogsPermanentError, match=f"malformed response from {kind}") as caught:
        _summarize(kind, responder)
    assert isinstance(caught.value, LogSourceError)
    assert caught.value.__cause__ is not None


@pytest.mark.parametrize("kind", KINDS)
def test_undecodable_body_is_permanent(kind: str) -> None:
    with pytest.raises(LogsPermanentError, match=f"malformed response from {kind}") as caught:
        _summarize(kind, _raw(b"not gzip at all", **{"Content-Encoding": "gzip"}))
    assert isinstance(caught.value.__cause__, httpx.DecodingError)


@pytest.mark.parametrize("kind", KINDS)
def test_transport_os_error_is_retryable(kind: str) -> None:
    def reset(request: httpx.Request) -> httpx.Response:
        raise ConnectionResetError(54, "Connection reset by peer")

    with pytest.raises(LogsRetryableError) as caught:
        _summarize(kind, reset)
    assert isinstance(caught.value, LogSourceError)
    assert isinstance(caught.value.__cause__, ConnectionResetError)


def test_refused_write_is_permanent() -> None:
    with pytest.raises(LogsPermanentError, match="read-only client refused") as caught:
        with backend_errors("loki"):
            raise WriteAttemptError("read-only client refused POST /x")
    assert isinstance(caught.value.__cause__, WriteAttemptError)


@pytest.mark.parametrize("value", [1e20, 10**400, float("inf"), float("nan"), -1e20])
def test_parse_time_out_of_range_is_a_value_error(value: float) -> None:
    with pytest.raises(ValueError, match="timestamp"):
        parse_time(value)


def test_parse_time_reads_iso_text_and_epoch_ms() -> None:
    moment = datetime(2026, 12, 1, 8, 5, tzinfo=UTC)
    assert parse_time("2026-12-01T08:05:00Z") == moment
    assert parse_time("2026-12-01T08:05:00") == moment
    assert parse_time(int(moment.timestamp()) * 1000) == moment
    with pytest.raises(TypeError):
        parse_time(True)


@pytest.mark.parametrize(
    ("kind", "record"),
    [
        ("datadog", {"attributes": {"timestamp": 10**20, "message": "far future"}}),
        ("elasticsearch", {"_source": {"@timestamp": 10**20, "message": "far future"}}),
    ],
)
def test_record_with_out_of_range_time_is_skipped(kind: str, record: dict[str, Any]) -> None:
    # Ruling R22: a record without a usable time is skipped, not fatal for the summary.
    kept = {"attributes": {"timestamp": "2026-12-01T08:05:00Z", "message": "kept"}}
    if kind == "datadog":
        responses = {
            "aggregate": {"data": {"buckets": []}},
            "search": {"data": [record, kept]},
        }
    else:
        kept = {"_source": {"@timestamp": "2026-12-01T08:05:00Z", "message": "kept"}}
        responses = {"search": {"hits": {"hits": [record, kept]}}}

    def respond(request: httpx.Request) -> httpx.Response:
        name = "aggregate" if request.url.path.endswith("aggregate") else "search"
        return httpx.Response(200, json=responses[name])

    source = NamedLogSource(logs_config(kind), clock=lambda: NOW)
    with respx.mock(assert_all_called=False) as router:
        router.route().mock(side_effect=respond)
        summary = source.summarize(query())
    assert summary.sampled == 1
    assert [k.template for k in summary.error_kinds] == ["kept"]


def test_doctor_maps_transport_os_error() -> None:
    def reset(request: httpx.Request) -> httpx.Response:
        raise ConnectionResetError(54, "Connection reset by peer")

    with respx.mock(assert_all_called=False) as router:
        router.route().mock(side_effect=reset)
        _, _, errors = check_logs(logs_config("loki"), offline=False, now=NOW)
    assert len(errors) == 1
    assert errors[0].startswith("logs backend main: LogsRetryableError"), errors


def test_doctor_builds_the_backend_inside_the_error_mapping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unbuildable(name: str, cfg: Any) -> Any:
        raise ConfigError("missing env var LOKI_TOKEN for loki token")

    monkeypatch.setattr(doctor, "build_backend", unbuildable)
    _, _, errors = check_logs(logs_config("loki"), offline=False, now=NOW)
    assert errors == [
        "logs backend main: LogsPermanentError: missing env var LOKI_TOKEN for loki token"
    ]
