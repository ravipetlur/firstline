"""The CodeAgent port: its members and the run-info defaults the loop agent builds on."""

from __future__ import annotations

from decimal import Decimal
from typing import Generic, Protocol

from firstline.agents.claude_sdk import ClaudeSdkAgent
from firstline.agents.fake import FakeCodeAgent
from firstline.ports.agent import AgentLimits, AgentRunInfo, CodeAgent, ModelSpend


def _members(protocol: type) -> set[str]:
    names: set[str] = set()
    for base in protocol.__mro__:
        if base in (object, Protocol, Generic):
            continue
        names |= set(base.__dict__.get("__annotations__", {}))
        names |= {n for n in vars(base) if not n.startswith("_")}
    return names


def test_code_agent_members() -> None:
    assert {"investigate", "draft_spec", "build_fix", "backend", "provider"} <= _members(CodeAgent)
    # The agents declare their identity (pyright checks the CodeAgent assignment).
    assert (FakeCodeAgent.backend, FakeCodeAgent.provider) == ("fake", None)
    assert (ClaudeSdkAgent.backend, ClaudeSdkAgent.provider) == ("claude_sdk", None)


def test_run_info_new_fields_default_false() -> None:
    info = AgentRunInfo(terminal="completed")
    assert (info.spend_complete, info.retryable) == (False, False)
    assert ModelSpend(model="m", input_tokens=1, output_tokens=1).estimated is False


def test_limits_max_spend_default_none() -> None:
    limits = AgentLimits(
        model="m", effort="low", max_turns=1, max_tool_calls=1, max_budget_usd=Decimal(1)
    )
    assert limits.max_spend_usd is None
