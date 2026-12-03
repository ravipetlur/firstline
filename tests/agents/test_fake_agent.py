from decimal import Decimal
from pathlib import Path
from typing import Any, cast

import pytest
from pydantic import ValidationError

from firstline.agents.fake import FakeCodeAgent, ScriptedBuild, ScriptedEdit
from firstline.ports.agent import (
    AgentLimits,
    AgentResult,
    AgentTools,
    BuildReport,
    BuildRequest,
    BuildResult,
    Evidence,
    Finding,
    FixSpec,
    InvestigationRequest,
    PlannedChange,
    SpecRequest,
    SpecResult,
    ToolError,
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


# ---- fix agent -----------------------------------------------------------------------------


class _Tools:
    def __init__(self, refuse: set[str] | None = None) -> None:
        self.calls: list[tuple[str, tuple[str, ...]]] = []
        self.refuse = refuse or set()

    def edit_file(self, path: str, old_text: str, new_text: str) -> str:
        self.calls.append(("edit_file", (path, old_text, new_text)))
        if path in self.refuse:
            raise ToolError("path is not allowed")
        return "ok"

    def create_file(self, path: str, content: str) -> str:
        self.calls.append(("create_file", (path, content)))
        if path in self.refuse:
            raise ToolError("path is not allowed")
        return "ok"

    def run_tests(self) -> str:
        self.calls.append(("run_tests", ()))
        return "passed"

    def view_diff(self) -> str:
        self.calls.append(("view_diff", ()))
        return ""


def _build_request(tools: _Tools, case_key: str = "case-1") -> BuildRequest:
    return BuildRequest(
        run_id="run-1",
        case_key=case_key,
        spec_text="spec",
        evidence_text="evidence",
        scratch_root=Path("/tmp/scratch"),
        repo="acme-api",
        redactor=cast(Redactor, object()),
        tools=tools,
        limits=_request().limits,
        checkpoint=lambda: True,
    )


def _spec_request(case_key: str = "case-1") -> SpecRequest:
    base = _request(case_key)
    return SpecRequest(
        run_id="run-1",
        case_key=case_key,
        case_text="redacted case",
        triage_summary="bug",
        finding_text="finding",
        snapshot_root=base.snapshot_root,
        repo="acme-api",
        repos=["acme-api"],
        log_queries=["errors_by_route"],
        redactor=base.redactor,
        tools=base.tools,
        limits=base.limits,
        checkpoint=lambda: True,
    )


def _fix_spec() -> FixSpec:
    return FixSpec(
        title="Guard missing region",
        problem="Lookup raises.",
        change=[PlannedChange(path="src/app.py", action="modify", what="guard")],
        tests=["add a test"],
    )


def _scripted_build(**over: Any) -> ScriptedBuild:
    data: dict[str, Any] = {
        "edits": [
            ScriptedEdit(tool="edit_file", path="src/app.py", old_text="a", new_text="b"),
            ScriptedEdit(tool="create_file", path="tests/test_app.py", content="x"),
        ],
        "test_runs": 2,
        "result": BuildResult(terminal="completed", report=BuildReport(summary="done")),
    }
    data.update(over)
    return ScriptedBuild(**data)


def test_fake_draft_spec_returns_scripted_or_no_output() -> None:
    scripted = SpecResult(terminal="completed", spec=_fix_spec())
    agent = FakeCodeAgent({}, specs={"case-1": scripted})
    req = _spec_request()
    assert agent.draft_spec(req) is scripted
    assert agent.draft_spec(_spec_request("other")).terminal == "no_output"
    assert agent.spec_requests[0] is req


def test_fake_build_calls_tools_in_order() -> None:
    build = _scripted_build()
    agent = FakeCodeAgent({}, builds={"case-1": build})
    tools = _Tools()
    req = _build_request(tools)
    assert agent.build_fix(req) is build.result
    assert tools.calls == [
        ("edit_file", ("src/app.py", "a", "b")),
        ("create_file", ("tests/test_app.py", "x")),
        ("run_tests", ()),
        ("run_tests", ()),
    ]
    assert agent.build_requests == [req]
    assert agent.build_fix(_build_request(_Tools(), "nope")).terminal == "no_output"


def test_fake_build_tool_refusal_recorded() -> None:
    agent = FakeCodeAgent({}, builds={"case-1": _scripted_build(test_runs=1)})
    tools = _Tools(refuse={"src/app.py"})
    result = agent.build_fix(_build_request(tools))
    assert result.terminal == "completed"
    # The refused edit did not stop the build: the second edit and the test run still ran.
    assert [c[0] for c in tools.calls] == ["edit_file", "create_file", "run_tests"]
    assert agent.tool_errors == [("edit_file", "src/app.py", "path is not allowed")]


def test_scripted_build_is_keyword_only() -> None:
    with pytest.raises(TypeError):
        ScriptedBuild([], 1, BuildResult(terminal="completed"))  # type: ignore[misc]  # pyright: ignore[reportCallIssue]


def test_fake_agent_yaml_sections(tmp_path: Path) -> None:
    path = tmp_path / "script.yaml"
    path.write_text(
        """
investigate:
  case-1: {terminal: no_output}
fix_spec:
  case-1:
    terminal: completed
    spec:
      title: Guard missing region
      problem: Lookup raises.
      change: [{path: src/app.py, action: modify, what: guard}]
      tests: [add a test]
fix_build:
  case-1:
    edits:
      - {tool: edit_file, path: src/app.py, old_text: a, new_text: b}
      - {tool: create_file, path: tests/test_app.py, content: x}
    test_runs: 2
    result:
      terminal: completed
      report: {summary: done}
""",
        encoding="utf-8",
    )
    agent = FakeCodeAgent.from_yaml(path)
    assert agent.investigate(_request()).terminal == "no_output"
    spec = agent.draft_spec(_spec_request())
    assert spec.spec is not None and spec.spec.title == "Guard missing region"
    tools = _Tools()
    result = agent.build_fix(_build_request(tools))
    assert result.report is not None and result.report.summary == "done"
    assert [c[0] for c in tools.calls] == ["edit_file", "create_file", "run_tests", "run_tests"]


def test_fake_agent_yaml_without_fix_sections_still_loads(tmp_path: Path) -> None:
    path = tmp_path / "script.yaml"
    path.write_text("investigate:\n  case-1: {terminal: error}\n", encoding="utf-8")
    agent = FakeCodeAgent.from_yaml(path)
    assert agent.investigate(_request()).terminal == "error"
    assert agent.draft_spec(_spec_request()).terminal == "no_output"
