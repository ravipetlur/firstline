"""BuildTools: the build agent's tools over one Workspace, and the limits on its test runs."""

from __future__ import annotations

import random
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import cast

import pytest
from contract.code_reader_contract import make_writable
from fix_support import REPO, RETRY_PY, SHA, TEST_PY, fix_repo

from firstline.connectors.code.fake import FakeCodeReader, FakeRepo
from firstline.connectors.container_fake import FakeTestRunner
from firstline.engine.fix_rules import PathRules
from firstline.engine.fix_tools import BuildTools
from firstline.engine.fix_workspace import CleanMap, Workspace
from firstline.ports.agent import FixTools, ToolError
from firstline.ports.tests import TestRun, TestRunner
from firstline.safety.dumps import WITHHELD, withheld_note

LOGO = b"\x89PNG\r\n\x1a\n\0\0logo"
RULES = PathRules(paths=("webhooks/**", "tests/**"), allow_manifests=False)


@pytest.fixture(autouse=True)
def _writable_on_teardown(tmp_path: Path) -> Iterator[None]:
    yield
    make_writable(tmp_path)


class Env:
    def __init__(
        self,
        tmp_path: Path,
        runner: TestRunner | None = None,
        *,
        max_runs: int = 5,
        timeout_s: int = 300,
        deadline: float | None = None,
        max_output_chars: int = 20000,
    ) -> None:
        self.repo = FakeRepo(
            spec=fix_repo(),
            files={
                "webhooks/retry.py": RETRY_PY,
                "tests/test_retry.py": TEST_PY,
                "assets/logo.png": LOGO,
            },
            commit=SHA,
        )
        self.reader = FakeCodeReader([self.repo])
        snap = self.reader.export_snapshot(REPO, tmp_path / "snapshot")
        self.workspace = Workspace.create(
            snap,
            tmp_path / "scratch",
            clean=CleanMap.build(snap, self.reader),
            rules=RULES,
            real_paths=self.reader.real_paths(REPO, SHA),
            max_files=10,
            max_changed_lines=300,
            originals=frozenset(),
        )
        self.fake = FakeTestRunner({REPO: [TestRun(0, 1.25, "3 passed in 1.25s")]})
        self.runner: TestRunner = runner if runner is not None else self.fake
        self.stop = threading.Event()
        self.test_root = tmp_path / "tests"
        self.tools = BuildTools(
            self.workspace,
            self.runner,
            self.reader,
            repo=REPO,
            timeout_s=timeout_s,
            max_runs=max_runs,
            max_output_chars=max_output_chars,
            deadline=deadline if deadline is not None else time.monotonic() + 3600,
            stop=self.stop,
            test_root=self.test_root,
        )


class InspectingRunner:
    """Records what the test tree held while the run was going."""

    def __init__(self, run: TestRun | None = None) -> None:
        self.run_result = run or TestRun(0, 0.5, "ok")
        self.trees: list[Path] = []
        self.files: list[dict[str, bytes]] = []

    def run(self, tree: Path, repo: str, *, timeout_s: int, stop: threading.Event) -> TestRun:
        self.trees.append(tree)
        self.files.append(
            {
                p.relative_to(tree).as_posix(): p.read_bytes()
                for p in sorted(tree.rglob("*"))
                if p.is_file()
            }
        )
        return self.run_result


def test_build_tools_implement_the_fix_tools_port(tmp_path: Path) -> None:
    tools: FixTools = Env(tmp_path).tools
    assert callable(tools.run_tests)


