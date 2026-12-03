"""`LocalAgent.draft_spec` and `LocalAgent.build_fix`: the spec and build profiles on
Firstline's own loop. The build tools are watched steps on a worker thread, one at a time,
waited out at a stop; their raw output is redacted on the loop thread only."""

from __future__ import annotations

import base64
import json
import random
import re
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from contract.code_reader_contract import make_writable

from firstline import prompts
from firstline.agents.common import build_user_message, spec_user_message
from firstline.agents.local import LocalAgent
from firstline.agents.local.loop import ANSWER_TOOL
from firstline.config import ModelPrice
from firstline.connectors.code.catalog import FixRepoSpec, RepoSpec
from firstline.connectors.code.fake import FakeCodeReader, FakeRepo
from firstline.connectors.container_fake import FakeTestRunner
from firstline.engine.fix_rules import PathRules
from firstline.engine.fix_tools import BuildTools
from firstline.engine.fix_workspace import CleanMap, Workspace
from firstline.llm.converse import ConverseRequest, ToolResultsTurn, UserTurn
from firstline.llm.fake import FakeCall, FakeProvider, FakeTurn
from firstline.llm.pricing import Pricing
from firstline.ports.agent import (
    AgentLimits,
    BuildReport,
    BuildRequest,
    BuildResult,
    FixSpec,
    FixTools,
    SpecRequest,
    SpecResult,
)
from firstline.ports.tests import TestRun
from firstline.safety.dumps import WITHHELD, withheld_note
from firstline.safety.redact import Redactor

MODEL = "test-model"
PRICING = Pricing(
    {
        MODEL: ModelPrice(
            input=Decimal(1), output=Decimal(10), cache_read=Decimal("0.1"), cache_write=Decimal(2)
        )
    }
)
CASE = "SUP-1"
KEY = b"test-secret"
REPO = "acme-api"
SHA = "c" * 40
SECRET = "AKIAABCDEFGHIJKLMNOP"
EMAIL = "jane.doe@acme.example"
STOPPED = "run stopped (lease lost or kill switch on)"
WALL = "wall-clock limit reached"
STOPPED_RUN = "exit=none duration=0.1s (stopped)"
SPEC: dict[str, object] = {
    "title": "Keep the retry counter across passes",
    "problem": "The counter is reset inside the loop, so only one attempt runs.",
    "change": [
        {"path": "src/retry.py", "action": "modify", "what": "Move the counter out of the loop"}
    ],
    "tests": ["tests/test_retry.py passes"],
    "risks": [],
    "out_of_scope": [],
}
REPORT: dict[str, object] = {
    "summary": "Moved the retry counter out of the loop.",
    "tests_added": ["tests/test_retry_attempts.py"],
    "notes_for_reviewer": [],
}
RETRY_LINES = [f"line {i} of the retry loop\n" for i in range(1, 41)]
# A key glued to a word: the code reader's detectors miss it, so the snapshot keeps it; the
# request's Redactor, which saw the key in the ticket, sweeps it out of anything it redacts.
GLUED = f"# rotated x{SECRET} last week\n"
RETRY_PY = "".join([*RETRY_LINES[:10], GLUED, *RETRY_LINES[11:]])
CONFIG_PY = 'ADMIN = "ops@acme.example"\nRETRIES = 3\n'
TEST_PY = "def test_retry():\n    assert True\n"
GOOD_OLD = "line 10 of the retry loop\n"
GOOD_NEW = "line 10 keeps the counter across passes\n"
NEW_TEST = "def test_three_attempts():\n    assert 3 == 3\n"


@pytest.fixture(autouse=True)
def _writable_on_teardown(tmp_path: Path) -> Iterator[None]:
    yield
    make_writable(tmp_path)  # snapshots are read-only; pytest must be able to remove them


# --- helpers ---------------------------------------------------------------------------------


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class Tools:
    """`AgentTools` for the spec run."""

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
        return "SUP-0: retries"


