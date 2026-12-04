"""Firstline's own agent loop over a scripted provider: terminals, errors, retries, setup,
turn handling, the transcript, stopping, and the result's fields."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Mapping
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from firstline import prompts
from firstline.agents.common import investigate_tool_specs, run_investigate_tool
from firstline.agents.guard import (
    FAILED_REASON,
    TRUNCATED_MARKER,
    WITHHELD_MARKER,
    GuardDecision,
    ToolGuard,
)
from firstline.agents.local import LocalAgent
from firstline.agents.local import agent as agent_module
from firstline.agents.local import loop as loop_module
from firstline.agents.local.agent import LOCAL_INVESTIGATE
from firstline.agents.local.files import FILE_TOOL_SPECS, FileTools
from firstline.agents.local.loop import (
    ANSWER_TOOL,
    CALL_TIMEOUT_S,
    LAST_TURN,
    MAX_ANSWER_ATTEMPTS,
    MIN_WALL_LEFT_S,
    NOT_RUN,
    NUDGE,
    RETRY_DELAYS_S,
    WATCH_INTERVAL_S,
    ToolRunner,
    answer_spec,
    run_loop,
)
from firstline.agents.local.spend import MIN_OUTPUT_TOKENS, TURN_MAX_TOKENS
from firstline.config import ModelPrice
from firstline.llm.converse import (
    AssistantTurn,
    ConverseRequest,
    ConverseResponse,
    ModelUsage,
    ToolResultsTurn,
    UserTurn,
)
from firstline.llm.fake import FakeCall, FakeProvider, FakeTurn
from firstline.llm.pricing import Pricing
from firstline.llm.types import Usage
from firstline.ports.agent import (
    AgentLimits,
    AgentResult,
    Finding,
    FixSpec,
    InvestigationRequest,
    ModelSpend,
    ToolCallRecord,
    ToolError,
)
from firstline.prompts import PromptIntegrityError
from firstline.safety.redact import Redactor

MODEL = "test-model"
# Per million tokens; the dearer input rate is cache_write (2). A default scripted call bills
# 100 input and 50 output tokens: 0.0006.
PRICING = Pricing(
    {
        MODEL: ModelPrice(
            input=Decimal(1), output=Decimal(10), cache_read=Decimal("0.1"), cache_write=Decimal(2)
        )
    }
)
CASE = "case-1"
KEY = b"test-secret"
PROMPT = "Test system prompt."
SECRET = "AKIAABCDEFGHIJKLMNOP"
ANSWER: dict[str, object] = {
    "summary": "Retries stop early.",
    "likely_cause": "The retry cap is three.",
    "confidence": "medium",
    "evidence": [{"kind": "code", "ref": "acme-api:src/retry.py:L1", "detail": "The cap."}],
    "what_to_check": ["The retry setting."],
    "affected_area": None,
    "needs_engineering": True,
}


# --- helpers ---------------------------------------------------------------------------------


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class Sleeper:
    def __init__(self, clock: Clock, events: list[object] | None = None) -> None:
        self.clock = clock
        self.calls: list[float] = []
        self.events = events

    def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)
        if self.events is not None:
            self.events.append(("sleep", seconds))
        self.clock.now += seconds


class Tools:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def summarize_logs(self, query_name: str, args: dict[str, str], window_hours: int) -> str:
        self.calls.append("logs")
        return "3 timeouts"

    def recent_changes(
        self, repo: str, path: str | None, since_days: int
    ) -> list[tuple[str, str, str]]:
        self.calls.append("changes")
        return [("abc1234", "2026-12-01", "Tune retries")]

    def kb_search(self, query: str) -> str:
        self.calls.append("kb")
        return "Retries: five attempts."

    def similar_tickets(self) -> str:
        self.calls.append("similar")
        return "SUP-1: retries"


class Timed(FakeProvider):
    """Advances the clock by the next step during each call."""

    def __init__(self, clock: Clock, steps: list[float], *turns: FakeTurn) -> None:
        super().__init__({}, turns={("investigate", CASE): list(turns)})
        self.clock = clock
        self.steps = steps

    def converse(self, req: ConverseRequest) -> ConverseResponse:
        if self.steps:
            self.clock.now += self.steps.pop(0)
        return super().converse(req)


def answer(args: Mapping[str, object] = ANSWER) -> FakeCall:
    return FakeCall(ANSWER_TOOL, args)


def read(path: str = "acme-api/src/retry.py", id: str | None = None) -> FakeCall:
    return FakeCall("Read", {"file_path": path}, id=id)


def limits(**kw: Any) -> AgentLimits:
    values: dict[str, Any] = {
        "model": MODEL,
        "effort": "low",
        "max_turns": 10,
        "max_tool_calls": 20,
        "max_budget_usd": Decimal("1"),
        "max_spend_usd": Decimal("2"),
    }
    values.update(kw)
    return AgentLimits(**values)


def request(
    root: Path,
    *,
    lim: AgentLimits | None = None,
    checkpoint: Callable[[], bool] = lambda: True,
    redactor: Redactor | None = None,
    tools: Tools | None = None,
) -> InvestigationRequest:
    return InvestigationRequest(
        run_id="run-1",
        case_key=CASE,
        case_text="Webhooks stop retrying after three attempts.",
        triage_summary="route=bug",
        snapshot_root=root,
        repos=["acme-api"],
        log_queries=["webhook_errors"],
        redactor=redactor if redactor is not None else Redactor(CASE, KEY),
        tools=tools if tools is not None else Tools(),
        limits=lim if lim is not None else limits(),
        checkpoint=checkpoint,
    )


def provider(*turns: FakeTurn) -> FakeProvider:
    return FakeProvider({}, turns={("investigate", CASE): list(turns)})


def agent(
    p: FakeProvider,
    *,
    clock: Clock | None = None,
    sleep: Callable[[float], None] | None = None,
    interval: float = WATCH_INTERVAL_S,
) -> LocalAgent:
    clock = clock if clock is not None else Clock()
    return LocalAgent(
        p,
        PRICING,
        system_prompts={"investigate": PROMPT},
        clock=clock,
        sleep=sleep if sleep is not None else Sleeper(clock),
        watch_interval_s=interval,
    )


def run(root: Path, *turns: FakeTurn, **kw: Any) -> tuple[AgentResult, FakeProvider]:
    p = provider(*turns)
    return agent(p).investigate(request(root, **kw)), p


def results(req: ConverseRequest) -> ToolResultsTurn:
    turn = req.turns[-1]
    assert isinstance(turn, ToolResultsTurn)
    return turn


def checks_until(stop_at: int, log: list[object] | None = None) -> Callable[[], bool]:
    """A checkpoint that says stop on its `stop_at`-th call."""
    count = 0

    def checkpoint() -> bool:
        nonlocal count
        count += 1
        if log is not None:
            log.append("check")
        return count < stop_at

    return checkpoint


@pytest.fixture
def snap(tmp_path: Path) -> Path:
    root = tmp_path / "snap"
    src = root / "acme-api" / "src"
    src.mkdir(parents=True)
    (src / "retry.py").write_text("MAX_RETRIES = 3\nDELAY = 5\n")
    (src / "other.py").write_text("def other():\n    return 1\n")
    return root


# --- identity and prompt ---------------------------------------------------------------------


def test_agent_identity() -> None:
    a = LocalAgent(provider(), PRICING)
    assert a.backend == "local"
    assert a.provider == "fake"


def test_locked_prompt_by_default(snap: Path) -> None:
    p = provider(FakeTurn(calls=(answer(),)))
    result = LocalAgent(p, PRICING, clock=Clock()).investigate(request(snap))
    assert result.terminal == "completed"
    assert p.converse_requests[0].system == prompts.load("investigate@1").text


# --- terminals -------------------------------------------------------------------------------


def test_completed(snap: Path) -> None:
    result, p = run(snap, FakeTurn(calls=(read(),)), FakeTurn(calls=(answer(),)))
    assert result.terminal == "completed"
    assert result.finding == Finding.model_validate(ANSWER)
    assert result.error is None and result.started
    first, second = p.converse_requests
    assert first.system == PROMPT
    assert (first.model, first.effort, first.prompt_tag, first.case_key) == (
        MODEL,
        "low",
        "investigate@1",
        CASE,
    )
    assert [t.name for t in first.tools] == [
        "Read",
        "Grep",
        "Glob",
        "logs_summarize",
        "recent_changes",
        "kb_search",
        "similar_tickets",
        ANSWER_TOOL,
    ]
    assert first.max_tokens == TURN_MAX_TOKENS
    assert first.timeout_s == CALL_TIMEOUT_S
    [only] = results(second).results
    assert "MAX_RETRIES = 3" in only.content and not only.is_error


def test_max_turns(snap: Path) -> None:
    result, p = run(
        snap,
        FakeTurn(calls=(read(),)),
        FakeTurn(calls=(read(),)),
        FakeTurn(calls=(answer(),)),
        lim=limits(max_turns=2),
    )
    assert result.terminal == "max_turns"
    assert result.turns == 2 and result.finding is None
    assert len(p.converse_requests) == 2


def test_max_budget_soft(snap: Path) -> None:
    # The second call would bring 0.0006 + 0.0006 past the 0.001 soft cap.
    result, p = run(
        snap,
        FakeTurn(calls=(read(),)),
        FakeTurn(calls=(answer(),)),
        lim=limits(max_budget_usd=Decimal("0.001")),
    )
    assert result.terminal == "max_budget"
    assert len(p.converse_requests) == 1
    assert result.spend == [ModelSpend(model=MODEL, input_tokens=100, output_tokens=50)]


def test_max_budget_hard(snap: Path) -> None:
    # Room for a call, but not for 16,000 output tokens: max_tokens shrinks to fit.
    result, p = run(snap, FakeTurn(calls=(answer(),)), lim=limits(max_spend_usd=Decimal("0.1")))
    assert result.terminal == "completed"
    assert MIN_OUTPUT_TOKENS <= p.converse_requests[0].max_tokens < TURN_MAX_TOKENS
    # Under 2,000 output tokens: the run stops before any call.
    result, p = run(snap, FakeTurn(calls=(answer(),)), lim=limits(max_spend_usd=Decimal("0.02")))
    assert result.terminal == "max_budget"
    assert p.converse_requests == []
    assert result.spend == [] and result.started is False


def test_no_output_after_nudge(snap: Path) -> None:
    result, p = run(snap, FakeTurn(text="It is the retries."), FakeTurn(text="Done."))
    assert result.terminal == "no_output" and result.finding is None
    assert len(p.converse_requests) == 2
    assert p.converse_requests[1].turns[-1] == UserTurn(NUDGE)
    assert result.turns == 2


def test_no_output_after_three_invalid_answers(snap: Path) -> None:
    bad = FakeCall(ANSWER_TOOL, {"summary": "only this"})
    result, p = run(snap, *[FakeTurn(calls=(bad,))] * 5)
    assert MAX_ANSWER_ATTEMPTS == 3
    assert result.terminal == "no_output"
    assert len(p.converse_requests) == 3


def test_aborted_by_checkpoint(snap: Path) -> None:
    # Setup and turn 1 pass; the check before turn 2 says stop.
    result, p = run(
        snap, FakeTurn(text="thinking"), FakeTurn(calls=(answer(),)), checkpoint=checks_until(3)
    )
    assert result.terminal == "aborted" and result.started
    assert result.error == "run stopped (lease lost or kill switch on)"
    assert len(p.converse_requests) == 1

    def raises() -> bool:
        raise RuntimeError("database locked")

    calls = 0

    def flaky() -> bool:
        nonlocal calls
        calls += 1
        return raises() if calls == 3 else True

    result, p = run(snap, FakeTurn(text="thinking"), FakeTurn(calls=(answer(),)), checkpoint=flaky)
    assert result.terminal == "aborted" and len(p.converse_requests) == 1


def test_aborted_by_wall_clock(snap: Path) -> None:
    # The first call takes all but 29 s of the 840 s limit: the next turn does not start.
    clock = Clock()
    p = Timed(clock, [811.0], FakeTurn(calls=(read(),)), FakeTurn(calls=(answer(),)))
    result = agent(p, clock=clock).investigate(request(snap))
    assert result.terminal == "aborted"
    assert result.error == "wall-clock limit reached"
    assert len(p.converse_requests) == 1

    # A call still running at the limit is abandoned and charged at its estimate.
    clock = Clock()
    release = threading.Event()
    p = provider(FakeTurn(calls=(answer(),), block=release))
    count = 0

    def checkpoint() -> bool:
        nonlocal count
        count += 1
        if count == 3:  # the first tick of the call
            clock.now += 900
        return True

    try:
        result = agent(p, clock=clock, interval=0.01).investigate(
            request(snap, checkpoint=checkpoint)
        )
    finally:
        release.set()
    assert result.terminal == "aborted" and result.error == "wall-clock limit reached"
    [entry] = result.spend
    assert entry.estimated and entry.output_tokens == p.converse_requests[0].max_tokens
    assert result.turns == 0


# --- errors ----------------------------------------------------------------------------------


def test_error_on_refusal(snap: Path) -> None:
    result, p = run(snap, FakeTurn(error="refusal", usage=(ModelUsage(MODEL, Usage(300, 20)),)))
    assert result.terminal == "error"
    assert result.error == "the model refused to answer"
    assert result.spend == [ModelSpend(model=MODEL, input_tokens=300, output_tokens=20)]
    assert result.started and len(p.converse_requests) == 1


def test_error_on_rejected(snap: Path) -> None:
    result, p = run(snap, FakeTurn(error="rejected"), FakeTurn(calls=(answer(),)))
    assert result.terminal == "error"
    assert result.error == "the provider rejected the request (400)"
    assert result.spend == [] and result.started
    assert len(p.converse_requests) == 1  # never retried


def test_error_unpriced_fallback_model_keeps_usage(snap: Path) -> None:
    usage = (ModelUsage(MODEL, Usage(100, 0)), ModelUsage("fallback-unpriced", Usage(100, 50)))
    result, p = run(snap, FakeTurn(calls=(read(),), usage=usage), FakeTurn(calls=(answer(),)))
    assert result.terminal == "error" and result.error == "unpriced model"
    assert [(s.model, s.input_tokens, s.output_tokens) for s in result.spend] == [
        (MODEL, 100, 0),
        ("fallback-unpriced", 100, 50),
    ]
    assert result.tool_calls == [] and len(p.converse_requests) == 1
    # A refusal billed to the fallback ends the same way.
    result, _ = run(snap, FakeTurn(error="refusal", usage=usage))
    assert result.terminal == "error" and result.error == "unpriced model"
    assert [s.model for s in result.spend] == [MODEL, "fallback-unpriced"]


def test_unexpected_exception_type_name_only(snap: Path) -> None:
    class Exploding(FakeProvider):
        def converse(self, req: ConverseRequest) -> ConverseResponse:
            self.converse_requests.append(req)
            raise RuntimeError(f"vendor said {SECRET}")

    p = Exploding({})
    result = agent(p).investigate(request(snap))
    assert result.terminal == "error"
    assert result.error == "model call failed (RuntimeError)"
    assert SECRET not in result.model_dump_json()
    [entry] = result.spend  # it may have been billed: charged at its estimate
    assert entry.estimated

    class Broken(Tools):
        def kb_search(self, query: str) -> str:
            raise KeyError(SECRET)

    result, p = run(
        snap,
        FakeTurn(calls=(FakeCall("kb_search", {"query": "retries"}),)),
        FakeTurn(calls=(answer(),)),
        tools=Broken(),
    )
    [res] = results(p.converse_requests[1]).results
    assert res.content == "tool failed (KeyError)" and res.is_error
    assert result.terminal == "completed"


# --- retries ---------------------------------------------------------------------------------


def test_retry_schedule_and_rechecks(snap: Path) -> None:
    # Unbilled failures are retried after 5, 20 and 60 s, with the checkpoint before each try.
    events: list[object] = []
    clock = Clock()
    p = provider(*[FakeTurn(error="retryable_unbilled")] * 3, FakeTurn(calls=(answer(),)))
    sleeper = Sleeper(clock, events)
    result = agent(p, clock=clock, sleep=sleeper, interval=100).investigate(
        request(snap, checkpoint=checks_until(100, events))
    )
    assert result.terminal == "completed" and result.spend[0].estimated is False
    assert sleeper.calls == list(RETRY_DELAYS_S) == [5, 20, 60]
    assert events == [
        "check",  # setup
        "check",
        ("sleep", 5),
        "check",
        ("sleep", 20),
        "check",
        ("sleep", 60),
        "check",
    ]
    assert len(p.converse_requests) == 4

    # With 30 s ticks the 60 s wait is two ticks, with a check between them.
    events = []
    clock = Clock()
    p = provider(*[FakeTurn(error="retryable_unbilled")] * 3, FakeTurn(calls=(answer(),)))
    sleeper = Sleeper(clock, events)
    agent(p, clock=clock, sleep=sleeper, interval=30).investigate(
        request(snap, checkpoint=checks_until(100, events))
    )
    assert sleeper.calls == [5, 20, 30, 30]
    assert events[-4:] == [("sleep", 30), "check", ("sleep", 30), "check"]

    # The hard check reruns: a maybe-billed failure is charged, so the retry gets less room.
    result, p = run(
        snap,
        FakeTurn(error="retryable"),
        FakeTurn(calls=(answer(),)),
        lim=limits(max_spend_usd=Decimal("0.3")),
    )
    first, retry = p.converse_requests
    assert first.max_tokens == TURN_MAX_TOKENS
    assert MIN_OUTPUT_TOKENS <= retry.max_tokens < first.max_tokens
    assert result.terminal == "completed"

    # The soft check reruns: the charged failure brings the next call past the soft cap.
    result, p = run(
        snap,
        FakeTurn(calls=(read(),)),
        FakeTurn(error="retryable"),
        FakeTurn(calls=(answer(),)),
        lim=limits(max_budget_usd=Decimal("0.05")),
    )
    assert result.terminal == "max_budget" and len(p.converse_requests) == 2

    # The checkpoint reruns: a stop before a retry ends the run.
    result, p = run(
        snap,
        FakeTurn(error="retryable_unbilled"),
        FakeTurn(calls=(answer(),)),
        checkpoint=checks_until(3),
    )
    assert result.terminal == "aborted" and len(p.converse_requests) == 1


def test_call_timeout_cut_to_wall_left(snap: Path) -> None:
    clock = Clock()  # 840 s limit from 1000: the run must end by 1840
    p = Timed(
        clock,
        [700.0, 100.0, 11.0],
        FakeTurn(calls=(read(),)),
        FakeTurn(calls=(read(),)),
        FakeTurn(calls=(read(),)),
        FakeTurn(calls=(answer(),)),
    )
    result = agent(p, clock=clock).investigate(request(snap))
    assert [r.timeout_s for r in p.converse_requests] == [CALL_TIMEOUT_S, 140, 40]
    assert result.terminal == "aborted"  # 29 s left: no fourth call
    assert MIN_WALL_LEFT_S == 30

    # A retry is not made when its wait would leave under 30 s.
    clock = Clock()
    p = Timed(
        clock,
        [790.0],
        FakeTurn(error="retryable_unbilled"),
        FakeTurn(error="retryable_unbilled"),
        FakeTurn(calls=(answer(),)),
    )
    sleeper = Sleeper(clock)
    result = agent(p, clock=clock, sleep=sleeper).investigate(request(snap))
    assert sleeper.calls == [5]  # 45 s left after it; the 20 s wait would leave 25
    assert [r.timeout_s for r in p.converse_requests] == [CALL_TIMEOUT_S, 45]
    assert result.terminal == "aborted"


def test_first_call_unbilled_exhausted_not_started_retryable(snap: Path) -> None:
    result, p = run(snap, *[FakeTurn(error="retryable_unbilled")] * 4)
    assert len(p.converse_requests) == 4
    assert result.started is False and result.retryable is True
    assert result.terminal == "error"
    assert result.spend == [] and result.spend_complete


def test_exhausted_after_billed_call_is_error(snap: Path) -> None:
    result, p = run(snap, FakeTurn(calls=(read(),)), *[FakeTurn(error="retryable_unbilled")] * 4)
    assert len(p.converse_requests) == 5
    assert result.terminal == "error" and result.started and not result.retryable
    assert result.error == "provider unavailable (retries used up)"
    # Every attempt of a first call may have been billed: charged, so not a retryable run.
    result, p = run(snap, *[FakeTurn(error="retryable")] * 4)
    assert result.terminal == "error" and result.started and not result.retryable
    [entry] = result.spend
    assert entry.estimated and entry.output_tokens == 4 * TURN_MAX_TOKENS


def test_estimated_charge_only_when_maybe_billed(snap: Path) -> None:
    result, p = run(
        snap,
        FakeTurn(error="retryable_unbilled"),
        FakeTurn(error="retryable"),
        FakeTurn(error="rejected"),
    )
    assert result.terminal == "error" and len(p.converse_requests) == 3
    [entry] = result.spend
    assert entry.estimated and entry.output_tokens == p.converse_requests[1].max_tokens
    # The estimate's input is under the dearer input rate (cache_write here).
    assert entry.input_tokens == 0 and entry.cache_write_tokens > 0
    result, _ = run(snap, FakeTurn(error="rejected"))
    assert result.spend == []


# --- setup -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad",
    [
        {"max_turns": 0},
        {"max_tool_calls": -1},
        {"max_budget_usd": Decimal(0)},
        {"max_budget_usd": Decimal("NaN")},
        {"max_spend_usd": Decimal("-1")},
        {"max_wall_seconds": 0},
        {"max_tool_result_chars": 0},
    ],
)
def test_started_false_on_bad_limits(snap: Path, bad: dict[str, Any]) -> None:
    # model_copy skips validation, as a caller building limits by hand might.
    result, p = run(snap, FakeTurn(calls=(answer(),)), lim=limits().model_copy(update=bad))
    assert result.started is False and result.terminal == "error"
    assert result.error is not None and result.error.startswith("invalid limits")
    assert p.converse_requests == []


def test_started_false_on_each_setup_failure(
    snap: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    checked: list[str] = []

    def checkpoint() -> bool:
        checked.append("check")
        return True

    def fails(**kw: Any) -> tuple[AgentResult, FakeProvider]:
        return run(snap, FakeTurn(calls=(answer(),)), checkpoint=checkpoint, **kw)

    cases: list[tuple[str, AgentResult, FakeProvider]] = []
    cases.append(("limits", *fails(lim=limits(max_turns=0))))
    cases.append(("unpriced", *fails(lim=limits(model="unpriced-model"))))
    p = provider(FakeTurn(calls=(answer(),)))
    missing = agent(p).investigate(request(tmp_path / "missing", checkpoint=checkpoint))
    cases.append(("root", missing, p))

    class Failing(Redactor):
        def redact(self, text: str) -> str:
            from firstline.safety.redact import RedactionError

            raise RedactionError("cannot redact safely")

    cases.append(("redaction", *fails(redactor=Failing(CASE, KEY))))

    def boom(tag: str) -> prompts.Prompt:
        raise PromptIntegrityError("tampered")

    with monkeypatch.context() as m:
        m.setattr(prompts, "load", boom)
        p = provider(FakeTurn(calls=(answer(),)))
        locked = LocalAgent(p, PRICING, clock=Clock()).investigate(
            request(snap, checkpoint=checkpoint)
        )
    cases.append(("prompt", locked, p))
    assert checked == []  # every failure above comes before the checkpoint

    stop, p = run(snap, FakeTurn(calls=(answer(),)), checkpoint=lambda: False)
    cases.append(("checkpoint", stop, p))

    for name, result, prov in cases:
        assert result.started is False, name
        assert result.spend == [] and result.turns == 0, name
        assert result.error, name
        assert prov.converse_requests == [], name
        assert result.terminal == ("aborted" if name == "checkpoint" else "error"), name
    errors = {name: result.error for name, result, _ in cases}
    assert errors["unpriced"] == "the lane model has no price"
    assert errors["root"] == "the run's root is missing or not a directory"
    assert errors["redaction"] == "the first message could not be redacted (RedactionError)"
    assert errors["prompt"] == "prompt investigate@1 unavailable (PromptIntegrityError)"
    assert errors["checkpoint"] == "run stopped (lease lost or kill switch on)"


# --- turn handling ---------------------------------------------------------------------------


def test_answer_beside_other_calls_ends_run_others_not_run(snap: Path) -> None:
    tools = Tools()
    result, p = run(
        snap,
        FakeTurn(calls=(FakeCall("kb_search", {"query": "retries"}), answer(), read())),
        tools=tools,
    )
    assert result.terminal == "completed" and result.finding is not None
    assert tools.calls == [] and result.tool_calls == []
    assert len(p.converse_requests) == 1


def test_invalid_answer_error_names_fields_not_values(snap: Path) -> None:
    bad = dict(
        ANSWER,
        confidence="certainly-sure",
        evidence=[{"kind": "code", "ref": "r", "detail": "z" * 400}],
    )
    result, p = run(
        snap,
        FakeTurn(
            calls=(read(), FakeCall(ANSWER_TOOL, bad), FakeCall(ANSWER_TOOL, invalid_json=True))
        ),
        FakeTurn(calls=(answer(),)),
    )
    assert result.terminal == "completed"
    not_run, invalid, unparsed = results(p.converse_requests[1]).results
    assert (not_run.name, not_run.content, not_run.is_error) == ("Read", NOT_RUN, True)
    assert invalid.is_error and invalid.name == ANSWER_TOOL
    assert "confidence:literal_error" in invalid.content
    assert "evidence.0.detail:string_too_long" in invalid.content
    assert "certainly" not in invalid.content and "zzz" not in invalid.content
    assert unparsed.is_error and "not valid JSON" in unparsed.content
    assert result.tool_calls == []  # the Read was never run


def test_parallel_calls_run_in_order_one_results_turn(snap: Path) -> None:
    calls = (
        read(),
        FakeCall("Grep", {"pattern": "DELAY", "output_mode": "content"}),
        FakeCall("Glob", {"pattern": "*.py"}),
        FakeCall("kb_search", {"query": "retries"}),
    )
    result, p = run(snap, FakeTurn(calls=calls), FakeTurn(calls=(answer(),)))
    assert result.terminal == "completed"
    turn = results(p.converse_requests[1])
    assert turn.note is None
    assert [r.name for r in turn.results] == ["Read", "Grep", "Glob", "kb_search"]
    assert [r.call_id for r in turn.results] == ["fake-0-0", "fake-0-1", "fake-0-2", "fake-0-3"]
    read_r, grep_r, glob_r, kb_r = turn.results
    assert "MAX_RETRIES = 3" in read_r.content
    assert "acme-api/src/retry.py:2:DELAY = 5" in grep_r.content
    assert glob_r.content == "acme-api/src/other.py\nacme-api/src/retry.py"
    assert kb_r.content == "Retries: five attempts."
    assert not any(r.is_error for r in turn.results)
    assert [(c.tool, c.allowed) for c in result.tool_calls] == [
        ("Read", True),
        ("Grep", True),
        ("Glob", True),
        ("kb_search", True),
    ]


def test_last_turn_note(snap: Path) -> None:
    result, p = run(
        snap,
        FakeTurn(calls=(read(),)),
        FakeTurn(calls=(read(),)),
        FakeTurn(calls=(answer(),)),
        lim=limits(max_turns=3),
    )
    assert result.terminal == "completed"
    assert results(p.converse_requests[1]).note is None
    assert results(p.converse_requests[2]).note == LAST_TURN
    # On a nudge, the note follows it after a blank line.
    result, p = run(
        snap, FakeTurn(text="hmm"), FakeTurn(calls=(answer(),)), lim=limits(max_turns=2)
    )
    assert p.converse_requests[1].turns[-1] == UserTurn(f"{NUDGE}\n\n{LAST_TURN}")
    assert result.terminal == "completed"


def test_stop_label_ignored_calls_decide(snap: Path) -> None:
    result, p = run(
        snap,
        FakeTurn(calls=(read(),), stop="end_turn"),  # calls, labelled as a finished turn
        FakeTurn(stop="tool_use"),  # no calls, labelled as tool use
        FakeTurn(calls=(answer(),), stop="max_tokens"),
    )
    assert result.terminal == "completed"
    assert "MAX_RETRIES = 3" in results(p.converse_requests[1]).results[0].content
    assert p.converse_requests[2].turns[-1] == UserTurn(NUDGE)


def test_duplicate_and_empty_call_ids(snap: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[str, str, str | None]] = []

    class Spy(ToolGuard):
        def pre(
            self, tool: str, tool_input: Mapping[str, object], tool_use_id: str | None = None
        ) -> GuardDecision:
            seen.append(("pre", tool, tool_use_id))
            return super().pre(tool, tool_input, tool_use_id)

        def post(
            self,
            tool: str,
            output: str,
            redactor: Redactor,
            tool_use_id: str | None = None,
            *,
            failed: bool = False,
        ) -> str:
            seen.append(("post", tool, tool_use_id))
            return super().post(tool, output, redactor, tool_use_id, failed=failed)

    monkeypatch.setattr(loop_module, "ToolGuard", Spy)
    calls = (
        read("acme-api/src/retry.py", id="dup"),
        read("acme-api/src/other.py", id="dup"),
        FakeCall("kb_search", {"query": "retries"}, id=""),
    )
    result, p = run(snap, FakeTurn(calls=calls), FakeTurn(calls=(answer(),)))
    assert result.terminal == "completed"
    turn = results(p.converse_requests[1])
    assert [r.call_id for r in turn.results] == ["dup", "dup", ""]
    assert "MAX_RETRIES" in turn.results[0].content
    assert "def other" in turn.results[1].content
    assert turn.results[2].content == "Retries: five attempts."
    assert seen == [
        ("pre", "Read", "t1-c0"),
        ("post", "Read", "t1-c0"),
        ("pre", "Read", "t1-c1"),
        ("post", "Read", "t1-c1"),
        ("pre", "kb_search", "t1-c2"),
        ("post", "kb_search", "t1-c2"),
    ]
    assert [c.result_chars for c in result.tool_calls] == [
        len(turn.results[0].content),
        len(turn.results[1].content),
        len(turn.results[2].content),
    ]


def test_unknown_and_prefixed_tool_names_denied(snap: Path) -> None:
    tools = Tools()
    calls = (
        FakeCall("Bash", {"command": "ls"}),
        FakeCall("mcp__firstline__kb_search", {"query": "retries"}),
        FakeCall("edit_file", {"path": "a.py", "old_text": "a", "new_text": "b"}),
    )
    result, p = run(snap, FakeTurn(calls=calls), FakeTurn(calls=(answer(),)), tools=tools)
    turn = results(p.converse_requests[1])
    assert [(r.content, r.is_error) for r in turn.results] == [
        ("tool 'Bash' is not allowed", True),
        ("tool 'mcp__firstline__kb_search' is not allowed", True),
        ("tool 'edit_file' is not allowed", True),
    ]
    assert [c.allowed for c in result.tool_calls] == [False, False, False]
    assert tools.calls == []


def test_unparsable_arguments_denied_by_guard(snap: Path) -> None:
    result, p = run(
        snap, FakeTurn(calls=(FakeCall("Read", invalid_json=True),)), FakeTurn(calls=(answer(),))
    )
    [res] = results(p.converse_requests[1]).results
    assert (res.content, res.is_error) == ("tool input must be an object", True)
    assert result.tool_calls[0].allowed is False


def test_guard_abort_skips_rest_of_turn(snap: Path) -> None:
    # Setup and turn 1 pass; the guard's own check on the first tool call says stop.
    tools = Tools()
    result, p = run(
        snap,
        FakeTurn(calls=(FakeCall("kb_search", {"query": "retries"}), read())),
        FakeTurn(calls=(answer(),)),
        tools=tools,
        checkpoint=checks_until(3),
    )
    assert result.terminal == "aborted"
    assert len(p.converse_requests) == 1
    assert tools.calls == []
    [record] = result.tool_calls
    assert record.tool == "kb_search" and not record.allowed


def test_tool_error_message_through_guard(snap: Path) -> None:
    class Failing(Tools):
        def similar_tickets(self) -> str:
            raise ToolError("similar tickets are unavailable")

    result, p = run(
        snap,
        FakeTurn(calls=(FakeCall("similar_tickets", {}),)),
        FakeTurn(calls=(answer(),)),
        tools=Failing(),
    )
    [res] = results(p.converse_requests[1]).results
    assert (res.content, res.is_error) == ("similar tickets are unavailable", True)
    assert result.tool_calls[0].allowed


def test_refused_or_failed_tools_recorded_with_a_fixed_reason(snap: Path) -> None:
    """A tool's refusal (`ToolError`) or failure is recorded as allowed by the guard but with
    the fixed failure reason, never the tool's message: the audit must not read as a read
    that returned content. An inline and a watched tool alike."""
    refusal = f"path is outside the working tree: {SECRET}"

    def refuses(args: Mapping[str, object]) -> str:
        raise ToolError(refusal)

    def crashes(args: Mapping[str, object]) -> str:
        raise RuntimeError(f"boom {SECRET}")

    files = FileTools(snap, max_chars=10_000)
    tool_specs = investigate_tool_specs(["acme-api"], [])
    inline: dict[str, ToolRunner] = {"Read": refuses, "Grep": files.grep, "Glob": crashes}
    inline.update({s.name: (lambda args: "x") for s in tool_specs if s.name != "kb_search"})
    p = provider(
        FakeTurn(
            calls=(
                read("acme-api/.env"),
                FakeCall("Glob", {"pattern": "*.py"}),
                FakeCall("kb_search", {"query": "retries"}),
                FakeCall("similar_tickets", {}),
            )
        ),
        FakeTurn(calls=(answer(),)),
    )
    result = direct(snap, p, inline=inline, watched={"kb_search": refuses})
    assert result.terminal == "completed"
    shown = results(p.converse_requests[1]).results
    assert [r.is_error for r in shown] == [True, True, True, False]
    assert shown[0].content.startswith("path is outside the working tree")
    assert shown[1].content == "tool failed (RuntimeError)"
    assert [(c.tool, c.allowed, c.reason) for c in result.tool_calls] == [
        ("Read", True, FAILED_REASON),
        ("Glob", True, FAILED_REASON),
        ("kb_search", True, FAILED_REASON),
        ("similar_tickets", True, None),
    ]
    stored = repr(result.tool_calls)
    assert SECRET not in stored and "outside the working tree" not in stored


def test_one_line_file_read_end_to_end(snap: Path) -> None:
    """A minified file (one 50,000-character line) reaches the model cut, with the cut
    marker, at any result cap: never withheld or dropped whole by the guard."""
    dist = snap / "acme-api" / "dist"
    dist.mkdir()
    (dist / "app.min.js").write_text("a" * 50_000)
    for cap in (20_000, 1_000):
        result, p = run(
            snap,
            FakeTurn(calls=(read("acme-api/dist/app.min.js"),)),
            FakeTurn(calls=(answer(),)),
            lim=limits(max_tool_result_chars=cap),
        )
        [res] = results(p.converse_requests[1]).results
        assert "[line cut]" in res.content and "a" * 500 in res.content, cap
        assert TRUNCATED_MARKER not in res.content and res.content != WITHHELD_MARKER, cap
        assert len(res.content) <= cap
        assert result.terminal == "completed"


# --- transcript and stop ---------------------------------------------------------------------


def test_transcript_append_only(snap: Path) -> None:
    result, p = run(
        snap,
        FakeTurn(calls=(read(),)),
        FakeTurn(text="thinking"),
        FakeTurn(error="retryable_unbilled"),
        FakeTurn(calls=(FakeCall("Glob", {"pattern": "*.py"}), FakeCall(ANSWER_TOOL, {}))),
        FakeTurn(calls=(answer(),)),
    )
    assert result.terminal == "completed"
    reqs = p.converse_requests
    assert len(reqs) == 5
    for prev, cur in zip(reqs, reqs[1:], strict=False):
        assert cur.turns[: len(prev.turns)] == prev.turns
    assert reqs[3].turns == reqs[2].turns  # a retry resends the same conversation
    assistant = [t for t in reqs[-1].turns if isinstance(t, AssistantTurn)]
    assert [t.state for t in assistant] == [("fake", 0), ("fake", 1), ("fake", 3)]


def test_first_message_that_cannot_be_built_ends_before_any_call(
    snap: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The run ends in error, not started, with the exception's type only: its message may
    hold ticket text."""

    def broken(req: object) -> str:
        raise ValueError("ticket text: ops@acme.example")

    monkeypatch.setattr(agent_module, "user_message", broken)
    p = provider(FakeTurn(calls=(answer(),)))
    result = agent(p).investigate(request(snap))
    assert (result.terminal, result.started) == ("error", False)
    assert result.error == "the first message could not be built (ValueError)"
    assert p.converse_requests == [] and not result.spend and result.finding is None