def test_edits_and_diff_go_through_the_workspace(tmp_path: Path) -> None:
    env = Env(tmp_path)
    tools = env.tools
    assert tools.view_diff() == "no changes yet"
    old, new = "line 3 of the retry loop\n", "line 3 keeps the counter\n"
    assert tools.edit_file("webhooks/retry.py", old, new) == "edited webhooks/retry.py"
    content = "def test_three():\n    assert True\n"
    assert tools.create_file("tests/test_three.py", content) == "created tests/test_three.py"
    diff = tools.view_diff()
    assert "+line 3 keeps the counter" in diff and "+++ b/tests/test_three.py" in diff
    assert [f.path for f in env.workspace.change().files] == [
        "tests/test_three.py",
        "webhooks/retry.py",
    ]
    with pytest.raises(ToolError, match="CI"):
        tools.create_file(".github/workflows/ci.yml", "on: push\n")
    assert len(env.workspace.change().files) == 2


def test_run_tests_answer_is_raw_exit_duration_and_tail(tmp_path: Path) -> None:
    # The adapter redacts on the event loop: the tools hand back the runner's text as is.
    tail = "FAILED tests/test_retry.py::test_retry - ops@acme.example\n1 failed"
    run = TestRun(exit_code=1, duration_s=2.345, output_tail=tail)
    env = Env(tmp_path, FakeTestRunner({REPO: [run]}))
    assert env.tools.run_tests() == f"exit=1 duration=2.3s\n{tail}"
    assert env.tools.runs == [run]


def test_run_tests_tail_is_cut_to_the_last_max_output_chars(tmp_path: Path) -> None:
    run = TestRun(exit_code=0, duration_s=1.0, output_tail="0123456789")
    env = Env(tmp_path, FakeTestRunner({REPO: [run]}), max_output_chars=4)
    assert env.tools.run_tests() == "exit=0 duration=1.0s\n6789"


DUMPED = random.Random(7).randbytes(64)


def test_run_tests_answer_withholds_dumps(tmp_path: Path) -> None:
    # A test printed a binary file from the test tree, 16 bytes per line.
    dump = "\n".join(DUMPED[i : i + 16].hex() for i in range(0, len(DUMPED), 16))
    tail = f"tests/test_logo.py F\n{dump}\n1 failed in 0.12s"
    run = TestRun(exit_code=1, duration_s=0.5, output_tail=tail)
    env = Env(tmp_path, FakeTestRunner({REPO: [run]}))
    assert env.tools.run_tests() == (
        f"exit=1 duration=0.5s\ntests/test_logo.py F\n{WITHHELD}\n1 failed in 0.12s\n"
        f"{withheld_note(1)}"
    )
    assert env.tools.runs == [run]  # the recorded run is the runner's own


def test_run_tests_answer_holds_back_dumps_hidden_by_format_characters(tmp_path: Path) -> None:
    # The adapter's redaction drops format characters: held back on the redactor's normal
    # form, a dump split by zero-width spaces cannot come back together after it.
    hidden = "\u200b".join(f"{b:02x}" for b in DUMPED)
    run = TestRun(exit_code=1, duration_s=0.5, output_tail=f"1 failed\n{hidden}")
    env = Env(tmp_path, FakeTestRunner({REPO: [run]}))
    assert env.tools.run_tests() == (
        f"exit=1 duration=0.5s\n1 failed\n{WITHHELD}\n{withheld_note(1)}"
    )


def test_run_tests_answer_holds_back_labelled_and_dashed_dumps(tmp_path: Path) -> None:
    labelled = "\n".join(f"row {i}: {DUMPED[i : i + 16].hex()}" for i in range(0, 64, 16))
    tail = f"{labelled}\nok\nActual: {DUMPED.hex('-').upper()}\n1 failed"
    run = TestRun(exit_code=1, duration_s=0.5, output_tail=tail)
    env = Env(tmp_path, FakeTestRunner({REPO: [run]}))
    rows = "\n".join(f"row {i}: {WITHHELD}" for i in range(0, 64, 16))  # labels kept
    assert env.tools.run_tests() == (
        f"exit=1 duration=0.5s\n{rows}\nok\nActual: {WITHHELD}\n1 failed\n{withheld_note(2)}"
    )