class FakeFix:
    """`FixTools` that record each call's thread and how many calls ran at once. Each call
    holds for `hold` seconds, so calls that overlapped would show; `running` is True while
    one runs."""

    def __init__(
        self,
        *,
        hold: float = 0.0,
        test_output: str = "exit=0 duration=1.0s\n3 passed",
        run_tests: Callable[[], str] | None = None,
    ) -> None:
        self.hold = hold
        self.test_output = test_output
        self._run_tests = run_tests
        self.calls: list[tuple[str, str]] = []  # (tool, thread name)
        self.running = False
        self.max_active = 0
        self._active = 0
        self._lock = threading.Lock()

    def _call(self, tool: str, answer: Callable[[], str]) -> str:
        with self._lock:
            self._active += 1
            self.max_active = max(self.max_active, self._active)
            self.calls.append((tool, threading.current_thread().name))
        self.running = True
        try:
            time.sleep(self.hold)
            return answer()
        finally:
            self.running = False
            with self._lock:
                self._active -= 1

    def edit_file(self, path: str, old_text: str, new_text: str) -> str:
        return self._call("edit_file", lambda: f"edited {path}")

    def create_file(self, path: str, content: str) -> str:
        return self._call("create_file", lambda: f"created {path}")

    def run_tests(self) -> str:
        return self._call("run_tests", self._run_tests or (lambda: self.test_output))

    def view_diff(self) -> str:
        return self._call("view_diff", lambda: "no changes yet")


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


def spec_request(root: Path, tools: Tools, redactor: Redactor | None = None) -> SpecRequest:
    return SpecRequest(
        run_id="run-1",
        case_key=CASE,
        case_text=f"Webhooks stop retrying. Contact {EMAIL}.",
        triage_summary="route=bug",
        finding_text="The retry counter is reset on every pass.",
        snapshot_root=root,
        repo=REPO,
        repos=[REPO],
        log_queries=["api-errors"],
        redactor=redactor if redactor is not None else Redactor(CASE, KEY),
        tools=tools,
        limits=limits(),
        checkpoint=lambda: True,
    )


def build_request(
    root: Path,
    tools: FixTools,
    *,
    checkpoint: Callable[[], bool] = lambda: True,
    redactor: Redactor | None = None,
) -> BuildRequest:
    return BuildRequest(
        run_id="run-2",
        case_key=CASE,
        spec_text="Move the retry counter out of the loop.",
        evidence_text=f"- {REPO}:src/retry.py:L1",
        scratch_root=root,
        repo=REPO,
        redactor=redactor if redactor is not None else Redactor(CASE, KEY),
        tools=tools,
        limits=limits(),
        checkpoint=checkpoint,
    )


def provider(stage: str, *turns: FakeTurn) -> FakeProvider:
    return FakeProvider({}, turns={(stage, CASE): list(turns)})


def agent(p: FakeProvider, *, clock: Clock | None = None, interval: float = 0.01) -> LocalAgent:
    return LocalAgent(
        p, PRICING, clock=clock or Clock(), sleep=lambda s: None, watch_interval_s=interval
    )


def answer(args: Mapping[str, object]) -> FakeCall:
    return FakeCall(ANSWER_TOOL, args)


def results(req: ConverseRequest) -> ToolResultsTurn:
    turn = req.turns[-1]
    assert isinstance(turn, ToolResultsTurn)
    return turn


def edit(path: str = "src/retry.py", old: str = "MAX_RETRIES = 3\n", new: str = "X\n") -> FakeCall:
    return FakeCall("edit_file", {"path": path, "old_text": old, "new_text": new})


def create(path: str = "tests/test_retry_attempts.py", content: str = NEW_TEST) -> FakeCall:
    return FakeCall("create_file", {"path": path, "content": content})


RUN_TESTS = FakeCall("run_tests", {})
VIEW_DIFF = FakeCall("view_diff", {})


