"""The Lane protocol and the context handed to every lane."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from pydantic import BaseModel

from firstline.actions.models import ActionProposal
from firstline.case import Case
from firstline.llm.gateway import LLMGateway


class ContextPack:
    """Your product knowledge as plain files: routing rules, KB directory, glossary."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    @property
    def routing_rules(self) -> Path:
        return self.root / "routing.yaml"

    @property
    def kb_dir(self) -> Path:
        return self.root / "kb"

    @property
    def glossary(self) -> str:
        path = self.root / "glossary.md"
        return path.read_text(encoding="utf-8") if path.is_file() else ""


@dataclass(frozen=True)
class LaneContext:
    case: Case  # raw: for deterministic code only, never for model input
    redacted: Case  # the only case text a model may see
    run_id: str
    gateway: LLMGateway
    prior: dict[str, BaseModel]
    pack: ContextPack


@dataclass(frozen=True)
class LaneResult:
    output: BaseModel
    proposals: list[ActionProposal] = field(default_factory=lambda: list[ActionProposal]())


class Lane(Protocol):
    name: str

    def applies(self, case: Case, prior: dict[str, BaseModel]) -> bool: ...

    def run(self, ctx: LaneContext) -> LaneResult: ...
