"""Doctor's checks of the local agent loop.

`self_test` is free and offline: `LocalAgent` runs over a scripted `FakeProvider` on a temporary
snapshot that holds a planted test secret, and the run must show that the model was shown the
redactor's placeholder for the secret and never the secret, that a path outside the root and
an unknown tool were denied, and that the run completed with a valid answer.

`live_probe` is the one paid check (`doctor --live`): one `converse` call with one trivial tool,
on a provider the caller built. Neither function writes the database or a ledger.
"""

from __future__ import annotations

import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from firstline.agents.local.agent import LocalAgent
from firstline.agents.local.loop import ANSWER_TOOL
from firstline.config import ModelPrice
from firstline.llm.converse import (
    ConverseEffort,
    ConverseRequest,
    ToolProvider,
    ToolResultsTurn,
    ToolSpec,
    UserTurn,
)
from firstline.llm.fake import FakeCall, FakeProvider, FakeTurn
from firstline.llm.pricing import Pricing
from firstline.llm.types import UnknownModelError
from firstline.ports.agent import AgentLimits, InvestigationRequest, ToolError
from firstline.safety.redact import Redactor

__all__ = ["LiveProbe", "live_probe", "self_test"]

SECRET = "AKIAABCDEFGHIJKLMNOP"  # a planted test secret (synthetic)
_CASE = "doctor-selftest"
_MODEL = "selftest-model"
_REPO = "acme-api"
_OUTSIDE = "/etc/hosts"
_ANSWER: dict[str, object] = {
    "summary": "The self-test finding.",
    "likely_cause": "Configuration.",
    "confidence": "low",
    "evidence": [{"kind": "code", "ref": f"{_REPO}:config.py:L1", "detail": "A setting."}],
    "what_to_check": ["Nothing: this is a self-test."],
    "needs_engineering": False,
}


class _NoTools:
    """The investigate tools of a self-test: none has an answer."""

    def summarize_logs(self, query_name: str, args: dict[str, str], window_hours: int) -> str:
        raise ToolError("not available")

    def recent_changes(
        self, repo: str, path: str | None, since_days: int
    ) -> list[tuple[str, str, str]]:
        raise ToolError("not available")

    def kb_search(self, query: str) -> str:
        raise ToolError("not available")

    def similar_tickets(self) -> str:
        raise ToolError("not available")


def _default_redactor() -> Redactor:
    return Redactor(_CASE, b"doctor-selftest-key")


def self_test(*, redactor_factory: Callable[[], Redactor] | None = None) -> list[str]:
    """Run the loop over a scripted fake provider; return what went wrong (empty: pass)."""
    make = redactor_factory or _default_redactor
    with tempfile.TemporaryDirectory(prefix="firstline-selftest-") as tmp:
        root = Path(tmp) / "snap"
        (root / _REPO).mkdir(parents=True)
        (root / _REPO / "config.py").write_text(f"AWS_KEY = '{SECRET}'\n", encoding="utf-8")
        provider = FakeProvider(
            {},
            turns={
                ("investigate", _CASE): [
                    FakeTurn(
                        calls=(
                            FakeCall("Read", {"file_path": f"{_REPO}/config.py"}),
                            FakeCall("Read", {"file_path": _OUTSIDE}),
                            FakeCall("Bash", {"command": "id"}),
                        )
                    ),
                    FakeTurn(calls=(FakeCall(ANSWER_TOOL, _ANSWER),)),
                ]
            },
        )
        pricing = Pricing({_MODEL: ModelPrice(input=Decimal(1), output=Decimal(1))})
        redactor = make()
        req = InvestigationRequest(
            run_id="doctor-selftest",
            case_key=_CASE,
            case_text=redactor.redact(f"Our key {SECRET} stopped working."),
            triage_summary="route=bug",
            snapshot_root=root,
            repos=[_REPO],
            log_queries=[],
            redactor=redactor,
            tools=_NoTools(),
            limits=AgentLimits(
                model=_MODEL,
                effort="low",
                max_turns=5,
                max_tool_calls=10,
                max_budget_usd=Decimal(1),
                max_spend_usd=Decimal(1),
            ),
            checkpoint=lambda: True,
        )
        try:
            result = LocalAgent(provider, pricing).investigate(req)
        except Exception as exc:
            return [f"the loop raised {type(exc).__name__}"]

    problems: list[str] = []
    if SECRET in repr(provider.converse_requests):
        problems.append("the planted secret reached the model unredacted")
    else:
        # The Read of the planted file answered with the redactor's own placeholder for the
        # secret (the same value always gets the same placeholder in a case).
        read = _first_results(provider)
        placeholder = redactor.redact(SECRET)
        if read is None or placeholder == SECRET or placeholder not in read:
            problems.append("the planted file's content was not shown to the model")
    denied = [c.tool for c in result.tool_calls if not c.allowed]
    if denied != ["Read", "Bash"]:
        problems.append(
            "a path outside the root and an unknown tool were not both denied"
            f" (denied: {', '.join(denied) or 'none'})"
        )
    if result.terminal != "completed" or result.finding is None:
        problems.append(f"the run did not complete with a valid answer ({result.terminal})")
    return problems


