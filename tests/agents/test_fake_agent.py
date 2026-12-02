from decimal import Decimal
from pathlib import Path
from typing import Any, cast

import pytest
from pydantic import ValidationError

from firstline.agents.fake import FakeCodeAgent
from firstline.ports.agent import (
    AgentLimits,
    AgentResult,
    AgentTools,
    Evidence,
    Finding,
    InvestigationRequest,
)
from firstline.safety.redact import Redactor


def _evidence(detail: str = "why it matters") -> Evidence:
    return Evidence(kind="code", ref="acme-api:src/app.py:L1-L5", detail=detail)


def _finding(evidence: list[Evidence] | None = None) -> Finding:
    return Finding(
        summary="Checkout fails for EU carts.",
        likely_cause="Tax lookup raises on missing region.",
        confidence="medium",
        evidence=evidence if evidence is not None else [_evidence()],
        what_to_check=["Check tax region handling"],
        affected_area="checkout",
        needs_engineering=True,
    )


def _request(case_key: str = "case-1", run_id: str = "run-1") -> InvestigationRequest:
    return InvestigationRequest(
        run_id=run_id,
        case_key=case_key,
        case_text="redacted case",
        triage_summary="bug in checkout",
        snapshot_root=Path("/tmp/snap"),
        repos=["acme-api"],
        log_queries=["errors_by_route"],
        redactor=cast(Redactor, object()),
        tools=cast(AgentTools, object()),
        limits=AgentLimits(
            model="claude-opus-5-5",
            effort="high",
            max_turns=40,
            max_tool_calls=60,
            max_budget_usd=Decimal("1.6"),
        ),
        checkpoint=lambda: True,
    )


def test_finding_rejects_nine_evidence_items() -> None:
    with pytest.raises(ValidationError):
        _finding([_evidence() for _ in range(9)])
    assert len(_finding([_evidence() for _ in range(8)]).evidence) == 8


def test_finding_rejects_empty_evidence_and_checks() -> None:
    with pytest.raises(ValidationError):
        _finding([])
    data: dict[str, Any] = _finding().model_dump()
    data["what_to_check"] = []
    with pytest.raises(ValidationError):
        Finding(**data)
    data["what_to_check"] = [str(i) for i in range(6)]
    with pytest.raises(ValidationError):
        Finding(**data)


def test_evidence_detail_max_300() -> None:
    assert _evidence("x" * 300).detail == "x" * 300
    with pytest.raises(ValidationError):
        _evidence("x" * 301)


def test_fake_agent_returns_scripted_result_and_records_request() -> None:
    scripted = AgentResult(finding=_finding(), terminal="completed", turns=3)
    agent = FakeCodeAgent({"case-1": scripted})
    req = _request("case-1")
    assert agent.investigate(req) is scripted
    assert agent.requests == [req]


def test_fake_agent_unknown_key_no_output() -> None:
    agent = FakeCodeAgent({})
    result = agent.investigate(_request("nope"))
    assert result.terminal == "no_output"
    assert result.finding is None
    assert len(agent.requests) == 1


def test_fake_agent_keys_by_case_key_not_run_id() -> None:
    scripted = AgentResult(finding=_finding(), terminal="completed")
    agent = FakeCodeAgent({"case-1": scripted})
    assert agent.investigate(_request("case-1", run_id="run-a")) is scripted
    assert agent.investigate(_request("case-1", run_id="run-b")) is scripted
    assert agent.investigate(_request("case-2", run_id="case-1")).terminal == "no_output"


def test_agent_result_started_defaults_true() -> None:
    assert AgentResult(terminal="error").started is True
    assert AgentResult(terminal="error", started=False).started is False


def test_agent_limits_effort_is_a_closed_set() -> None:
    with pytest.raises(ValidationError):
        AgentLimits(
            model="m",
            effort="extreme",  # pyright: ignore[reportArgumentType]
            max_turns=1,
            max_tool_calls=1,
            max_budget_usd=Decimal("1"),
        )
