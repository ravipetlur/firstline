"""Live checks of each provider's `converse` against the real API (costs real money).

Deselected by default (`-m "not live"` in pytest addopts). Run one on purpose, for example
`FIRSTLINE_LIVE_ANTHROPIC_KEY=... uv run pytest -m live tests/llm/providers/test_converse_live.py`.
Each test runs one two-turn tool loop with the `echo` tool, at low effort and a small
`max_tokens`.
"""

from __future__ import annotations

import dataclasses
import os

import pytest
from contract.tool_provider_contract import PROMPT, make_converse_request

from firstline.llm.converse import (
    ConverseRequest,
    ConverseResponse,
    ToolProvider,
    ToolResult,
    ToolResultsTurn,
    Turn,
    UserTurn,
)

_ANTHROPIC_KEY_ENV = "FIRSTLINE_LIVE_ANTHROPIC_KEY"
_OPENAI_KEY_ENV = "FIRSTLINE_LIVE_OPENAI_KEY"
_GEMINI_KEY_ENV = "FIRSTLINE_LIVE_GEMINI_KEY"


def _request(model: str, turns: tuple[Turn, ...]) -> ConverseRequest:
    base = make_converse_request(turns=turns, effort="low", timeout_s=120.0, max_tokens=1024)
    return dataclasses.replace(base, model=model)


def _billed(resp: ConverseResponse) -> None:
    assert resp.usage and not resp.usage_missing
    assert all(u.usage.output_tokens > 0 for u in resp.usage)


def _two_turn_loop(provider: ToolProvider, model: str) -> None:
    first = provider.converse(_request(model, (UserTurn(PROMPT),)))
    _billed(first)
    assert first.stop == "tool_use"
    [call] = first.turn.tool_calls
    assert (call.name, call.error, dict(call.arguments or {})) == ("echo", None, {"text": "ok"})

    results = ToolResultsTurn((ToolResult(call.id, "echo", "ok"),))
    second = provider.converse(_request(model, (UserTurn(PROMPT), first.turn, results)))
    _billed(second)
    assert second.stop == "end_turn" and second.turn.tool_calls == ()


@pytest.mark.live
@pytest.mark.enable_socket
@pytest.mark.skipif(not os.environ.get(_ANTHROPIC_KEY_ENV), reason=f"set {_ANTHROPIC_KEY_ENV}")
def test_anthropic_tool_loop_live() -> None:
    from firstline.llm.providers.anthropic import AnthropicProvider

    provider = AnthropicProvider(api_key=os.environ[_ANTHROPIC_KEY_ENV])
    assert provider.model_available("claude-opus-5-5") is True
    _two_turn_loop(provider, "claude-opus-5-5")


@pytest.mark.live
@pytest.mark.enable_socket
@pytest.mark.skipif(not os.environ.get(_OPENAI_KEY_ENV), reason=f"set {_OPENAI_KEY_ENV}")
def test_openai_tool_loop_live() -> None:
    from firstline.llm.providers.openai import OpenAIProvider

    provider = OpenAIProvider(api_key=os.environ[_OPENAI_KEY_ENV])
    model = os.environ.get("FIRSTLINE_LIVE_OPENAI_MODEL", "gpt-5")
    assert provider.model_available(model) is True
    _two_turn_loop(provider, model)


@pytest.mark.live
@pytest.mark.enable_socket
@pytest.mark.skipif(not os.environ.get(_GEMINI_KEY_ENV), reason=f"set {_GEMINI_KEY_ENV}")
def test_gemini_tool_loop_live() -> None:
    from firstline.llm.providers.gemini import GeminiProvider

    provider = GeminiProvider(api_key=os.environ[_GEMINI_KEY_ENV])
    model = os.environ.get("FIRSTLINE_LIVE_GEMINI_MODEL", "gemini-3-pro-preview")
    assert provider.model_available(model) is True
    _two_turn_loop(provider, model)
