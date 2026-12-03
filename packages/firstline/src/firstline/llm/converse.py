"""Provider-neutral tool-calling types: a conversation, its tools and one model turn."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal, Protocol

from pydantic import BaseModel

# `ModelUsage` lives in `llm.types` (refusals carry it too) and is re-exported here.
from firstline.llm.types import ModelUsage as ModelUsage
from firstline.llm.types import Provider

ConverseEffort = Literal["low", "medium", "high", "xhigh", "max"]

_TOOL_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    input_schema: Mapping[str, Any] | None = None
    input_model: type[BaseModel] | None = None
    strict: bool = True

    def __post_init__(self) -> None:
        if not _TOOL_NAME.fullmatch(self.name):
            raise ValueError("tool name must match [A-Za-z_][A-Za-z0-9_]{0,63}")
        if (self.input_schema is None) == (self.input_model is None):
            raise ValueError("exactly one of input_schema and input_model must be set")


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: Mapping[str, object] | None
    error: str | None = None


@dataclass(frozen=True)
class ToolResult:
    call_id: str
    name: str
    content: str
    is_error: bool = False


@dataclass(frozen=True)
class UserTurn:
    text: str


@dataclass(frozen=True)
class AssistantTurn:
    text: str
    tool_calls: tuple[ToolCall, ...]
    # Opaque, provider-specific data the adapter needs to replay this turn faithfully.
    state: object = None


@dataclass(frozen=True)
class ToolResultsTurn:
    results: tuple[ToolResult, ...]
    note: str | None = None


Turn = UserTurn | AssistantTurn | ToolResultsTurn


@dataclass(frozen=True)
class ConverseRequest:
    model: str
    system: str
    turns: tuple[Turn, ...]
    tools: tuple[ToolSpec, ...]
    max_tokens: int
    effort: ConverseEffort
    timeout_s: float
    prompt_tag: str
    case_key: str

    def __post_init__(self) -> None:
        if self.max_tokens <= 0:
            raise ValueError("max_tokens must be > 0")
        if self.timeout_s <= 0:
            raise ValueError("timeout_s must be > 0")
        if not self.turns or not isinstance(self.turns[0], UserTurn):
            raise ValueError("the first turn must be a UserTurn")
        for prev, cur in zip(self.turns, self.turns[1:], strict=False):
            if isinstance(prev, AssistantTurn):
                if isinstance(cur, AssistantTurn):
                    raise ValueError("an AssistantTurn cannot follow an AssistantTurn")
            elif not isinstance(cur, AssistantTurn):
                raise ValueError("an AssistantTurn must follow every user or results turn")


@dataclass(frozen=True)
class ConverseResponse:
    turn: AssistantTurn
    usage: tuple[ModelUsage, ...]
    stop: Literal["tool_use", "end_turn", "max_tokens", "other"]
    # The provider returned no usage: the caller settles at the worst case.
    usage_missing: bool = False


class ToolProvider(Provider, Protocol):
    def converse(self, req: ConverseRequest) -> ConverseResponse: ...

    def model_available(self, model: str) -> bool | None: ...
