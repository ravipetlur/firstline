"""The code-host write port used by the fix lane: the change model and the PR opener.

A `Change` is a set of line hunks against a base commit, never a patch file: Firstline
checks every hunk (see `firstline.engine.fix_rules`) before anything reaches a host.
Only `firstline.actions.writeback` may call a `CodeHostWriter`.
"""

from __future__ import annotations

import difflib
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, field_validator


class NotSentError(Exception):
    """Raised by `open_draft_pr` when nothing was created on the host: any failure before the
    create-PR request is sent, and a definite refusal of that request.

    The failure is safe to record as an error rather than an uncertain outcome. `retryable`
    says whether trying again later may succeed; `retry_at` (timezone-aware), when set, is the
    earliest time worth trying (an operator-fixable refusal, such as a token without access,
    waits an hour).
    """

    def __init__(
        self, message: str, *, retryable: bool = False, retry_at: datetime | None = None
    ) -> None:
        super().__init__(message)
        self.retryable = retryable
        self.retry_at = retry_at


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


_LINE_BREAKS = ("\n", "\r", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029")


class Hunk(_Model):
    """Replace `old` (lines starting at 1-based `start` in the base) with `new`.

    Lines carry no newline. A pure insert has `old == []` and inserts before `start`.
    """

    start: int = Field(ge=1)
    old: list[str]
    new: list[str]

    @field_validator("old", "new")
    @classmethod
    def _single_lines(cls, lines: list[str]) -> list[str]:
        for line in lines:
            if any(c in line for c in _LINE_BREAKS):
                raise ValueError("a line may not contain a line separator")
        return lines


class FileChange(_Model):
    path: str
    action: Literal["modify", "create"]
    hunks: list[Hunk]


class Change(_Model):
    repo: str
    base_commit: str = Field(pattern=r"^[0-9a-f]{40}$")
    files: list[FileChange]

    def changed_lines(self) -> int:
        """Added plus removed lines across every file."""
        return sum(len(h.old) + len(h.new) for f in self.files for h in f.hunks)

    def unified(self, base: Mapping[str, Sequence[str]] | None = None) -> str:
        """A unified diff for display only.

        Context (3 lines) comes from `base` (path to base lines) when the path is
        present; otherwise each hunk is shown without context.
        """
        parts: list[str] = []
        for f in self.files:
            old_name = "/dev/null" if f.action == "create" else f"a/{f.path}"
            lines = base.get(f.path) if base is not None and f.action == "modify" else None
            if lines is not None:
                parts.append(_with_context(f, old_name, lines))
            else:
                parts.append(_without_context(f, old_name))
        return "\n".join(p for p in parts if p) + ("\n" if parts else "")


def _header(old_name: str, f: FileChange) -> list[str]:
    return [f"--- {old_name}", f"+++ b/{f.path}"]


def _without_context(f: FileChange, old_name: str) -> str:
    out = _header(old_name, f)
    delta = 0
    for h in sorted(f.hunks, key=lambda h: h.start):
        old_start = h.start if h.old else h.start - 1
        new_start = h.start + delta if h.new else h.start + delta - 1
        out.append(f"@@ -{old_start},{len(h.old)} +{new_start},{len(h.new)} @@")
        out.extend(f"-{ln}" for ln in h.old)
        out.extend(f"+{ln}" for ln in h.new)
        delta += len(h.new) - len(h.old)
    return "\n".join(out)


def _with_context(f: FileChange, old_name: str, base: Sequence[str]) -> str:
    new = list(base)
    for h in sorted(f.hunks, key=lambda h: h.start, reverse=True):
        new[h.start - 1 : h.start - 1 + len(h.old)] = h.new
    diff = difflib.unified_diff(
        list(base), new, fromfile=old_name, tofile=f"b/{f.path}", n=3, lineterm=""
    )
    return "\n".join(diff)


class PullRequestDraft(_Model):
    repo: str
    upstream: str
    fork: str
    base_branch: str
    branch: str
    title: str = Field(max_length=72)
    body: str
    change: Change
    marker: str


class OpenedPr(_Model):
    number: int
    url: str
    head: str


class PullRequestExistsError(Exception):
    """Raised by `open_draft_pr` when the host refused the pull request because it already
    exists (an earlier attempt opened it): `pr` is that pull request."""

    def __init__(self, pr: OpenedPr) -> None:
        super().__init__(f"pull request already exists: {pr.url}")
        self.pr = pr


class CodeHostWriter(Protocol):
    def find_pr(self, draft: PullRequestDraft) -> OpenedPr | None: ...

    def open_draft_pr(self, draft: PullRequestDraft) -> OpenedPr: ...