def test_run_tests_answer_keeps_format_characters_for_the_redactor(tmp_path: Path) -> None:
    # The adapter's redactor reads a format character as a space (its view B): that is what
    # separates a key glued to a letter. The answer keeps it; only the dump goes.
    glued = "env: AKIAABCDEFGHIJKLMNOP\u200bX"
    hidden = "\u200b".join(f"{b:02x}" for b in DUMPED)
    runs = [
        TestRun(exit_code=1, duration_s=0.5, output_tail=glued),
        TestRun(exit_code=1, duration_s=0.5, output_tail=f"{glued}\n{hidden}"),
    ]
    env = Env(tmp_path, FakeTestRunner({REPO: runs}))
    assert env.tools.run_tests() == f"exit=1 duration=0.5s\n{glued}"
    assert env.tools.run_tests() == (
        f"exit=1 duration=0.5s\n{glued}\n{WITHHELD}\n{withheld_note(1)}"
    )


def test_dump_held_back_before_cut(tmp_path: Path) -> None:
    # Cut first, the last 40 characters of the dump (20 bytes) would pass as a fragment.
    dump = DUMPED.hex()
    run = TestRun(exit_code=1, duration_s=0.5, output_tail=f"1 failed\n{dump}")
    env = Env(tmp_path, FakeTestRunner({REPO: [run]}), max_output_chars=40)
    answer = env.tools.run_tests()
    assert not [dump[i : i + 16] for i in range(len(dump) - 15) if dump[i : i + 16] in answer]
    assert answer == f"exit=1 duration=0.5s\n1 failed\n{WITHHELD}\n{withheld_note(1)}"


@pytest.mark.parametrize(
    ("run", "answer"),
    [
        (TestRun(None, 300.0, "", timed_out=True), "exit=none duration=300.0s (timed out)"),
        (TestRun(None, 4.0, "partial", stopped=True), "exit=none duration=4.0s (stopped)\npartial"),
        (
            TestRun(None, 0.0, "", error="could not start docker"),
            "exit=none duration=0.0s (error: could not start docker)",
        ),
    ],
)
def test_run_tests_answer_names_timeouts_stops_and_errors(
    tmp_path: Path, run: TestRun, answer: str
) -> None:
    env = Env(tmp_path, FakeTestRunner({REPO: [run]}))
    assert env.tools.run_tests() == answer


def test_run_tests_refused_past_max_runs_and_past_deadline(tmp_path: Path) -> None:
    env = Env(tmp_path, max_runs=2)
    env.tools.run_tests()
    env.tools.run_tests()
    with pytest.raises(ToolError) as refused:
        env.tools.run_tests()
    assert str(refused.value) == "no test runs left: this build allows 2"
    assert len(env.tools.runs) == 2 and len(env.fake.trees) == 2

    late = Env(tmp_path / "late", timeout_s=300, deadline=time.monotonic() + 100)
    with pytest.raises(ToolError) as no_time:
        late.tools.run_tests()
    assert str(no_time.value) == (
        "not enough time left in this build for another test run (each may take 300 s)"
    )
    assert late.fake.trees == [] and late.tools.runs == []


def test_run_tests_refused_once_the_build_is_stopping(tmp_path: Path) -> None:
    env = Env(tmp_path)
    env.stop.set()
    with pytest.raises(ToolError, match="stopping"):
        env.tools.run_tests()
    assert env.fake.trees == []


def test_test_tree_is_outside_the_scratch_root_and_removed(tmp_path: Path) -> None:
    runner = InspectingRunner()
    env = Env(tmp_path, runner)
    env.tools.edit_file("webhooks/retry.py", "line 2 of", "line two of")
    env.tools.run_tests()
    [tree] = runner.trees
    scratch = env.workspace.scratch_root.resolve()
    assert not tree.resolve().is_relative_to(scratch)
    assert tree.resolve().is_relative_to(env.test_root.resolve())
    assert not tree.exists()  # thrown away after the run
    seen = runner.files[0]
    assert b"line two of the retry loop" in seen["webhooks/retry.py"]
    assert seen["assets/logo.png"] == LOGO  # the real binary is copied in for tests only
    assert not (env.workspace.repo_dir / "assets" / "logo.png").exists()