@pytest.fixture
def snap(tmp_path: Path) -> Path:
    root = tmp_path / "snap"
    src = root / REPO / "src"
    src.mkdir(parents=True)
    (src / "retry.py").write_text("MAX_RETRIES = 3\nDELAY = 5\n")
    return root


@pytest.fixture
def scratch(tmp_path: Path) -> Path:
    root = tmp_path / "scratch"
    src = root / REPO / "src"
    src.mkdir(parents=True)
    (src / "retry.py").write_text("MAX_RETRIES = 3\nDELAY = 5\n")
    return root


def first_text(req: ConverseRequest) -> str:
    turn = req.turns[0]
    assert isinstance(turn, UserTurn)
    return turn.text


# --- the spec profile ------------------------------------------------------------------------


def test_spec_profile_tools_and_answer(snap: Path) -> None:
    tools = Tools()
    p = provider(
        "fix_spec",
        FakeTurn(
            calls=(
                FakeCall("Read", {"file_path": f"{REPO}/src/retry.py"}),
                FakeCall("recent_changes", {"repo": REPO}),
                edit(),  # a build tool: not in the spec profile
            )
        ),
        FakeTurn(calls=(answer(SPEC),)),
    )
    req = spec_request(snap, tools)
    result = LocalAgent(p, PRICING, clock=Clock()).draft_spec(req)

    assert isinstance(result, SpecResult)
    assert result.terminal == "completed" and result.error is None
    assert result.spec == FixSpec.model_validate(SPEC)
    assert result.started and result.spend_complete and result.turns == 2
    first, second = p.converse_requests
    assert first.prompt_tag == "fix_spec@1" and first.case_key == CASE
    assert first.system == prompts.load("fix_spec@1").text  # the locked prompt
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
    by_name = {t.name: t for t in first.tools}
    assert by_name[ANSWER_TOOL].input_model is FixSpec
    schemas = {t.name: t.input_schema or {} for t in first.tools}
    assert schemas["recent_changes"]["properties"]["repo"]["enum"] == [REPO]
    assert schemas["logs_summarize"]["properties"]["query_name"]["enum"] == ["api-errors"]
    # The first message is the spec's, passed through the request's Redactor once more.
    assert first_text(first) == Redactor(CASE, KEY).redact(spec_user_message(req))
    assert EMAIL not in first_text(first) and "<EMAIL_" in first_text(first)
    # Read runs over the snapshot root; the investigate tools through the request's tools;
    # a build tool is denied by the guard.
    read, changes, denied = results(second).results
    assert "MAX_RETRIES = 3" in read.content and not read.is_error
    assert changes.content == "abc1234 2026-12-01 Tune retries" and not changes.is_error
    assert denied.is_error and denied.content == "tool 'edit_file' is not allowed"
    assert tools.calls == ["changes"]
    assert [(r.tool, r.allowed) for r in result.tool_calls] == [
        ("Read", True),
        ("recent_changes", True),
        ("edit_file", False),
    ]


# --- the build profile -----------------------------------------------------------------------


def test_build_tools_run_on_worker_thread_one_at_a_time(scratch: Path) -> None:
    fix = FakeFix(hold=0.02)
    p = provider(
        "fix_build",
        FakeTurn(calls=(edit(), create(), RUN_TESTS, VIEW_DIFF)),
        FakeTurn(calls=(answer(REPORT),)),
    )
    req = build_request(scratch, fix)
    result = agent(p).build_fix(req)

    assert isinstance(result, BuildResult)
    assert result.terminal == "completed"
    assert result.report == BuildReport.model_validate(REPORT)
    loop_thread = threading.current_thread().name
    assert [tool for tool, _ in fix.calls] == ["edit_file", "create_file", "run_tests", "view_diff"]
    assert all(thread != loop_thread for _, thread in fix.calls)
    assert fix.max_active == 1
    first, second = p.converse_requests
    assert first.prompt_tag == "fix_build@1"
    assert [t.name for t in first.tools] == [
        "Read",
        "Grep",
        "Glob",
        "edit_file",
        "create_file",
        "run_tests",
        "view_diff",
        ANSWER_TOOL,
    ]
    assert {t.name: t for t in first.tools}[ANSWER_TOOL].input_model is BuildReport
    assert first_text(first) == Redactor(CASE, KEY).redact(build_user_message(req))
    assert [(r.content, r.is_error) for r in results(second).results] == [
        ("edited src/retry.py", False),
        ("created tests/test_retry_attempts.py", False),
        ("exit=0 duration=1.0s\n3 passed", False),
        ("no changes yet", False),
    ]
    assert [r.tool for r in result.tool_calls] == [
        "edit_file",
        "create_file",
        "run_tests",
        "view_diff",
    ]


