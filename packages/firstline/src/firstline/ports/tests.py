"""The test runner port used by the fix lane's `run_tests` tool.

A runner executes a repo's tests against a scratch tree and reports the outcome. It never
redacts: the caller redacts `output_tail` before any model sees it.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar, Protocol


@dataclass(frozen=True)
class TestRun:
    __test__: ClassVar[bool] = False

    exit_code: int | None
    duration_s: float
    output_tail: str
    timed_out: bool = False
    stopped: bool = False
    error: str | None = None

    @property
    def passed(self) -> bool:
        return (
            self.exit_code == 0 and not self.timed_out and not self.stopped and self.error is None
        )


class TestRunner(Protocol):
    def run(self, tree: Path, repo: str, *, timeout_s: int, stop: threading.Event) -> TestRun:
        """Run `repo`'s tests on `tree`; stop early when `stop` is set or `timeout_s` passes."""
        ...


# Set after the class: inside a Protocol body it would become a protocol member.
TestRunner.__test__ = False  # type: ignore[attr-defined]  # pyright: ignore[reportAttributeAccessIssue]