def test_abandoned_model_call_at_kill_switch(snap: Path) -> None:
    release = threading.Event()
    log: list[object] = []
    p = provider(FakeTurn(calls=(answer(),), block=release))
    started = time.monotonic()
    try:
        result = agent(p, interval=0.05).investigate(request(snap, checkpoint=checks_until(3, log)))
        elapsed = time.monotonic() - started
    finally:
        release.set()
    assert result.terminal == "aborted"
    assert log == ["check", "check", "check"]  # setup, the turn, one tick of the call
    # The call is released only after the run returns, so a run that waited for it would hang;
    # this bound only catches a slow abandon (ticks are 0.05 s), with room for a busy machine.
    assert elapsed < 10.0
    [entry] = result.spend
    assert entry.estimated and entry.output_tokens == p.converse_requests[0].max_tokens
    assert result.started and result.turns == 0 and result.finding is None


# --- result ----------------------------------------------------------------------------------


def test_result_fields(snap: Path) -> None:
    result, _ = run(snap, FakeTurn(calls=(read(),)), FakeTurn(calls=(answer(),)))
    assert result.spend_complete is True
    assert result.sandbox_active is None
    assert result.sdk_cost_usd is None
    assert result.turns == 2
    assert result.started is True and result.retryable is False
    assert result.spend == [ModelSpend(model=MODEL, input_tokens=200, output_tokens=100)]
    assert result.tool_calls == [
        ToolCallRecord(
            tool="Read",
            arg_shape={"file_path": "acme-api/src/retry.py"},
            result_chars=len("     1\tMAX_RETRIES = 3\n     2\tDELAY = 5"),
            allowed=True,
            reason=None,
        )
    ]


