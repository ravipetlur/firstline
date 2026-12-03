"""The build agent's tools: edits through the Workspace and test runs in a throwaway tree.

`BuildTools` implements `FixTools`. The adapter calls it on a worker thread (a test run takes
minutes and the event loop must keep serving the watchdog), so it never touches the database
and never uses the request's Redactor, which is not thread-safe: `run_tests` answers with the
runner's text in the redactor's normal form, byte dumps held back (`withhold_dumps` is pure),
and the adapter redacts it on the event loop before the model sees it.

The adapter already runs one call at a time; a lock here is a second layer around every
workspace change and the copy of the scratch tree for a test run. Each run copies the scratch
tree (plus the real tree's binaries, which the agent never sees) to a fresh directory outside
the scratch root, so the agent's Read, Grep and Glob can never reach those binaries, and
throws it away afterwards.
"""

from __future__ import annotations

import shutil
import tempfile
import threading
import time
from pathlib import Path

from firstline.engine.fix_workspace import Workspace
from firstline.ports.agent import ToolError
from firstline.ports.code import CodeReaderError, RealCodeReader
from firstline.ports.tests import TestRun, TestRunner
from firstline.safety.dumps import withheld_note, withhold_dumps

__all__ = ["BuildTools"]

STOPPING = "the build is stopping; no more test runs"
COPY_FAILED = "could not prepare a copy of the change for testing; try again later"


def _answer(run: TestRun, max_chars: int) -> str:
    """`exit=<code> duration=<s>s`, what stopped the run if anything, then the output's end.

    Byte dumps are held back on the whole output (in the redactor's normal form) before it is
    cut to `max_chars`, so the cut never leaves a dump's piece large enough to pass; a note at
    the end says how many.
    """
    code = "none" if run.exit_code is None else str(run.exit_code)
    head = f"exit={code} duration={run.duration_s:.1f}s"
    notes = [name for name, on in (("timed out", run.timed_out), ("stopped", run.stopped)) if on]
    if run.error:
        notes.append(f"error: {run.error}")
    if notes:
        head += f" ({'; '.join(notes)})"
    output, withheld = withhold_dumps(run.output_tail)
    tail = output[-max_chars:] if max_chars > 0 else ""
    answer = f"{head}\n{tail}" if tail else head
    return f"{answer}\n{withheld_note(withheld)}" if withheld else answer


class BuildTools:
    """`FixTools` over one build's Workspace.

    `run_tests` is refused once `stop` is set, after `max_runs` runs, and when less than
    `timeout_s` is left before `deadline` (a `time.monotonic()` value), so a run always ends
    inside the build's wall-clock budget. `runs` lists every finished run in order.
    `test_root` holds the throwaway test trees (default: the system temp directory); it must
    be outside the workspace's scratch root.
    """

    def __init__(
        self,
        workspace: Workspace,
        runner: TestRunner,
        real: RealCodeReader,
        *,
        repo: str,
        timeout_s: int,
        max_runs: int,
        max_output_chars: int,
        deadline: float,
        stop: threading.Event,
        test_root: Path | None = None,
    ) -> None:
        root = test_root if test_root is not None else Path(tempfile.gettempdir())
        if root.resolve().is_relative_to(workspace.scratch_root.resolve()):
            raise ValueError("test trees must be outside the scratch root")
        self._workspace = workspace
        self._runner = runner
        self._real = real
        self._repo = repo
        self._timeout_s = timeout_s
        self._max_runs = max_runs
        self._max_chars = max_output_chars
        self._deadline = deadline
        self._test_root = test_root
        self.stop = stop
        self.runs: list[TestRun] = []
        self._started = 0
        self._lock = threading.Lock()

    def edit_file(self, path: str, old_text: str, new_text: str) -> str:
        with self._lock:
            return self._workspace.edit_file(path, old_text, new_text)

    def create_file(self, path: str, content: str) -> str:
        with self._lock:
            return self._workspace.create_file(path, content)

    def view_diff(self) -> str:
        with self._lock:
            return self._workspace.view_diff()

    def run_tests(self) -> str:
        with self._lock:
            if self.stop.is_set():
                raise ToolError(STOPPING)
            if self._started >= self._max_runs:
                raise ToolError(f"no test runs left: this build allows {self._max_runs}")
            if self._deadline - time.monotonic() < self._timeout_s:
                raise ToolError(
                    "not enough time left in this build for another test run (each may take "
                    f"{self._timeout_s} s)"
                )
            try:
                dest = self._new_dest()
            except OSError:
                raise ToolError(COPY_FAILED, retryable=True) from None
            try:
                tree = self._workspace.test_tree(dest, self._real)
            except (CodeReaderError, OSError):
                shutil.rmtree(dest, ignore_errors=True)
                raise ToolError(COPY_FAILED, retryable=True) from None  # no run was used
            self._started += 1
        try:
            run = self._runner.run(tree, self._repo, timeout_s=self._timeout_s, stop=self.stop)
        finally:
            # Files a container user created may resist removal; never fail the run for that.
            shutil.rmtree(dest, ignore_errors=True)
        with self._lock:
            self.runs.append(run)
        return _answer(run, self._max_chars)

    def _new_dest(self) -> Path:
        if self._test_root is not None:
            self._test_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        return Path(tempfile.mkdtemp(prefix="firstline-fix-test-", dir=self._test_root))