def test_test_root_inside_the_scratch_root_is_refused(tmp_path: Path) -> None:
    env = Env(tmp_path)
    with pytest.raises(ValueError, match="outside the scratch root"):
        BuildTools(
            env.workspace,
            env.fake,
            env.reader,
            repo=REPO,
            timeout_s=300,
            max_runs=5,
            max_output_chars=100,
            deadline=time.monotonic() + 3600,
            stop=threading.Event(),
            test_root=env.workspace.scratch_root / "tests",
        )


def test_stop_ends_a_test_run_in_progress(tmp_path: Path) -> None:
    runner = FakeTestRunner({}, block_until_stopped=True)
    env = Env(tmp_path, runner)
    answers: list[str] = []
    worker = threading.Thread(target=lambda: answers.append(env.tools.run_tests()))
    worker.start()
    assert runner.started.wait(5)
    env.stop.set()
    worker.join(5)
    assert not worker.is_alive()
    assert answers[0].startswith("exit=none duration=") and answers[0].endswith("(stopped)")
    assert [r.stopped for r in env.tools.runs] == [True]


def test_test_tree_copy_failure_is_a_tool_error(tmp_path: Path) -> None:
    env = Env(tmp_path)
    env.repo.synced = False  # the mirror went away during the build
    with pytest.raises(ToolError, match="could not prepare") as refused:
        env.tools.run_tests()
    assert refused.value.retryable
    assert env.fake.trees == []
    assert list(env.test_root.iterdir()) == []


def test_a_failed_copy_does_not_use_up_a_test_run(tmp_path: Path) -> None:
    env = Env(tmp_path, max_runs=1)
    env.repo.synced = False
    with pytest.raises(ToolError, match="could not prepare"):
        env.tools.run_tests()
    env.repo.synced = True  # the mirror is back
    assert env.tools.run_tests().startswith("exit=0 ")
    with pytest.raises(ToolError, match="no test runs left"):
        env.tools.run_tests()


class SlowWorkspace:
    """Counts how many calls are inside it at once."""

    def __init__(self, scratch_root: Path) -> None:
        self.scratch_root = scratch_root
        self.active = 0
        self.most = 0
        self._count = threading.Lock()

    def _inside(self) -> None:
        with self._count:
            self.active += 1
            self.most = max(self.most, self.active)
        time.sleep(0.05)
        with self._count:
            self.active -= 1

    def edit_file(self, path: str, old_text: str, new_text: str) -> str:
        self._inside()
        return "edited"

    def create_file(self, path: str, content: str) -> str:
        self._inside()
        return "created"

    def view_diff(self) -> str:
        self._inside()
        return "no changes yet"

    def test_tree(self, dest: Path, real: object) -> Path:
        self._inside()
        tree = dest / REPO
        tree.mkdir(parents=True)
        return tree


def test_tools_never_touch_the_workspace_from_two_threads(tmp_path: Path) -> None:
    slow = SlowWorkspace(tmp_path / "scratch")
    reader = FakeCodeReader([FakeRepo(spec=fix_repo(), files={}, commit=SHA)])
    tools = BuildTools(
        cast(Workspace, slow),
        FakeTestRunner({REPO: [TestRun(0, 0.1, "ok")]}),
        reader,
        repo=REPO,
        timeout_s=300,
        max_runs=5,
        max_output_chars=100,
        deadline=time.monotonic() + 3600,
        stop=threading.Event(),
        test_root=tmp_path / "tests",
    )
    calls = [
        lambda: tools.edit_file("a", "b", "c"),
        lambda: tools.create_file("d", "e"),
        tools.view_diff,
        tools.run_tests,
        lambda: tools.edit_file("f", "g", "h"),
    ]
    threads = [threading.Thread(target=call) for call in calls]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)
    assert slow.most == 1
