"""Scripted CodeAgent and FixAgent for tests and replay."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast

import yaml
from pydantic import BaseModel, ConfigDict, Field

from firstline.ports.agent import (
    AgentResult,
    BuildRequest,
    BuildResult,
    CodeAgent,
    FixAgent,
    InvestigationRequest,
    SpecRequest,
    SpecResult,
    ToolError,
)


class ScriptedEdit(BaseModel):
    """One tool call the scripted build makes through `req.tools`."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tool: Literal["edit_file", "create_file"]
    path: str
    old_text: str = ""
    new_text: str = ""
    content: str = ""


@dataclass(frozen=True, kw_only=True)
class ScriptedBuild:
    edits: list[ScriptedEdit]
    test_runs: int = 1
    result: BuildResult


class _ScriptedBuildModel(BaseModel):
    model_config = ConfigDict(extra="forbid")

    edits: list[ScriptedEdit] = Field(default_factory=lambda: [])
    test_runs: int = 1
    result: BuildResult


class FakeCodeAgent:
    """Returns the scripted result for ``req.case_key`` and records every request."""

    backend = "fake"
    provider: str | None = None

    def __init__(
        self,
        script: Mapping[str, AgentResult],
        specs: Mapping[str, SpecResult] | None = None,
        builds: Mapping[str, ScriptedBuild] | None = None,
    ) -> None:
        self._script = script
        self._specs = specs or {}
        self._builds = builds or {}
        self.requests: list[InvestigationRequest] = []
        self.spec_requests: list[SpecRequest] = []
        self.build_requests: list[BuildRequest] = []
        # (tool, path, message) for every ToolError a scripted edit hit; the build goes on.
        self.tool_errors: list[tuple[str, str, str]] = []

    def investigate(self, req: InvestigationRequest) -> AgentResult:
        self.requests.append(req)
        return self._script.get(req.case_key) or AgentResult(terminal="no_output")

    def draft_spec(self, req: SpecRequest) -> SpecResult:
        self.spec_requests.append(req)
        return self._specs.get(req.case_key) or SpecResult(terminal="no_output")

    def build_fix(self, req: BuildRequest) -> BuildResult:
        self.build_requests.append(req)
        scripted = self._builds.get(req.case_key)
        if scripted is None:
            return BuildResult(terminal="no_output")
        for edit in scripted.edits:
            try:
                if edit.tool == "edit_file":
                    req.tools.edit_file(edit.path, edit.old_text, edit.new_text)
                else:
                    req.tools.create_file(edit.path, edit.content)
            except ToolError as exc:
                self.tool_errors.append((edit.tool, edit.path, str(exc)))
        for _ in range(scripted.test_runs):
            try:
                req.tools.run_tests()
            except ToolError as exc:
                self.tool_errors.append(("run_tests", "", str(exc)))
        return scripted.result

    @classmethod
    def from_yaml(cls, path: Path | str) -> FakeCodeAgent:
        """Build from a replay script: `investigate:` (case key -> AgentResult), `fix_spec:`
        (case key -> SpecResult) and `fix_build:` (case key -> ScriptedBuild)."""
        data: Any = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}

        def section(name: str) -> dict[str, Any]:
            raw: Any = cast(dict[str, Any], data).get(name) if isinstance(data, dict) else None
            return cast(dict[str, Any], raw) if isinstance(raw, dict) else {}

        builds: dict[str, ScriptedBuild] = {}
        for key, value in section("fix_build").items():
            model = _ScriptedBuildModel.model_validate(value)
            builds[str(key)] = ScriptedBuild(
                edits=model.edits, test_runs=model.test_runs, result=model.result
            )
        return cls(
            {str(k): AgentResult.model_validate(v) for k, v in section("investigate").items()},
            specs={str(k): SpecResult.model_validate(v) for k, v in section("fix_spec").items()},
            builds=builds,
        )


if TYPE_CHECKING:
    # Pyright checks these: the fake satisfies the port (and the fix half of it).
    _code_agent: CodeAgent = FakeCodeAgent({})
    _fix_agent: FixAgent = FakeCodeAgent({})
