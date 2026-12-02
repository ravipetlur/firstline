from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import pytest

from firstline.config import LogsConfig
from firstline.connectors.base import PermanentError, RetryableError
from firstline.connectors.logs.base import (
    LogsPermanentError,
    LogsRetryableError,
    backend_errors,
)
from firstline.connectors.logs.named import (
    DATADOG_ERROR_FILTER,
    ELASTIC_ERROR_LEVELS,
    LOKI_ERROR_FILTER,
    bucket_seconds_for,
    prepare,
)
from firstline.ports.logs import LogQuery, LogQueryError, LogSourceError

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
START = NOW - timedelta(hours=2)
DAY = timedelta(hours=24)


def cfg_data() -> dict[str, Any]:
    return {
        "backends": {
            "loki": {"type": "loki", "url": "https://loki.acme.example"},
            "dd": {"type": "datadog", "api_key": "env:DD_API", "app_key": "env:DD_APP"},
            "es": {
                "type": "elasticsearch",
                "url": "https://es.acme.example",
                "api_key": "env:ES_KEY",
            },
        },
        "queries": {
            "loki_q": {
                "backend": "loki",
                "description": "d",
                "template": '{app="${svc}"} |= "boom"',
                "params": {"svc": {"max_length": 16}},
            },
            "dd_q": {
                "backend": "dd",
                "description": "d",
                "template": 'service:checkout @msg:"boom"',
                "indexes": ["main"],
            },
            "es_q": {
                "backend": "es",
                "description": "d",
                "template": {"term": {"service.name": "${svc}"}},
                "indexes": ["logs-app"],
                "params": {"svc": {"max_length": 16}},
                "samples": 3,
            },
        },
    }


def make_cfg(data: dict[str, Any] | None = None, **top: Any) -> LogsConfig:
    return LogsConfig.model_validate({**(data or cfg_data()), **top})


def with_query(name: str, **over: Any) -> LogsConfig:
    data = cfg_data()
    data["queries"][name].update(over)
    return make_cfg(data)


def lq(name: str, args: dict[str, Any] | None = None, **over: Any) -> LogQuery:
    fields: dict[str, Any] = {"name": name, "args": args or {}, "start": START, "end": NOW}
    fields.update(over)
    return LogQuery.model_validate(fields)


def test_prepare_renders_each_backend() -> None:
    cfg = make_cfg()
    loki = prepare(cfg, lq("loki_q", {"svc": "checkout"}), now=NOW)
    assert loki.query == '{app="checkout"} |= "boom"'
    assert (loki.backend, loki.kind, loki.name) == ("loki", "loki", "loki_q")
    assert loki.bucket_seconds == 300
    assert (loki.start, loki.end) == (START, NOW)
    assert loki.max_records == 1000 and loki.indexes == ()

    dd = prepare(cfg, lq("dd_q"), now=NOW)
    assert dd.query == 'service:checkout @msg:"boom"'
    assert dd.kind == "datadog" and dd.indexes == ("main",)

    es = prepare(cfg, lq("es_q", {"svc": "checkout"}), now=NOW)
    assert es.query == {"bool": {"filter": [{"term": {"service.name": "checkout"}}]}}
    assert es.indexes == ("logs-app",) and es.samples == 3 and es.kind == "elasticsearch"
    assert es.errors_only is False


def test_default_error_filters_are_exact() -> None:
    assert LOKI_ERROR_FILTER == '|~ "(?i)(error|exception|fatal|panic|critical)"'
    assert DATADOG_ERROR_FILTER == "status:(error OR critical OR alert OR emergency)"
    assert ELASTIC_ERROR_LEVELS == [
        "error",
        "ERROR",
        "Error",
        "fatal",
        "FATAL",
        "critical",
        "CRITICAL",
    ]


def test_prepare_errors_only_filters() -> None:
    cfg = make_cfg()
    loki = prepare(cfg, lq("loki_q", {"svc": "a"}, errors_only=True), now=NOW)
    assert loki.query == f'{{app="a"}} |= "boom" {LOKI_ERROR_FILTER}'
    assert loki.errors_only is True
    dd = prepare(cfg, lq("dd_q", errors_only=True), now=NOW)
    assert dd.query == f'(service:checkout @msg:"boom") {DATADOG_ERROR_FILTER}'
    es = prepare(cfg, lq("es_q", {"svc": "a"}, errors_only=True), now=NOW)
    assert es.query == {
        "bool": {
            "filter": [
                {"term": {"service.name": "a"}},
                {"terms": {"log.level": ELASTIC_ERROR_LEVELS}},
            ]
        }
    }