# --- run_loop directly: tool wiring, usage reports, watched tools ---------------------------


def direct(
    snap: Path,
    p: FakeProvider,
    *,
    inline: Mapping[str, ToolRunner] | None = None,
    watched: Mapping[str, ToolRunner] | None = None,
    specs: list[Any] | None = None,
    checkpoint: Callable[[], bool] = lambda: True,
    tools: Tools | None = None,
) -> AgentResult:
    """`run_loop` on the investigate profile, with the standard tools unless overridden."""
    files = FileTools(snap, max_chars=10_000)
    agent_tools = tools if tools is not None else Tools()
    tool_specs = investigate_tool_specs(["acme-api"], [])

    def runner(name: str) -> ToolRunner:
        return lambda args: run_investigate_tool(agent_tools, name, args)

    standard: dict[str, ToolRunner] = {
        "Read": files.read,
        "Grep": files.grep,
        "Glob": files.glob,
        **{spec.name: runner(spec.name) for spec in tool_specs},
    }
    return run_loop(
        provider=p,
        pricing=PRICING,
        profile=LOCAL_INVESTIGATE,
        root=snap,
        first_message="Investigate the ticket.",
        specs=specs if specs is not None else [*FILE_TOOL_SPECS, *tool_specs, answer_spec(Finding)],
        inline=inline if inline is not None else standard,
        watched=watched if watched is not None else {},
        limits=limits(),
        redactor=Redactor(CASE, KEY),
        checkpoint=checkpoint,
        case_key=CASE,
        clock=Clock(),
        sleep=lambda seconds: None,
        watch_interval_s=0.01,
        system_prompt=PROMPT,
    )