def test_run_tests_output_secret_never_reaches_provider(scratch: Path) -> None:
    fix = FakeFix(test_output=f"exit=1 duration=2.0s\nFAILED test_key - {SECRET} was refused")
    p = provider(
        "fix_build",
        FakeTurn(calls=(RUN_TESTS,)),
        FakeTurn(calls=(RUN_TESTS,)),
        FakeTurn(calls=(answer(REPORT),)),
    )
    result = agent(p).build_fix(build_request(scratch, fix))

    assert result.terminal == "completed"
    assert len(p.converse_requests) == 3
    for req in p.converse_requests:
        assert SECRET not in repr(req)
    [run] = results(p.converse_requests[1]).results
    assert run.content.startswith("exit=1 duration=2.0s\nFAILED test_key - <SECRET_")
    assert SECRET not in result.model_dump_json()


def test_build_tool_waited_out_after_stop(scratch: Path) -> None:
    stop = threading.Event()  # the build tools' stop event, as the job holds it
    started = threading.Event()
    events: list[str] = []

    def run_tests() -> str:
        started.set()
        stop.wait(5)  # a test container stops once the event is set
        time.sleep(0.05)  # and takes a moment to go
        events.append("tool returned")
        return STOPPED_RUN

    stops = 0

    def checkpoint() -> bool:
        # The job's wrapper: the checkpoint says stop once the tests are running, and the
        # wrapper sets the tools' stop event.
        nonlocal stops
        keep_going = not started.is_set()
        if not keep_going:
            stops += 1
            stop.set()
        return keep_going

    fix = FakeFix(run_tests=run_tests)
    p = provider(
        "fix_build",
        FakeTurn(calls=(RUN_TESTS, VIEW_DIFF)),
        FakeTurn(calls=(answer(REPORT),)),
    )
    result = agent(p).build_fix(build_request(scratch, fix, checkpoint=checkpoint))
    events.append("run returned")

    assert events == ["tool returned", "run returned"]
    assert result.terminal == "aborted" and result.error == STOPPED
    assert result.started and result.report is None
    assert len(p.converse_requests) == 1  # no model call after the stop
    assert [tool for tool, _ in fix.calls] == ["run_tests"]  # view_diff never ran
    [record] = result.tool_calls  # the answer still went through guard.post
    assert (record.tool, record.result_chars) == ("run_tests", len(STOPPED_RUN))
    assert stops == 1  # no checkpoint once it said stop