def test_prepare_errors_only_custom_filters_and_level_field() -> None:
    custom = {"term": {"level": "err"}}
    es = prepare(
        with_query("es_q", error_filter=custom), lq("es_q", {"svc": "a"}, errors_only=True), now=NOW
    )
    assert es.query == {"bool": {"filter": [{"term": {"service.name": "a"}}, custom]}}
    loki = prepare(
        with_query("loki_q", error_filter='|= "ERR"'),
        lq("loki_q", {"svc": "a"}, errors_only=True),
        now=NOW,
    )
    assert loki.query == '{app="a"} |= "boom" |= "ERR"'
    dd = prepare(
        with_query("dd_q", error_filter="status:error"), lq("dd_q", errors_only=True), now=NOW
    )
    assert dd.query == '(service:checkout @msg:"boom") status:error'
    data = cfg_data()
    data["backends"]["es"]["level_field"] = "severity"
    es = prepare(make_cfg(data), lq("es_q", {"svc": "a"}, errors_only=True), now=NOW)
    assert es.query == {
        "bool": {
            "filter": [
                {"term": {"service.name": "a"}},
                {"terms": {"severity": ELASTIC_ERROR_LEVELS}},
            ]
        }
    }


HOSTILE = [
    'x"',
    "x\\",
    "a}b",
    "a{b",
    "x\ny",
    "a|b",
    "a;b",
    "a`b",
    "a$b",
    "a*b",
    "a(b",
    "a<b",
    "a~b",
    "a'b",
    "café",
    "x" * 17,
]


@pytest.mark.parametrize("value", HOSTILE)
@pytest.mark.parametrize("name", ["loki_q", "es_q"])
def test_prepare_rejects_injection(name: str, value: str) -> None:
    with pytest.raises(LogQueryError) as info:
        prepare(make_cfg(), lq(name, {"svc": value}), now=NOW)
    message = str(info.value)
    assert name in message and "svc" in message
    assert value not in message


def multi_cfg() -> LogsConfig:
    data = cfg_data()
    data["queries"]["multi"] = {
        "backend": "dd",
        "description": "d",
        "template": 'service:"${svc}" @n:"${n}" @env:"${env}"',
        "params": {
            "svc": {"max_length": 8},
            "n": {"type": "int", "minimum": 1, "maximum": 99},
            "env": {"type": "enum", "values": ["prod", "staging"], "max_length": 1},
        },
    }
    return make_cfg(data)


OK_ARGS: dict[str, Any] = {"svc": "a", "n": 7, "env": "prod"}


def test_prepare_coerces_args() -> None:
    cfg = multi_cfg()
    out = prepare(cfg, lq("multi", {**OK_ARGS, "n": "7"}), now=NOW)
    assert out.query == 'service:"a" @n:"7" @env:"prod"'
    out = prepare(cfg, lq("multi", {**OK_ARGS, "svc": 5}), now=NOW)
    assert out.query == 'service:"5" @n:"7" @env:"prod"'


def test_prepare_int_arg_is_an_int_in_json() -> None:
    data = cfg_data()
    data["queries"]["es_q"]["template"] = {"range": {"status": {"gte": "${svc}"}}}
    data["queries"]["es_q"]["params"] = {"svc": {"type": "int"}}
    es = prepare(make_cfg(data), lq("es_q", {"svc": "500"}), now=NOW)
    assert es.query == {"bool": {"filter": [{"range": {"status": {"gte": 500}}}]}}


@pytest.mark.parametrize(
    ("arg", "value"),
    [
        ("svc", "waytoolongvalue"),
        ("n", "12x"),
        ("n", "1234567890123456789"),
        ("n", 0),
        ("n", 100),
        ("env", "dev"),
        ("env", 3),
    ],
)
def test_prepare_arg_rules(arg: str, value: Any) -> None:
    with pytest.raises(LogQueryError) as info:
        prepare(multi_cfg(), lq("multi", {**OK_ARGS, arg: value}), now=NOW)
    message = str(info.value)
    assert "multi" in message and arg in message
    assert str(value) not in message


def test_prepare_unknown_missing_and_unknown_query() -> None:
    cfg = multi_cfg()
    with pytest.raises(LogQueryError, match="unknown_arg"):
        prepare(cfg, lq("multi", {**OK_ARGS, "unknown_arg": "x"}), now=NOW)
    with pytest.raises(LogQueryError, match="'n'"):
        prepare(cfg, lq("multi", {"svc": "a", "env": "prod"}), now=NOW)
    with pytest.raises(LogQueryError, match="nope"):
        prepare(cfg, lq("nope"), now=NOW)


