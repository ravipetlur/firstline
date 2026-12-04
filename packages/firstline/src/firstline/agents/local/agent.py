"""`LocalAgent`: the `CodeAgent` that runs Firstline's own loop (`run_loop`) on any provider.

Each method is one run of its profile: the guard's local tool table, the locked prompt, the
answer model and the first message the SDK backend uses too, so the jobs see results of the
same shape from either backend.

- `investigate`: the snapshot root; Read, Grep and Glob (`FileTools`) and the four read-only
  tools of `AgentTools`, all run inline on the loop thread; answer `Finding`.
- `draft_spec`: the same tools over the snapshot root, with the one repo to fix as the only
  repository the tools offer; answer `FixSpec`.
- `build_fix`: the scratch root; Read, Grep and Glob inline, and the four tools of `FixTools`
  (`edit_file`, `create_file`, `run_tests`, `view_diff`) as watched steps: each runs on a
  worker thread, one at a time, while the loop thread runs the checkpoint every
  `watch_interval_s`. At a stop a build tool is waited out, never abandoned: it stops on its
  own once the job's checkpoint wrapper sets its stop event. A build tool returns raw text and
  never touches the redactor; the loop thread redacts its answer in `guard.post` after the
  worker returns. The build agent never sees ticket text: a `BuildRequest` holds none.

`FileTools` answers are bounded by the run's `max_tool_result_chars`, less room for the
guard's truncation marker, so a Read of a file that is one long line (which has no line
break) always fits under the guard's cap and is never dropped whole by `guard.post`.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from firstline.agents.common import (
    PROMPT_TAGS,
    build_user_message,
    fix_tool_specs,
    investigate_tool_specs,
    run_fix_tool,
    run_investigate_tool,
    spec_user_message,
    user_message,
)
from firstline.agents.guard import (
    LOCAL_BUILD_PROFILE,
    LOCAL_INVESTIGATE_PROFILE,
    LOCAL_SPEC_PROFILE,
    TRUNCATED_MARKER,
)
from firstline.agents.local.files import FILE_TOOL_SPECS, FileTools
from firstline.agents.local.loop import (
    WATCH_INTERVAL_S,
    LoopProfile,
    ToolRunner,
    answer_spec,
    run_loop,
)
from firstline.clock import utcnow
from firstline.llm.converse import ToolProvider, ToolSpec
from firstline.llm.pricing import Pricing
from firstline.ports.agent import (
    AgentLimits,
    AgentResult,
    AgentRunInfo,
    AgentTools,
    BuildReport,
    BuildRequest,
    BuildResult,
    CodeAgent,
    Finding,
    FixSpec,
    FixTools,
    InvestigationRequest,
    SpecRequest,
    SpecResult,
)
from firstline.safety.redact import MAX_INPUT, Redactor

__all__ = ["LOCAL_BUILD", "LOCAL_INVESTIGATE", "LOCAL_SPEC", "LocalAgent", "file_result_chars"]

LOCAL_INVESTIGATE = LoopProfile(
    "investigate",
    PROMPT_TAGS["investigate"],
    Finding,
    AgentResult,
    "finding",
    LOCAL_INVESTIGATE_PROFILE,
)
LOCAL_SPEC = LoopProfile(
    "spec", PROMPT_TAGS["spec"], FixSpec, SpecResult, "spec", LOCAL_SPEC_PROFILE
)
LOCAL_BUILD = LoopProfile(
    "build", PROMPT_TAGS["build"], BuildReport, BuildResult, "report", LOCAL_BUILD_PROFILE
)


def file_result_chars(limits: AgentLimits) -> int:
    """The bound on a Read, Grep or Glob answer: the guard's cap, less its truncation marker."""
    cap = min(limits.max_tool_result_chars, MAX_INPUT)
    return max(1, cap - len(TRUNCATED_MARKER))


def _file_runners(root: Path, limits: AgentLimits) -> dict[str, ToolRunner]:
    """Read, Grep and Glob over `root`, run inline on the loop thread."""
    files = FileTools(root, max_chars=file_result_chars(limits))
    return {"Read": files.read, "Grep": files.grep, "Glob": files.glob}


def _investigate_runner(tools: AgentTools, name: str) -> ToolRunner:
    def run(args: Mapping[str, object]) -> str:
        return run_investigate_tool(tools, name, args)

    return run


def _fix_runner(tools: FixTools, name: str) -> ToolRunner:
    """One build tool, for a worker thread: its raw answer (the loop thread redacts it)."""

    def run(args: Mapping[str, object]) -> str:
        return run_fix_tool(tools, name, args)

    return run