def test_started_false_when_tools_do_not_match_profile(snap: Path) -> None:
    files = FileTools(snap, max_chars=10_000)
    tool_specs = investigate_tool_specs(["acme-api"], [])
    full = {"Read": files.read, "Grep": files.grep, "Glob": files.glob}
    full.update({spec.name: (lambda args: "ok") for spec in tool_specs})
    without_kb = {k: v for k, v in full.items() if k != "kb_search"}
    cases = [
        {"specs": [*FILE_TOOL_SPECS, *tool_specs]},  # no answer tool
        {"specs": [*FILE_TOOL_SPECS, *tool_specs, answer_spec(FixSpec)]},  # the wrong answer
        {"specs": [*FILE_TOOL_SPECS, *tool_specs, answer_spec(Finding), answer_spec(Finding)]},
        {"inline": without_kb},  # offered but never run
        {"inline": full, "watched": {"kb_search": full["kb_search"]}},  # run two ways
        {"inline": {**full, "Bash": lambda args: "ok"}},  # run but not in the allowlist
    ]
    for case in cases:
        p = provider(FakeTurn(calls=(answer(),)))
        result = direct(snap, p, **case)
        assert result.started is False and result.terminal == "error", case
        assert result.error == "the tools do not match the investigate profile", case
        assert p.converse_requests == [], case


