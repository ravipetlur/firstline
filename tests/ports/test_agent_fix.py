from dataclasses import fields
from decimal import Decimal
from typing import Any

import pytest
from pydantic import ValidationError

from firstline.ports.agent import (
    AgentResult,
    AgentRunInfo,
    BuildReport,
    BuildRequest,
    BuildResult,
    FixSpec,
    PlannedChange,
    SpecRequest,
    SpecResult,
)


def _change(what: str = "guard the lookup") -> PlannedChange:
    return PlannedChange(path="src/app.py", action="modify", what=what)


def _spec(**over: Any) -> FixSpec:
    data: dict[str, Any] = {
        "title": "Guard missing region in tax lookup",
        "problem": "Lookup raises on a missing region.",
        "change": [_change()],
        "tests": ["add a test for a missing region"],
    }
    data.update(over)
    return FixSpec(**data)


def test_fix_spec_limits() -> None:
    assert len(_spec(title="x" * 72).title) == 72
    with pytest.raises(ValidationError):
        _spec(title="x" * 73)
    with pytest.raises(ValidationError):
        _spec(title="")
    assert len(_spec(tests=[str(i) for i in range(5)]).tests) == 5
    with pytest.raises(ValidationError):
        _spec(tests=[str(i) for i in range(6)])
    with pytest.raises(ValidationError):
        _spec(tests=[])
    with pytest.raises(ValidationError):
        _spec(change=[])
    with pytest.raises(ValidationError):
        _spec(change=[_change() for _ in range(51)])
    with pytest.raises(ValidationError):
        _spec(problem="x" * 601)
    with pytest.raises(ValidationError):
        _spec(risks=[str(i) for i in range(6)])
    with pytest.raises(ValidationError):
        _spec(out_of_scope=[str(i) for i in range(6)])
    with pytest.raises(ValidationError):
        _change("x" * 301)
    with pytest.raises(ValidationError):
        PlannedChange(path="a", action="delete", what="x")  # pyright: ignore[reportArgumentType]


def test_build_report_limits() -> None:
    assert BuildReport(summary="x" * 600).tests_added == []
    with pytest.raises(ValidationError):
        BuildReport(summary="x" * 601)
    with pytest.raises(ValidationError):
        BuildReport(summary="s", tests_added=[str(i) for i in range(11)])
    with pytest.raises(ValidationError):
        BuildReport(summary="s", notes_for_reviewer=[str(i) for i in range(6)])


def test_build_request_has_no_ticket_field() -> None:
    assert [f.name for f in fields(BuildRequest)] == [
        "run_id",
        "case_key",
        "spec_text",
        "evidence_text",
        "scratch_root",
        "repo",
        "redactor",
        "tools",
        "limits",
        "checkpoint",
    ]


def test_spec_request_fields() -> None:
    assert [f.name for f in fields(SpecRequest)] == [
        "run_id",
        "case_key",
        "case_text",
        "triage_summary",
        "finding_text",
        "snapshot_root",
        "repo",
        "repos",
        "log_queries",
        "redactor",
        "tools",
        "limits",
        "checkpoint",
    ]


def test_results_extend_run_info() -> None:
    assert issubclass(AgentResult, AgentRunInfo)
    assert "finding" not in AgentRunInfo.model_fields
    assert "finding" in AgentResult.model_fields
    spec = SpecResult(terminal="completed", sdk_cost_usd=Decimal("0.1"))
    assert spec.spec is None and spec.started is True
    assert BuildResult(terminal="completed", report=BuildReport(summary="s")).report is not None