def test_build_tool_checkpointed_after_wall_clock_until_it_says_stop(scratch: Path) -> None:
    # Past the wall-clock limit nothing but the checkpoint can set the tools' stop event (and
    # renew the lease), so the loop keeps running it on every tick until it says stop.
    clock = Clock()
    stop = threading.Event()
    returned = threading.Event()
    deadline = clock.now + limits().max_wall_seconds

    def run_tests() -> str:
        clock.now = deadline + 1  # the wall-clock limit passes while the tests run
        stop.wait(2)
        returned.set()
        return "exit=none duration=900.0s (stopped)"

    after_wall: list[bool] = []

    def checkpoint() -> bool:
        if clock.now <= deadline:
            return True
        keep_going = len(after_wall) < 2  # says stop on its third call past the limit
        after_wall.append(keep_going)
        if not keep_going:
            stop.set()
        return keep_going

    fix = FakeFix(run_tests=run_tests)
    p = provider("fix_build", FakeTurn(calls=(RUN_TESTS,)), FakeTurn(calls=(answer(REPORT),)))
    result = agent(p, clock=clock).build_fix(build_request(scratch, fix, checkpoint=checkpoint))

    assert returned.is_set()
    assert after_wall == [True, True, False]  # ticked past the limit, then no more once stopped
    assert result.terminal == "aborted" and result.error == WALL
    assert len(p.converse_requests) == 1


def test_no_redactor_use_on_loop_thread_while_build_tool_runs(scratch: Path) -> None:
    fix = FakeFix(hold=0.1, test_output=f"exit=1 duration=1.0s\n{SECRET}")
    uses: list[tuple[str, bool]] = []  # (thread, whether a build tool was running)

    class RecordingRedactor(Redactor):
        def redact(self, text: str) -> str:
            uses.append((threading.current_thread().name, fix.running))
            return super().redact(text)

    ticks_while_running = 0

    def checkpoint() -> bool:
        nonlocal ticks_while_running
        if fix.running:
            ticks_while_running += 1
        return True

    p = provider(
        "fix_build",
        FakeTurn(calls=(RUN_TESTS, VIEW_DIFF)),
        FakeTurn(calls=(answer(REPORT),)),
    )
    redactor = RecordingRedactor(CASE, KEY)
    result = agent(p).build_fix(
        build_request(scratch, fix, checkpoint=checkpoint, redactor=redactor)
    )

    assert result.terminal == "completed"
    assert ticks_while_running >= 2  # the loop thread was awake while the tools ran
    assert [use for use in uses if use[1]] == []  # never while a build tool ran
    assert {thread for thread, _ in uses} == {threading.current_thread().name}
    assert len(uses) >= 3  # the first message, then each tool's result in guard.post
    [run, diff] = results(p.converse_requests[1]).results
    assert "<SECRET_" in run.content and SECRET not in run.content
    assert diff.content == "no changes yet"


# --- the build profile over the real Workspace and BuildTools --------------------------------


class Real:
    """The fix lane's real Workspace and BuildTools over a fake code reader."""

    def __init__(self, tmp_path: Path, redactor: Redactor, run: TestRun | None = None) -> None:
        spec = RepoSpec(
            name=REPO,
            url=f"file:///fake/{REPO}.git",
            default_branch="main",
            fix=FixRepoSpec(
                github=f"acme/{REPO}",
                fork=f"firstline-bot/{REPO}",
                image="registry.example.com/acme-api-test:1",
                test_command=("pytest", "-q"),
                paths=("webhooks/**", "tests/**"),
            ),
        )
        files: dict[str, bytes | str] = {
            "webhooks/retry.py": RETRY_PY,
            "webhooks/config.py": CONFIG_PY,
            "tests/test_retry.py": TEST_PY,
        }
        reader = FakeCodeReader([FakeRepo(spec=spec, files=files, commit=SHA)])
        snap = reader.export_snapshot(REPO, tmp_path / "snapshot")
        self.workspace = Workspace.create(
            snap,
            tmp_path / "scratch",
            clean=CleanMap.build(snap, reader),
            rules=PathRules(paths=("webhooks/**", "tests/**"), allow_manifests=False),
            real_paths=reader.real_paths(REPO, SHA),
            max_files=10,
            max_changed_lines=300,
            originals=redactor.originals,
        )
        self.runner = FakeTestRunner({REPO: [run or TestRun(0, 1.5, "3 passed in 1.50s")]})
        self.stop = threading.Event()
        self.tools = BuildTools(
            self.workspace,
            self.runner,
            reader,
            repo=REPO,
            timeout_s=300,
            max_runs=5,
            max_output_chars=20_000,
            deadline=time.monotonic() + 3600,
            stop=self.stop,
            test_root=tmp_path / "tests",
        )