def test_usage_missing_charged_at_estimate(snap: Path) -> None:
    class NoUsageFirst(FakeProvider):
        def converse(self, req: ConverseRequest) -> ConverseResponse:
            resp = super().converse(req)
            if len(self.converse_requests) == 1:
                return ConverseResponse(resp.turn, (), resp.stop, usage_missing=True)
            return resp

    p = NoUsageFirst(
        {}, turns={("investigate", CASE): [FakeTurn(calls=(read(),)), FakeTurn(calls=(answer(),))]}
    )
    result = agent(p).investigate(request(snap))
    assert result.terminal == "completed" and result.turns == 2
    estimated, reported = result.spend
    assert estimated.estimated and estimated.output_tokens == p.converse_requests[0].max_tokens
    assert (reported.estimated, reported.input_tokens, reported.output_tokens) == (False, 100, 50)


def test_watched_tool_runs_on_a_worker_and_is_waited_out_at_stop(snap: Path) -> None:
    # A quick watched tool: its answer comes back through the guard like any other.
    threads: list[str] = []

    def quick(args: Mapping[str, object]) -> str:
        threads.append(threading.current_thread().name)
        return f"kb answer for {SECRET}"

    p = provider(
        FakeTurn(calls=(FakeCall("kb_search", {"query": "retries"}),)),
        FakeTurn(calls=(answer(),)),
    )
    files = FileTools(snap, max_chars=10_000)
    tool_specs = investigate_tool_specs(["acme-api"], [])
    inline: dict[str, ToolRunner] = {"Read": files.read, "Grep": files.grep, "Glob": files.glob}
    inline.update({s.name: (lambda args: "x") for s in tool_specs if s.name != "kb_search"})
    result = direct(snap, p, inline=inline, watched={"kb_search": quick})
    assert result.terminal == "completed"
    assert threads and threads[0] != threading.current_thread().name
    [res] = results(p.converse_requests[1]).results
    assert SECRET not in res.content and "<SECRET_" in res.content  # redacted on post

    # At stop it is waited out: the run ends aborted only after the tool returned, and no
    # further model call is made.
    stop_event = threading.Event()
    finished = threading.Event()

    def slow(args: Mapping[str, object]) -> str:
        stop_event.wait(5)
        finished.set()
        return "stopped early"

    count = 0

    def checkpoint() -> bool:
        nonlocal count
        count += 1
        if count >= 4:  # setup, the turn, the guard's check, then the tool's first tick
            stop_event.set()  # as the job's checkpoint sets the build tools' stop event
            return False
        return True

    p = provider(
        FakeTurn(calls=(FakeCall("kb_search", {"query": "retries"}), read())),
        FakeTurn(calls=(answer(),)),
    )
    result = direct(snap, p, inline=inline, watched={"kb_search": slow}, checkpoint=checkpoint)
    assert finished.is_set()
    assert result.terminal == "aborted"
    assert result.error == "run stopped (lease lost or kill switch on)"
    assert len(p.converse_requests) == 1
    [record] = result.tool_calls  # the Read after it never ran
    assert record.tool == "kb_search" and record.result_chars == len("stopped early")
    assert count == 4  # no checkpoint once it said stop