def tenant_cfg() -> LogsConfig:
    data = cfg_data()
    data["queries"]["loki_q"]["template"] = '{app="${svc}", tenant="${tenant}"}'
    return make_cfg(data, tenants={"Acme Example": "acme"})


def test_prepare_tenant_rules() -> None:
    cfg = tenant_cfg()
    with pytest.raises(LogQueryError, match="loki_q"):
        prepare(cfg, lq("loki_q", {"svc": "a"}), now=NOW)
    out = prepare(cfg, lq("loki_q", {"svc": "a"}, tenant="acme"), now=NOW)
    assert out.query == '{app="a", tenant="acme"}'
    ignored = prepare(cfg, lq("dd_q", tenant="acme"), now=NOW)
    assert ignored.query == 'service:checkout @msg:"boom"'
    with pytest.raises(LogQueryError) as info:
        prepare(cfg, lq("loki_q", {"svc": "a"}, tenant='acme corp"'), now=NOW)
    assert "acme corp" not in str(info.value)


def test_prepare_window_rules() -> None:
    cfg = make_cfg()
    with pytest.raises(LogQueryError, match="window"):
        prepare(cfg, lq("dd_q", start=NOW - DAY - timedelta(seconds=1)), now=NOW)
    assert prepare(cfg, lq("dd_q", start=NOW - DAY), now=NOW).bucket_seconds == 3600
    wide = make_cfg(max_window_hours=48)
    out = prepare(wide, lq("dd_q", start=NOW - timedelta(hours=30)), now=NOW)
    assert out.bucket_seconds == 10800
    future = prepare(cfg, lq("dd_q", end=NOW + timedelta(hours=5)), now=NOW)
    assert future.end == NOW
    with pytest.raises(LogQueryError, match="window"):
        prepare(cfg, lq("dd_q", start=NOW, end=NOW + timedelta(hours=1)), now=NOW)
    with pytest.raises(LogQueryError, match="window"):
        prepare(
            cfg,
            lq("dd_q", start=NOW + timedelta(hours=1), end=NOW + timedelta(hours=2)),
            now=NOW,
        )


def test_prepare_aligns_non_utc_window() -> None:
    ist = timezone(timedelta(hours=5, minutes=30))
    out = prepare(
        make_cfg(),
        lq(
            "dd_q",
            start=datetime(2026, 12, 1, 8, 7, tzinfo=ist),
            end=datetime(2026, 12, 1, 10, 2, tzinfo=ist),
        ),
        now=NOW,
    )
    assert out.start == datetime(2026, 12, 1, 2, 35, tzinfo=UTC)
    assert out.end == datetime(2026, 12, 1, 4, 35, tzinfo=UTC)
    assert out.start.utcoffset() == timedelta(0) and out.end.utcoffset() == timedelta(0)
    assert out.bucket_seconds == 300


@pytest.mark.parametrize(
    ("span", "width"),
    [
        (timedelta(hours=1), 300),
        (timedelta(hours=2), 300),
        (timedelta(hours=2, seconds=1), 900),
        (timedelta(hours=24), 3600),
        (timedelta(days=7), 43200),
        (timedelta(minutes=10), 60),
    ],
)
def test_bucket_seconds_for(span: timedelta, width: int) -> None:
    assert bucket_seconds_for(span) == width


def test_backend_errors_wraps() -> None:
    with pytest.raises(LogsRetryableError, match="slow") as retry, backend_errors("loki"):
        raise RetryableError("slow")
    assert isinstance(retry.value, RetryableError)
    assert isinstance(retry.value, LogSourceError)
    assert retry.value.retryable is True
    assert isinstance(retry.value.__cause__, RetryableError)

    with pytest.raises(LogsPermanentError, match="nope") as perm, backend_errors("loki"):
        raise PermanentError("nope")
    assert isinstance(perm.value, PermanentError)
    assert isinstance(perm.value, LogSourceError)
    assert perm.value.retryable is False

    with pytest.raises(LogsPermanentError, match="malformed response from loki"):
        with backend_errors("loki"):
            raise KeyError("data")

    with pytest.raises(LogQueryError, match="bad"), backend_errors("loki"):
        raise LogQueryError("bad")

    original = LogsRetryableError("x")
    with pytest.raises(LogsRetryableError) as same, backend_errors("loki"):
        raise original
    assert same.value is original


def test_backend_errors_copies_retry_after() -> None:
    from firstline.connectors.http import RateLimitedError

    with pytest.raises(LogsRetryableError) as caught, backend_errors("loki"):
        raise RateLimitedError("slow down", retry_after=7.0)
    assert caught.value.retry_after == 7.0
    with pytest.raises(LogsRetryableError) as plain, backend_errors("loki"):
        raise RetryableError("down")
    assert plain.value.retry_after is None
