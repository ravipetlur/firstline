from __future__ import annotations

from typing import get_args

import pytest

from firstline.llm.converse import (
    AssistantTurn,
    ConverseEffort,
    ConverseRequest,
    ToolResult,
    ToolResultsTurn,
    ToolSpec,
    UserTurn,
)
from firstline.llm.types import LLMRejected, LLMRetryable, Usage
from firstline.ports.agent import AgentEffort


def _req(*turns: object) -> ConverseRequest:
    return ConverseRequest(
        model="m",
        system="s",
        turns=turns,  # type: ignore[arg-type]
        tools=(),
        max_tokens=10,
        effort="low",
        timeout_s=5.0,
        prompt_tag="p@1",
        case_key="c",
    )


def test_tool_spec_needs_exactly_one_schema() -> None:
    with pytest.raises(ValueError):
        ToolSpec("t", "d")
    with pytest.raises(ValueError):
        ToolSpec("t", "d", input_schema={}, input_model=ToolResult)  # type: ignore[arg-type]
    assert ToolSpec("t", "d", input_schema={"type": "object"}).strict is True


@pytest.mark.parametrize("name", ["", "1a", "a-b", "a b", "x" * 65])
def test_tool_spec_name_pattern(name: str) -> None:
    with pytest.raises(ValueError):
        ToolSpec(name, "d", input_schema={})
    ToolSpec("x" * 64, "d", input_schema={})


def test_request_turn_order_enforced() -> None:
    a = AssistantTurn("", ())
    _req(UserTurn("a"), a, UserTurn("nudge"), a, ToolResultsTurn(()))
    with pytest.raises(ValueError):
        _req(UserTurn("a"), UserTurn("b"))
    with pytest.raises(ValueError):
        _req(a)
    with pytest.raises(ValueError):
        _req(UserTurn("a"), a, a)
    with pytest.raises(ValueError):
        _req()
    results = ToolResultsTurn(())
    for after in (UserTurn("nudge"), results):  # only an AssistantTurn may follow results
        with pytest.raises(ValueError, match="must follow every user or results turn"):
            _req(UserTurn("a"), a, results, after)


def test_request_numeric_validation() -> None:
    base = dict(
        model="m", system="", turns=(UserTurn("a"),), tools=(), effort="low",
        prompt_tag="p@1", case_key="c",
    )  # fmt: skip
    with pytest.raises(ValueError):
        ConverseRequest(**base, max_tokens=0, timeout_s=1.0)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        ConverseRequest(**base, max_tokens=1, timeout_s=0)  # type: ignore[arg-type]


def test_converse_effort_equals_agent_effort() -> None:
    assert get_args(ConverseEffort) == get_args(AgentEffort)


def test_retryable_default_maybe_billed_true() -> None:
    assert LLMRetryable("x").maybe_billed is True
    assert LLMRetryable().maybe_billed is True
    assert LLMRetryable("x", maybe_billed=False).maybe_billed is False


def test_rejected_keeps_status() -> None:
    assert LLMRejected(422, "nope").status == 422


def test_model_usage_lives_in_types_and_is_reexported() -> None:
    from firstline.llm import converse, types

    assert converse.ModelUsage is types.ModelUsage
    assert types.ModelUsage("m", Usage(1, 2)).usage == Usage(1, 2)


def test_refusal_model_usage_defaults_empty_and_is_kept() -> None:
    from firstline.llm.types import LLMRefusal, ModelUsage

    assert LLMRefusal("x").model_usage == ()
    assert LLMRefusal("x", usage=Usage(1, 1)).model_usage == ()
    per_model = (ModelUsage("a", Usage(1, 1)), ModelUsage("b", Usage(2, 2)))
    refusal = LLMRefusal("x", usage=Usage(3, 3), model_usage=per_model)
    assert (refusal.usage, refusal.model_usage) == (Usage(3, 3), per_model)