class LocalAgent:
    """`CodeAgent` on Firstline's own loop. `provider` is the provider's name.

    `system_prompts`, keyed by `PROMPT_TAGS` keys, replaces the locked prompts' text (tests);
    None loads each profile's locked prompt. `clock` and `sleep` drive the wall-clock limit
    and the retry waits, `watch_interval_s` is the checkpoint cadence while a step runs, and
    `guard_clock` is the guard's own clock.
    """

    backend = "local"

    def __init__(
        self,
        provider: ToolProvider,
        pricing: Pricing,
        *,
        system_prompts: Mapping[str, str] | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        watch_interval_s: float = WATCH_INTERVAL_S,
        guard_clock: Callable[[], datetime] = utcnow,
    ) -> None:
        if not watch_interval_s > 0:
            raise ValueError("watch_interval_s must be positive")
        if system_prompts is not None and not set(system_prompts) <= set(PROMPT_TAGS):
            raise ValueError("system_prompts keys must be PROMPT_TAGS keys")
        self.provider: str | None = provider.name
        self._tool_provider = provider
        self._pricing = pricing
        self._system_prompts = dict(system_prompts or {})
        self._clock = clock
        self._sleep = sleep
        self._watch_interval_s = watch_interval_s
        self._guard_clock = guard_clock

    def investigate(self, req: InvestigationRequest) -> AgentResult:
        tool_specs = investigate_tool_specs(req.repos, req.log_queries)
        inline = {
            **_file_runners(req.snapshot_root, req.limits),
            **{spec.name: _investigate_runner(req.tools, spec.name) for spec in tool_specs},
        }
        return self._run(
            LOCAL_INVESTIGATE,
            root=req.snapshot_root,
            message=lambda: user_message(req),
            specs=[*FILE_TOOL_SPECS, *tool_specs, answer_spec(Finding)],
            inline=inline,
            watched={},
            limits=req.limits,
            redactor=req.redactor,
            checkpoint=req.checkpoint,
            case_key=req.case_key,
        )

    def draft_spec(self, req: SpecRequest) -> SpecResult:
        # The one repo to fix is the only repository the tools offer (as on the SDK backend).
        tool_specs = investigate_tool_specs([req.repo], req.log_queries)
        inline = {
            **_file_runners(req.snapshot_root, req.limits),
            **{spec.name: _investigate_runner(req.tools, spec.name) for spec in tool_specs},
        }
        return self._run(
            LOCAL_SPEC,
            root=req.snapshot_root,
            message=lambda: spec_user_message(req),
            specs=[*FILE_TOOL_SPECS, *tool_specs, answer_spec(FixSpec)],
            inline=inline,
            watched={},
            limits=req.limits,
            redactor=req.redactor,
            checkpoint=req.checkpoint,
            case_key=req.case_key,
        )

    def build_fix(self, req: BuildRequest) -> BuildResult:
        tool_specs = fix_tool_specs()
        return self._run(
            LOCAL_BUILD,
            root=req.scratch_root,
            message=lambda: build_user_message(req),
            specs=[*FILE_TOOL_SPECS, *tool_specs, answer_spec(BuildReport)],
            inline=_file_runners(req.scratch_root, req.limits),
            watched={spec.name: _fix_runner(req.tools, spec.name) for spec in tool_specs},
            limits=req.limits,
            redactor=req.redactor,
            checkpoint=req.checkpoint,
            case_key=req.case_key,
        )

    def _run[R: AgentRunInfo](
        self,
        profile: LoopProfile[R],
        *,
        root: Path,
        message: Callable[[], str],
        specs: Sequence[ToolSpec],
        inline: Mapping[str, ToolRunner],
        watched: Mapping[str, ToolRunner],
        limits: AgentLimits,
        redactor: Redactor,
        checkpoint: Callable[[], bool],
        case_key: str,
    ) -> R:
        try:
            first_message = message()
        except Exception as exc:
            return profile.result(
                terminal="error",
                error=f"the first message could not be built ({type(exc).__name__})",
                started=False,
                spend_complete=True,
            )
        return run_loop(
            provider=self._tool_provider,
            pricing=self._pricing,
            profile=profile,
            root=root,
            first_message=first_message,
            specs=specs,
            inline=inline,
            watched=watched,
            limits=limits,
            redactor=redactor,
            checkpoint=checkpoint,
            case_key=case_key,
            clock=self._clock,
            sleep=self._sleep,
            watch_interval_s=self._watch_interval_s,
            system_prompt=self._system_prompts.get(profile.key),
            guard_clock=self._guard_clock,
        )


if TYPE_CHECKING:
    # Pyright checks this: the local agent implements the port.
    _code_agent: Callable[[ToolProvider, Pricing], CodeAgent] = LocalAgent
