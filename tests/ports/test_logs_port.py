from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pydantic import ValidationError

from firstline.ports.logs import LogQuery, LogQueryError, LogSourceError

T0 = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)


def _make(**overrides: Any) -> LogQuery:
    base: dict[str, Any] = {"name": "checkout_errors", "start": T0, "end": T0 + timedelta(hours=1)}
    base.update(overrides)
    return LogQuery(**base)


def test_log_query_accepts_valid() -> None:
    q = _make(args={"service": "checkout", "limit": 5})
    assert LogQuery.model_validate_json(q.model_dump_json()) == q


@pytest.mark.parametrize("name", ["Checkout", "1abc", "a-b", "a" * 65, ""])
def test_log_query_rejects_bad_name(name: str) -> None:
    with pytest.raises(ValidationError):
        _make(name=name)


def test_log_query_rejects_bad_arg_key() -> None:
    with pytest.raises(ValidationError):
        _make(args={"Bad-Key": "x"})


def test_log_query_rejects_reserved_tenant_arg() -> None:
    with pytest.raises(ValidationError):
        _make(args={"tenant": "acme"})


@pytest.mark.parametrize("value", [True, 1.5, ["x"], {"a": 1}])
def test_log_query_rejects_non_scalar_args(value: object) -> None:
    with pytest.raises(ValidationError):
        _make(args={"k": value})


def test_log_query_window_rules() -> None:
    with pytest.raises(ValidationError):
        _make(start=datetime(2026, 12, 1, 10, 0), end=T0 + timedelta(hours=1))
    with pytest.raises(ValidationError):
        _make(end=T0)
    with pytest.raises(ValidationError):
        _make(end=T0 - timedelta(seconds=1))
    _make(end=T0 + timedelta(days=7))
    with pytest.raises(ValidationError):
        _make(end=T0 + timedelta(days=7, seconds=1))


def test_log_query_is_frozen() -> None:
    q = _make()
    with pytest.raises(ValidationError):
        q.name = "x"


def test_errors_are_catchable_as_port_types() -> None:
    assert issubclass(LogQueryError, ValueError)
    assert LogSourceError.retryable is False