def ticket_redactor() -> Redactor:
    """The request's Redactor after the worker redacted a ticket that named the key."""
    redactor = Redactor(CASE, KEY)
    redactor.redact(f"The customer pasted {SECRET} into the ticket.")
    return redactor


def test_read_after_edit_sees_scratch_change(tmp_path: Path) -> None:
    redactor = ticket_redactor()
    real = Real(tmp_path, redactor)
    read = FakeCall("Read", {"file_path": f"{REPO}/webhooks/retry.py", "offset": 9, "limit": 2})
    p = provider(
        "fix_build",
        FakeTurn(calls=(read,)),
        FakeTurn(calls=(edit("webhooks/retry.py", GOOD_OLD, GOOD_NEW),)),
        FakeTurn(calls=(read,)),
        FakeTurn(calls=(answer(REPORT),)),
    )
    req = build_request(real.workspace.scratch_root, real.tools, redactor=redactor)
    result = agent(p).build_fix(req)

    assert result.terminal == "completed"
    [before] = results(p.converse_requests[1]).results
    [edited] = results(p.converse_requests[2]).results
    [after] = results(p.converse_requests[3]).results
    assert "    10\tline 10 of the retry loop" in before.content
    assert edited.content == "edited webhooks/retry.py" and not edited.is_error
    assert "    10\tline 10 keeps the counter across passes" in after.content
    assert "line 10 of the retry loop" not in after.content


def test_build_integration_with_real_workspace(tmp_path: Path) -> None:
    redactor = ticket_redactor()
    real = Real(tmp_path, redactor)
    protected = edit("webhooks/config.py", "ADMIN = ", "OWNER = ")
    p = provider(
        "fix_build",
        FakeTurn(calls=(edit("webhooks/retry.py", GOOD_OLD, GOOD_NEW), protected)),
        FakeTurn(calls=(create(), RUN_TESTS, VIEW_DIFF)),
        FakeTurn(calls=(answer(REPORT),)),
    )
    req = build_request(real.workspace.scratch_root, real.tools, redactor=redactor)
    result = agent(p).build_fix(req)

    assert result.terminal == "completed"
    assert result.report == BuildReport.model_validate(REPORT)
    good, refused = results(p.converse_requests[1]).results
    assert (good.content, good.is_error) == ("edited webhooks/retry.py", False)
    # The Workspace refuses the protected line; its reason reaches the model whole, path and
    # all, through guard.post.
    assert refused.is_error
    assert refused.content.startswith(
        "webhooks/config.py: lines 1 are protected and may not change"
    )
    created, ran, diff = results(p.converse_requests[2]).results
    assert created.content == "created tests/test_retry_attempts.py" and not created.is_error
    assert ran.content == "exit=0 duration=1.5s\n3 passed in 1.50s" and not ran.is_error
    # view_diff shows the glued key in a context line: the raw diff holds it, the model
    # sees it redacted.
    assert SECRET in real.workspace.view_diff()
    assert "+line 10 keeps the counter across passes" in diff.content
    assert "+++ b/tests/test_retry_attempts.py" in diff.content
    assert "# rotated x<SECRET_" in diff.content and SECRET not in diff.content
    for request in p.converse_requests:
        assert SECRET not in repr(request)
    # The change is what the Workspace allowed; the test ran on a tree outside the scratch root.
    assert [(f.path, f.action) for f in real.workspace.change().files] == [
        ("tests/test_retry_attempts.py", "create"),
        ("webhooks/retry.py", "modify"),
    ]
    [tree] = real.runner.trees
    assert not tree.is_relative_to(real.workspace.scratch_root)
    assert [(r.tool, r.allowed, r.arg_shape.get("path")) for r in result.tool_calls] == [
        ("edit_file", True, "webhooks/retry.py"),
        ("edit_file", True, "webhooks/config.py"),
        ("create_file", True, "tests/test_retry_attempts.py"),
        ("run_tests", True, None),
        ("view_diff", True, None),
    ]
    assert SECRET not in json.dumps(result.model_dump(mode="json"))


