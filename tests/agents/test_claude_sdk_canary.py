"""Canary: the real bundled Claude Code CLI, run through the adapter, against a localhost stub.

Skipped unless FIRSTLINE_CANARY=1. It spawns the bundled CLI with ANTHROPIC_BASE_URL pointed at
a stand-in for the Messages API on 127.0.0.1, so it spends nothing and reaches no external
host. Sockets are enabled for these tests only, and connections only to 127.0.0.1.

    FIRSTLINE_CANARY=1 uv run pytest tests/agents/test_claude_sdk_canary.py
"""

from __future__ import annotations

import os
import time
from decimal import Decimal
from pathlib import Path

import pytest

from firstline.agents._messages_stub import MessagesStub
from firstline.agents.claude_sdk import ClaudeSdkAgent, canary_self_test
from firstline.ports.agent import AgentLimits, InvestigationRequest
from firstline.safety.redact import Redactor

_CANARY = pytest.mark.skipif(
    os.environ.get("FIRSTLINE_CANARY") != "1", reason="set FIRSTLINE_CANARY=1 to run the real CLI"
)
_IDLE_SECONDS = 5.0  # time the spawned CLI gets for any startup traffic


class _NoTools:
    def summarize_logs(self, query_name: str, args: dict[str, str], window_hours: int) -> str:
        return ""

    def recent_changes(
        self, repo: str, path: str | None, since_days: int
    ) -> list[tuple[str, str, str]]:
        return []

    def kb_search(self, query: str) -> str:
        return ""

    def similar_tickets(self) -> str:
        return ""


@pytest.mark.canary
@pytest.mark.enable_socket
@pytest.mark.allow_hosts(["127.0.0.1"])
@_CANARY
def test_canary_real_cli_only_ever_sees_redacted_read_output() -> None:
    assert canary_self_test()


@pytest.mark.canary
@pytest.mark.enable_socket
@pytest.mark.allow_hosts(["127.0.0.1"])
@_CANARY
def test_canary_real_cli_sends_nothing_before_the_prompt(tmp_path: Path) -> None:
    """The ground for `AgentResult.started=False` after a launch: the real CLI, spawned and
    left idle without a prompt (the checkpoint before the prompt waits, then says stop), sends
    no Messages request, and the run reports not started.

    (A run stopped at the init frame is different: that frame arrives after the prompt, and
    the CLI's first Messages request is often already on its way, so such a run is charged.)
    """

    def idle_then_stop() -> bool:
        time.sleep(_IDLE_SECONDS)  # the CLI is up (initialize answered) and gets no prompt
        return False

    target = tmp_path / "snapshot" / "acme-canary" / "app.py"
    target.parent.mkdir(parents=True)
    target.write_text("print('ok')\n")
    with MessagesStub(str(target.resolve()), {}, "claude-opus-5-5") as stub:
        req = InvestigationRequest(
            run_id="canary",
            case_key="canary",
            case_text='{"title": "canary"}',
            triage_summary="route=bug priority=low labels=none",
            snapshot_root=target.parent.parent,
            repos=["acme-canary"],
            log_queries=[],
            redactor=Redactor("canary", b"firstline-canary"),
            tools=_NoTools(),
            limits=AgentLimits(
                model="claude-opus-5-5",
                effort="low",
                max_turns=2,
                max_tool_calls=2,
                max_budget_usd=Decimal("0.5"),
                max_wall_seconds=60,
            ),
            checkpoint=idle_then_stop,
        )
        agent = ClaudeSdkAgent("canary-not-a-real-key", system_prompt="canary")
        result = agent._investigate(req, base_url=stub.base_url)  # pyright: ignore[reportPrivateUsage]
        requests = stub.requests
    assert result.started is False, result.error
    assert result.error and "run stopped" in result.error
    assert requests == []
