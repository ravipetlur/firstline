"""Scripted CodeAgent for tests and replay."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any, cast

import yaml

from firstline.ports.agent import AgentResult, InvestigationRequest


class FakeCodeAgent:
    """Returns the scripted result for ``req.case_key`` and records every request."""

    def __init__(self, script: Mapping[str, AgentResult]) -> None:
        self._script = script
        self.requests: list[InvestigationRequest] = []

    def investigate(self, req: InvestigationRequest) -> AgentResult:
        self.requests.append(req)
        return self._script.get(req.case_key) or AgentResult(terminal="no_output")

    @classmethod
    def from_yaml(cls, path: Path | str) -> FakeCodeAgent:
        """Build from a replay script's `investigate:` section (case key -> AgentResult)."""
        data: Any = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
        section: Any = (
            cast(dict[str, Any], data).get("investigate") if isinstance(data, dict) else None
        )
        raw: dict[str, Any] = cast(dict[str, Any], section) if isinstance(section, dict) else {}
        return cls({str(k): AgentResult.model_validate(v) for k, v in raw.items()})