def test_run_tests_dump_never_reaches_provider(tmp_path: Path) -> None:
    # A test the agent wrote printed a binary file from the test tree, as hex and as base64.
    data = random.Random(7).randbytes(64)
    hex_dump, b64_dump = data.hex(), base64.b64encode(data).decode()
    tail = f"tests/test_logo.py F\n{hex_dump}\n{b64_dump}\n1 failed in 0.12s"
    redactor = ticket_redactor()
    real = Real(tmp_path, redactor, TestRun(1, 0.5, tail))
    p = provider(
        "fix_build",
        FakeTurn(calls=(RUN_TESTS,)),
        FakeTurn(calls=(answer(REPORT),)),
    )
    req = build_request(real.workspace.scratch_root, real.tools, redactor=redactor)
    result = agent(p).build_fix(req)

    assert result.terminal == "completed"
    [ran] = results(p.converse_requests[1]).results
    assert not ran.is_error
    assert ran.content == (
        f"exit=1 duration=0.5s\ntests/test_logo.py F\n{WITHHELD}\n1 failed in 0.12s\n"
        f"{withheld_note(1)}"
    )
    pieces = {s[i : i + 16] for s in (hex_dump, b64_dump) for i in range(len(s) - 15)}
    for request in p.converse_requests:
        seen = repr(request)
        assert not [piece for piece in pieces if piece in seen]
    assert not [piece for piece in pieces if piece in result.model_dump_json()]


def test_run_tests_hidden_labelled_and_dashed_dumps_never_reach_provider(tmp_path: Path) -> None:
    # The forms redaction alone would pass or even put back together: hex pairs split by
    # zero-width spaces (the redactor's view A drops them), one labelled piece per line, and
    # dashes. A key glued to a letter by a zero-width space must still be redacted: a fresh
    # Redactor, which never saw the key, finds it only through its view B.
    data = random.Random(7).randbytes(64)
    hidden = "\u200b".join(f"{b:02x}" for b in data)
    labelled = "\n".join(f"row {i}: {data[i : i + 16].hex()}" for i in range(0, 64, 16))
    tail = (
        f"env: {SECRET}\u200bX\n{hidden}\nok\n{labelled}\nok\n"
        f"Actual: {data.hex('-').upper()}\n1 failed"
    )
    redactor = Redactor(CASE, KEY)
    real = Real(tmp_path, redactor, TestRun(1, 0.5, tail))
    p = provider(
        "fix_build",
        FakeTurn(calls=(RUN_TESTS,)),
        FakeTurn(calls=(answer(REPORT),)),
    )
    req = build_request(real.workspace.scratch_root, real.tools, redactor=redactor)
    result = agent(p).build_fix(req)

    assert result.terminal == "completed"
    [ran] = results(p.converse_requests[1]).results
    head, glued, rest = ran.content.split("\n", 2)
    assert head == "exit=1 duration=0.5s"
    assert glued.startswith("env: <SECRET_") and glued.endswith(">X")
    rows = "\n".join(f"row {i}: {WITHHELD}" for i in range(0, 64, 16))  # labels kept
    assert rest == (f"{WITHHELD}\nok\n{rows}\nok\nActual: {WITHHELD}\n1 failed\n{withheld_note(3)}")
    for request in p.converse_requests:
        assert SECRET not in repr(request)
    plain = data.hex()
    pieces = {plain[i : i + 16] for i in range(len(plain) - 15)}
    for request in p.converse_requests:
        digits = re.sub(r"[^0-9a-f]", "", repr(request).lower())
        assert not [piece for piece in pieces if piece in digits]
