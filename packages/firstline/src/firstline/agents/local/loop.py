"""Firstline's own agent loop: one loop for every provider and every profile.

`run_loop` holds a conversation with a `ToolProvider` until the model answers through the
`StructuredOutput` tool, or a cap, a check or an error ends the run. Every step runs in
Firstline's code, in this order.

Before the first call (any failure ends the run with `started=False`; no model request was
made): check the limits; check that the lane model is priced (`SpendMeter`); build the
`ToolGuard` over the root with the profile's tool table (the tools offered, run and guarded
must be the same set); load the prompt; redact the first message once more (a no-op on
redacted text; a `RedactionError` stops the run); run the checkpoint.

Each turn:
1. Stop when the wall-clock limit leaves under MIN_WALL_LEFT_S (`aborted`) or the turn count
   has reached `max_turns` (`max_turns`).
2. Run the checkpoint (lease and kill switch); stop when it says so or fails (`aborted`).
3. The soft budget check (`max_budget`), then the hard one: `max_tokens` is the most output
   whose worst case keeps spend within the hard cap, at most TURN_MAX_TOKENS; under
   MIN_OUTPUT_TOKENS the run stops (`max_budget`). The hard cap is `max_spend_usd`, or
   `max_budget_usd` when that is None.
4. Call `converse` on a worker thread, with a timeout of CALL_TIMEOUT_S or the wall-clock time
   left, whichever is less. The loop thread waits in `watch_interval_s` ticks and runs the
   checkpoint each tick; when it says stop, or the wall-clock limit passes, the call is
   abandoned (its thread finishes on its own, its answer is dropped), charged at its
   estimate, and the run ends `aborted`. An `LLMRetryable` is retried after each of
   RETRY_DELAYS_S (never past the wall-clock limit; the waits are cut into ticks with the
   checkpoint between them), and steps 1 to 3 run again before every attempt. When every
   attempt fails: if no call of the run was billed, the run reports `started=False` and
   `retryable=True`; otherwise it ends `error`. `LLMRejected`, `LLMRefusal` and any other
   exception end the run `error` (the last by its type name only).
5. Add the call's usage to the spend. A call that may have been billed but reported no usage
   (an abandoned call, a maybe-billed `LLMRetryable`, a refusal without usage, an unexpected
   exception, a response with `usage_missing`) is charged at its estimate; `LLMRejected` and
   an unbilled `LLMRetryable` are not charged. A model with no price ends the run `error`
   ("unpriced model"), with its usage kept.
6. Handle the turn. The presence of calls decides, never the stop label:
   - A `StructuredOutput` call: its arguments are validated against the profile's answer
     model. A valid answer ends the run `completed`, and the turn's other calls are not run.
     Otherwise every call in the turn gets an error result (the answer's names the failing
     fields as `loc:type` pairs, never values), and the third invalid answer ends the run
     `no_output`. It is not a tool call: the guard never sees it.
   - Other calls run one at a time, in order. Each goes through `guard.pre` with a
     loop-assigned id (`t<turn>-c<index>`; the provider's ids may repeat or be empty and are
     only echoed back in the results). A denied call gets the guard's reason. An allowed call
     runs (an inline tool on the loop thread, a watched tool on a worker thread, waited out
     at stop), and its answer, its `ToolError` message or "tool failed (TypeName)" goes
     through `guard.post` (capped and redacted). When the guard aborts (its checkpoint said
     stop) the turn's remaining calls are not run and the run ends `aborted`. All results go
     back in one `ToolResultsTurn`, in call order.
   - No calls: the nudge (NUDGE) is sent once as a user turn; the next turn without a call
     ends the run `no_output`. Model text is never used as an answer.
7. When one turn is left, the next user-side turn carries LAST_TURN: as the results turn's
   note, or after the nudge's text following a blank line.

The transcript is append-only: each request's turns extend the previous request's, and the
assistant turns go back exactly as the provider returned them (their opaque state is never
read). Every tool result the model sees is `guard.post` output, a guard denial reason, an
answer-validation error from `schema_error_summary`, or a fixed string from this module.
Errors on the result are fixed text: model text, tool output and vendor error text never
reach them.

Threads: the redactor and the guard are used only on the loop thread. While a worker runs,
the loop thread only waits and runs the checkpoint.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Literal, cast, get_args

from pydantic import BaseModel

from firstline import prompts
from firstline.agents.guard import ALLOWED_BUILTINS, ToolGuard, ToolProfile
from firstline.agents.local.spend import SpendMeter, worst_case_input
from firstline.clock import utcnow
from firstline.llm.converse import (
    ConverseEffort,
    ConverseRequest,
    ConverseResponse,
    ModelUsage,
    ToolCall,
    ToolProvider,
    ToolResult,
    ToolResultsTurn,
    ToolSpec,
    Turn,
    UserTurn,
)
from firstline.llm.pricing import Pricing
from firstline.llm.types import (
    LLMRefusal,
    LLMRejected,
    LLMRetryable,
    UnknownModelError,
    schema_error_summary,
)
from firstline.ports.agent import AgentLimits, AgentRunInfo, ToolError
from firstline.safety.redact import Redactor

__all__ = [
    "ANSWER_TOOL",
    "CALL_TIMEOUT_S",
    "LAST_TURN",
    "MAX_ANSWER_ATTEMPTS",
    "MIN_WALL_LEFT_S",
    "NOT_RUN",
    "NUDGE",
    "RETRY_DELAYS_S",
    "WATCH_INTERVAL_S",
    "LoopProfile",
    "ToolRunner",
    "answer_spec",
    "run_loop",
]

CALL_TIMEOUT_S = 600
MIN_WALL_LEFT_S = 30
RETRY_DELAYS_S: tuple[int, ...] = (5, 20, 60)
WATCH_INTERVAL_S = 30
MAX_ANSWER_ATTEMPTS = 3
ANSWER_TOOL = "StructuredOutput"

# Fixed strings the model sees.
NUDGE = "Call StructuredOutput with your answer now."
LAST_TURN = "This is your last turn: call StructuredOutput with your answer now."
NOT_RUN = "not run: the answer in this turn was invalid"
_ANSWER_UNPARSED = (
    "invalid answer: the arguments are not valid JSON. "
    "Call StructuredOutput again with a corrected answer."
)
_NO_TOOL = "tool is not available"
_MAX_SUMMARY_CHARS = 1000

# Fixed errors on the result.
_STOPPED = "run stopped (lease lost or kill switch on)"
_WALL = "wall-clock limit reached"
_TURN_LIMIT = "turn limit reached"
_BUDGET = "budget limit reached"
_NO_ANSWER = "no answer after the nudge"
_INVALID_ANSWERS = f"no valid answer after {MAX_ANSWER_ATTEMPTS} attempts"
_REFUSED = "the model refused to answer"
_UNPRICED = "unpriced model"
_UNAVAILABLE = "provider unavailable (retries used up)"

Terminal = Literal["completed", "max_turns", "max_budget", "no_output", "aborted", "error"]
ToolRunner = Callable[[Mapping[str, object]], str]


@dataclass(frozen=True)
class LoopProfile[R: AgentRunInfo]:
    """What one kind of run sets: its `PROMPT_TAGS` key and locked prompt, the answer model
    (`StructuredOutput`'s schema), the result type and the field carrying the answer, and the
    guard's tool table."""

    key: str
    prompt_tag: str
    answer: type[BaseModel]
    result: type[R]
    field: str
    guard: ToolProfile


def answer_spec(answer: type[BaseModel]) -> ToolSpec:
    """The `StructuredOutput` tool: its schema is the answer model."""
    return ToolSpec(
        ANSWER_TOOL,
        "Give your final answer. Call this once, when you are done, with the whole answer.",
        input_model=answer,
    )


def run_loop[R: AgentRunInfo](
    *,
    provider: ToolProvider,
    pricing: Pricing,
    profile: LoopProfile[R],
    root: Path,
    first_message: str,
    specs: Sequence[ToolSpec],
    inline: Mapping[str, ToolRunner],
    watched: Mapping[str, ToolRunner],
    limits: AgentLimits,
    redactor: Redactor,
    checkpoint: Callable[[], bool],
    case_key: str,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
    watch_interval_s: float,
    system_prompt: str | None = None,
    guard_clock: Callable[[], datetime] = utcnow,
) -> R:
    """One run of `profile` (see the module docstring). `specs` are the tools offered (the
    profile's, plus `answer_spec(profile.answer)`); `inline` and `watched` run them by name.
    `system_prompt` replaces the locked prompt (tests); `guard_clock` is the guard's clock."""

    def not_started(terminal: Terminal, error: str) -> R:
        return profile.result(terminal=terminal, error=error, started=False, spend_complete=True)

    problem = _limits_problem(limits)
    if problem is not None:
        return not_started("error", problem)
    deadline = clock() + limits.max_wall_seconds
    hard = limits.max_spend_usd if limits.max_spend_usd is not None else limits.max_budget_usd
    try:
        meter = SpendMeter(pricing, limits.model, soft_cap=limits.max_budget_usd, hard_cap=hard)
    except UnknownModelError:
        return not_started("error", "the lane model has no price")
    try:
        guard = ToolGuard(root, limits, checkpoint, guard_clock, profile=profile.guard)
    except ValueError:
        return not_started("error", "the run's root is missing or not a directory")
    if not _tools_match(profile, specs, inline, watched):
        return not_started("error", f"the tools do not match the {profile.key} profile")
    try:
        system = (
            system_prompt if system_prompt is not None else prompts.load(profile.prompt_tag).text
        )
    except Exception as exc:
        return not_started(
            "error", f"prompt {profile.prompt_tag} unavailable ({type(exc).__name__})"
        )
    try:
        message = redactor.redact(first_message)
    except Exception as exc:
        return not_started(
            "error", f"the first message could not be redacted ({type(exc).__name__})"
        )
    if not _keep_going(checkpoint):
        return not_started("aborted", _STOPPED)
    return _Run(
        provider=provider,
        profile=profile,
        guard=guard,
        meter=meter,
        system=system,
        message=message,
        specs=tuple(specs),
        inline=inline,
        watched=watched,
        limits=limits,
        redactor=redactor,
        checkpoint=checkpoint,
        case_key=case_key,
        clock=clock,
        sleep=sleep,
        interval=watch_interval_s,
        deadline=deadline,
    ).run()


# --- setup checks ----------------------------------------------------------------------------


def _limits_problem(limits: AgentLimits) -> str | None:
    if limits.effort not in get_args(ConverseEffort):
        return "invalid limits: unknown effort"
    if limits.max_turns < 1:
        return "invalid limits: max_turns must be at least 1"
    if limits.max_tool_calls < 0:
        return "invalid limits: max_tool_calls must not be negative"
    if not _positive(limits.max_budget_usd):
        return "invalid limits: max_budget_usd must be a positive number"
    if limits.max_spend_usd is not None and not _positive(limits.max_spend_usd):
        return "invalid limits: max_spend_usd must be a positive number"
    if limits.max_wall_seconds < 1:
        return "invalid limits: max_wall_seconds must be at least 1"
    if limits.max_tool_result_chars < 1:
        return "invalid limits: max_tool_result_chars must be at least 1"
    return None


def _positive(value: Decimal) -> bool:
    return value.is_finite() and value > 0


def _tools_match(
    profile: LoopProfile[AgentRunInfo],
    specs: Sequence[ToolSpec],
    inline: Mapping[str, ToolRunner],
    watched: Mapping[str, ToolRunner],
) -> bool:
    """The tools offered, the tools run and the guard's allowlist are the same set, and the
    answer tool carries the profile's answer model."""
    allowed = ALLOWED_BUILTINS | frozenset(profile.guard.mcp_args)
    names = [spec.name for spec in specs]
    answers = [spec for spec in specs if spec.name == ANSWER_TOOL]
    return (
        len(names) == len(set(names))
        and frozenset(names) == allowed | {ANSWER_TOOL}
        and answers[0].input_model is profile.answer
        and not frozenset(inline) & frozenset(watched)
        and frozenset(inline) | frozenset(watched) == allowed
    )


def _keep_going(checkpoint: Callable[[], bool]) -> bool:
    """The checkpoint's answer; any failure reads as stop."""
    try:
        return bool(checkpoint())
    except Exception:
        return False


# --- the run ---------------------------------------------------------------------------------


class _End(Exception):
    """Ends the run with `terminal` (raised from anywhere in a turn)."""

    def __init__(
        self,
        terminal: Terminal,
        error: str | None,
        *,
        answer: BaseModel | None = None,
        retryable: bool = False,
    ) -> None:
        super().__init__(terminal)
        self.terminal: Terminal = terminal
        self.error = error
        self.answer = answer
        self.retryable = retryable


class _Abandoned(Exception):
    """A watched model call was left running: the checkpoint said stop or time ran out."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _Box[T]:
    """What a worker thread returned or raised."""

    def __init__(self) -> None:
        self.value: T | None = None
        self.error: BaseException | None = None


def _start[T](work: Callable[[], T]) -> tuple[threading.Event, _Box[T]]:
    """Run `work` on a daemon thread; the event is set when it returns or raises."""
    done = threading.Event()
    box = _Box[T]()

    def target() -> None:
        try:
            box.value = work()
        except BaseException as exc:  # handed to the loop thread
            box.error = exc
        finally:
            done.set()

    threading.Thread(target=target, name="firstline-agent-step", daemon=True).start()
    return done, box


class _Run[R: AgentRunInfo]:
    def __init__(
        self,
        *,
        provider: ToolProvider,
        profile: LoopProfile[R],
        guard: ToolGuard,
        meter: SpendMeter,
        system: str,
        message: str,
        specs: tuple[ToolSpec, ...],
        inline: Mapping[str, ToolRunner],
        watched: Mapping[str, ToolRunner],
        limits: AgentLimits,
        redactor: Redactor,
        checkpoint: Callable[[], bool],
        case_key: str,
        clock: Callable[[], float],
        sleep: Callable[[float], None],
        interval: float,
        deadline: float,
    ) -> None:
        self._provider = provider
        self._profile = profile
        self._guard = guard
        self._meter = meter
        self._system = system
        self._message = message
        self._specs = specs
        self._inline = inline
        self._watched = watched
        self._limits = limits
        self._redactor = redactor
        self._checkpoint = checkpoint
        self._case_key = case_key
        self._clock = clock
        self._sleep = sleep
        self._interval = interval
        self._deadline = deadline
        self._transcript: list[Turn] = [UserTurn(message)]
        self._base = 0  # worst-case input tokens of the conversation as last reported
        self._added: list[str] = []  # text added since then
        self._turns = 0  # successful model calls
        self._attempted = False  # a model request was made
        self._nudged = False
        self._invalid_answers = 0

    def run(self) -> R:
        try:
            # The first call counts the system prompt, the tool schemas and the first message.
            self._base = worst_case_input(
                0, [self._system, *(_spec_text(s) for s in self._specs), self._message]
            )
            while True:
                self._turn()
        except _End as end:
            return self._result(end)
        except Exception as exc:
            return self._result(_End("error", f"agent loop failed ({type(exc).__name__})"))

    def _result(self, end: _End) -> R:
        result = self._profile.result(
            terminal=end.terminal,
            spend=self._meter.spend(),
            spend_complete=True,
            turns=self._turns,
            tool_calls=list(self._guard.records),
            error=end.error,
            sandbox_active=None,
            started=self._attempted and not end.retryable,
            retryable=end.retryable,
        )
        if end.answer is not None:
            # Set after validation: the answer is already an instance of the field's model.
            result = result.model_copy(update={self._profile.field: end.answer})
        return result

    # --- one turn ----------------------------------------------------------------------------

    def _turn(self) -> None:
        response, worst, max_tokens = self._call()
        self._turns += 1
        self._transcript.append(response.turn)
        self._account(response, worst, max_tokens)
        calls = response.turn.tool_calls
        if not calls:
            if self._nudged:
                raise _End("no_output", _NO_ANSWER)
            self._nudged = True
            self._user_turn(NUDGE)
        elif any(call.name == ANSWER_TOOL for call in calls):
            self._answer(calls)
        else:
            self._results_turn([self._tool(index, call) for index, call in enumerate(calls)])

    def _checks(self) -> None:
        """Steps 1 to 3 short of max_tokens, run before every attempt."""
        if self._wall_left() < MIN_WALL_LEFT_S:
            raise _End("aborted", _WALL)
        if self._turns >= self._limits.max_turns:
            raise _End("max_turns", _TURN_LIMIT)
        if not _keep_going(self._checkpoint):
            raise _End("aborted", _STOPPED)
        if self._meter.soft_stop():
            raise _End("max_budget", _BUDGET)

    def _call(self) -> tuple[ConverseResponse, int, int]:
        """The model call with its retries: the response, its worst-case input and its
        max_tokens."""
        for attempt in range(len(RETRY_DELAYS_S) + 1):
            if attempt:
                self._wait(RETRY_DELAYS_S[attempt - 1])
            self._checks()
            worst = worst_case_input(self._base, self._added)
            max_tokens = self._meter.max_tokens_for(worst)
            if max_tokens == 0:
                raise _End("max_budget", _BUDGET)
            request = ConverseRequest(
                model=self._limits.model,
                system=self._system,
                turns=tuple(self._transcript),
                tools=self._specs,
                max_tokens=max_tokens,
                effort=self._limits.effort,
                timeout_s=min(CALL_TIMEOUT_S, self._wall_left()),
                prompt_tag=self._profile.prompt_tag,
                case_key=self._case_key,
            )
            self._attempted = True
            try:
                return self._watched_call(request), worst, max_tokens
            except _Abandoned as abandoned:
                self._meter.charge_estimate(worst, max_tokens)
                raise _End("aborted", abandoned.reason) from None
            except LLMRetryable as exc:
                if exc.maybe_billed:
                    self._meter.charge_estimate(worst, max_tokens)
            except LLMRejected as exc:
                raise _End("error", f"the provider rejected the request ({exc.status:d})") from None
            except LLMRefusal as exc:
                self._charge_refusal(exc, worst, max_tokens)
                raise _End("error", _REFUSED) from None
            except Exception as exc:
                self._meter.charge_estimate(worst, max_tokens)
                raise _End("error", f"model call failed ({type(exc).__name__})") from None
        # Every attempt failed retryably: with nothing billed, the provider never got the run
        # going, and the job may try again later.
        raise _End("error", _UNAVAILABLE, retryable=not self._meter.spend())

    def _wait(self, delay: float) -> None:
        """The wait before a retry, in ticks with the checkpoint between them. A wait that
        would leave too little time for the call is not started."""
        if self._clock() + delay > self._deadline - MIN_WALL_LEFT_S:
            raise _End("aborted", _WALL)
        left = delay
        while True:
            step = min(left, self._interval)
            self._sleep(step)
            left -= step
            if left <= 0:
                return
            if not _keep_going(self._checkpoint):
                raise _End("aborted", _STOPPED)

    def _watched_call(self, request: ConverseRequest) -> ConverseResponse:
        done, box = _start(lambda: self._provider.converse(request))
        while not done.wait(self._interval):
            if not _keep_going(self._checkpoint):
                raise _Abandoned(_STOPPED)
            if self._clock() >= self._deadline:
                raise _Abandoned(_WALL)
        if box.error is not None:
            raise box.error
        return cast(ConverseResponse, box.value)

    def _account(self, response: ConverseResponse, worst: int, max_tokens: int) -> None:
        """Step 5, and the base of the next call's worst case."""
        if response.usage_missing or not response.usage:
            self._meter.charge_estimate(worst, max_tokens)
            self._base = worst + max_tokens
        else:
            self._record(response.usage)
            self._base = sum(
                u.usage.input_tokens
                + u.usage.cache_read_tokens
                + u.usage.cache_write_tokens
                + u.usage.output_tokens
                for u in response.usage
            )
        self._added = []

    def _record(self, usage: Sequence[ModelUsage]) -> None:
        try:
            self._meter.record(usage)
        except UnknownModelError:
            raise _End("error", _UNPRICED) from None

    def _charge_refusal(self, exc: LLMRefusal, worst: int, max_tokens: int) -> None:
        if exc.model_usage:
            self._record(exc.model_usage)
        elif exc.usage is not None:
            self._record((ModelUsage(self._limits.model, exc.usage),))
        else:
            self._meter.charge_estimate(worst, max_tokens)

    # --- the answer --------------------------------------------------------------------------

    def _answer(self, calls: Sequence[ToolCall]) -> None:
        errors: dict[int, str] = {}
        for index, call in enumerate(calls):
            if call.name != ANSWER_TOOL:
                continue
            if call.error is not None or call.arguments is None:
                errors[index] = _ANSWER_UNPARSED
                continue
            try:
                answer = self._profile.answer.model_validate(dict(call.arguments))
            except ValueError as exc:  # pydantic's ValidationError included
                errors[index] = _invalid_answer(exc)
                continue
            raise _End("completed", None, answer=answer)
        self._invalid_answers += 1
        if self._invalid_answers >= MAX_ANSWER_ATTEMPTS:
            raise _End("no_output", _INVALID_ANSWERS)
        self._results_turn(
            [
                ToolResult(call.id, call.name, errors.get(index, NOT_RUN), is_error=True)
                for index, call in enumerate(calls)
            ]
        )

    # --- tools -------------------------------------------------------------------------------

    def _tool(self, index: int, call: ToolCall) -> ToolResult:
        call_id = f"t{self._turns}-c{index}"
        # Arguments that did not parse reach the guard as a non-object, which it denies.
        args = call.arguments if call.error is None else None
        decision = self._guard.pre(call.name, cast(Mapping[str, object], args), call_id)
        if self._guard.aborted:
            raise _End("aborted", _STOPPED)
        if not decision.allow:
            return ToolResult(call.id, call.name, decision.reason or "denied", is_error=True)
        allowed = cast(Mapping[str, object], args)  # the guard allows only an object
        stopped: str | None = None
        runner = self._inline.get(call.name)
        if runner is not None:
            output, failed = _run_inline(runner, allowed)
        else:
            runner = self._watched.get(call.name)
            if runner is None:
                output, failed = _NO_TOOL, True
            else:
                output, failed, stopped = self._watched_tool(runner, allowed)
        content = self._guard.post(call.name, output, self._redactor, call_id, failed=failed)
        if stopped is not None:
            raise _End("aborted", stopped)
        return ToolResult(call.id, call.name, content, is_error=failed)

    def _watched_tool(
        self, runner: ToolRunner, args: Mapping[str, object]
    ) -> tuple[str, bool, str | None]:
        """Run a long tool on a worker thread. A stop or the wall-clock limit does not abandon
        it: it is waited out (it stops on its own once its stop event is set).

        The checkpoint runs on every tick until it says stop, even past the wall-clock limit:
        it keeps the lease and is what sets the tools' stop event (the job's wrapper), so a
        tool past the limit is still stopped by a lost lease or the kill switch. Once it has
        said stop, it is not run again. The run ends with the first reason seen."""
        done, box = _start(lambda: runner(args))
        stopped: str | None = None
        checkpoint_stopped = False
        while not done.wait(self._interval):
            if not checkpoint_stopped and not _keep_going(self._checkpoint):
                checkpoint_stopped = True
                stopped = stopped or _STOPPED
            elif stopped is None and self._clock() >= self._deadline:
                stopped = _WALL
        error = box.error
        if error is None:
            return cast(str, box.value), False, stopped
        if isinstance(error, ToolError):
            return str(error), True, stopped
        if isinstance(error, Exception):
            return f"tool failed ({type(error).__name__})", True, stopped
        raise error

    # --- user-side turns ---------------------------------------------------------------------

    def _last_turn_next(self) -> bool:
        return self._turns == self._limits.max_turns - 1

    def _user_turn(self, text: str) -> None:
        if self._last_turn_next():
            text = f"{text}\n\n{LAST_TURN}"
        self._transcript.append(UserTurn(text))
        self._added.append(text)

    def _results_turn(self, results: list[ToolResult]) -> None:
        note = LAST_TURN if self._last_turn_next() else None
        self._transcript.append(ToolResultsTurn(tuple(results), note))
        for result in results:
            self._added.extend((result.call_id, result.name, result.content))
        if note is not None:
            self._added.append(note)

    def _wall_left(self) -> float:
        return self._deadline - self._clock()


def _run_inline(runner: ToolRunner, args: Mapping[str, object]) -> tuple[str, bool]:
    """An inline tool's answer, or its error text: a `ToolError`'s message, or the type name
    of anything else."""
    try:
        return runner(args), False
    except ToolError as exc:
        return str(exc), True
    except Exception as exc:
        return f"tool failed ({type(exc).__name__})", True


def _invalid_answer(exc: ValueError) -> str:
    summary = schema_error_summary(exc)
    if len(summary) > _MAX_SUMMARY_CHARS:
        summary = summary[: _MAX_SUMMARY_CHARS - 3] + "..."
    return f"invalid answer: {summary}. Call StructuredOutput again with a corrected answer."


def _spec_text(spec: ToolSpec) -> str:
    """A tool definition as the text a provider sends: name, description and schema."""
    schema = (
        spec.input_model.model_json_schema()
        if spec.input_model is not None
        else dict(spec.input_schema or {})
    )
    return spec.name + spec.description + json.dumps(schema, ensure_ascii=False, default=str)