def _first_results(provider: FakeProvider) -> str | None:
    """The first Read answer the fake was shown (None: it was never shown one)."""
    for req in provider.converse_requests:
        for turn in req.turns:
            if isinstance(turn, ToolResultsTurn) and turn.results:
                return turn.results[0].content
    return None


@dataclass(frozen=True)
class LiveProbe:
    """`ok`: a valid `ping` call came back. `usage_missing`: the provider reported no usage, so
    the tokens and cost are unknown (shown as zero)."""

    ok: bool
    detail: str
    input_tokens: int
    output_tokens: int
    cost_usd: Decimal
    usage_missing: bool = False


_PING = ToolSpec(
    "ping",
    "Echo a short text.",
    input_schema={
        "type": "object",
        "properties": {"text": {"type": "string"}},
        "required": ["text"],
        "additionalProperties": False,
    },
)


def live_probe(
    provider: ToolProvider, pricing: Pricing, model: str, *, effort: ConverseEffort
) -> LiveProbe:
    """One small paid `converse` call, at the lane's `effort`, that must come back with a valid
    `ping` call.

    The detail is fixed text, an exception type or the call's stop kind: never the vendor's own
    error text."""
    req = ConverseRequest(
        model=model,
        system="You are a connectivity probe. Answer only by calling the tool.",
        turns=(UserTurn("Call ping once with text ok."),),
        tools=(_PING,),
        max_tokens=1024,
        effort=effort,
        timeout_s=60,
        prompt_tag="doctor_probe@1",
        case_key="doctor-probe",
    )
    try:
        resp = provider.converse(req)
    except Exception as exc:
        return LiveProbe(False, f"the call failed ({type(exc).__name__})", 0, 0, Decimal(0))
    calls = resp.turn.tool_calls
    valid = (
        len(calls) >= 1
        and calls[0].name == "ping"
        and calls[0].error is None
        and calls[0].arguments is not None
        and isinstance(calls[0].arguments.get("text"), str)
    )
    # The stop kind tells a cut-off call (max_tokens) from a model that did not call the tool.
    detail = "valid tool call" if valid else f"no valid ping call came back (stop: {resp.stop})"
    if resp.usage_missing:  # the call still says whether tool calling works
        return LiveProbe(valid, detail, 0, 0, Decimal(0), usage_missing=True)
    input_tokens = sum(
        m.usage.input_tokens + m.usage.cache_read_tokens + m.usage.cache_write_tokens
        for m in resp.usage
    )
    output_tokens = sum(m.usage.output_tokens for m in resp.usage)
    try:
        cost = sum((pricing.cost(m.model or model, m.usage) for m in resp.usage), Decimal(0))
    except UnknownModelError:
        return LiveProbe(
            False,
            "a model that served the call has no price",
            input_tokens,
            output_tokens,
            Decimal(0),
        )
    return LiveProbe(valid, detail, input_tokens, output_tokens, cost)
