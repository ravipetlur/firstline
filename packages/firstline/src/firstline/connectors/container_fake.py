"""A scripted `TestRunner` for tests and replay."""

from __future__ import annotations

import threading
import time
from collections.abc import Mapping, Sequence
from pathlib import Path

from firstline.ports.tests import TestRun


class FakeTestRunner:
    """Returns each repo's scripted runs in order, then repeats the last one.

    With `block_until_stopped`, `run` waits for the `stop` event (or the timeout) and
    returns a stopped run, so a kill switch can be tested mid-run.
    """

    __test__ = False

    def __init__(
        self,
        script: Mapping[str, Sequence[TestRun]],
        *,
        block_until_stopped: bool = False,
    ) -> None:
        self._script = {repo: list(runs) for repo, runs in script.items()}
        self._block = block_until_stopped
        self._calls: dict[str, int] = {}
        self.trees: list[Path] = []
        self.started = threading.Event()

    def run(self, tree: Path, repo: str, *, timeout_s: int, stop: threading.Event) -> TestRun:
        self.trees.append(tree)
        self.started.set()
        if self._block:
            began = time.monotonic()
            was_stopped = stop.wait(timeout_s)
            return TestRun(
                exit_code=None,
                duration_s=time.monotonic() - began,
                output_tail="",
                stopped=was_stopped,
                timed_out=not was_stopped,
            )
        runs = self._script.get(repo)
        if not runs:
            return TestRun(exit_code=None, duration_s=0.0, output_tail="", error="no such repo")
        index = self._calls.get(repo, 0)
        self._calls[repo] = index + 1
        return runs[min(index, len(runs) - 1)]
