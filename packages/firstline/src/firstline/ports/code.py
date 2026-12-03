"""The read-only code reader port used by the investigate lane.

Guarantees every implementation gives:

- Read-only: nothing here can modify a repository.
- Catalog only: `repo` is a catalog name; anything else raises `UnknownRepoError`.
- Redacted: snippets, slices and commit subjects never carry secret values.
- Paths, shas and dates are returned verbatim (never rewritten or redacted).
- Every error message is safe to show to the model (no URLs, no stderr).

A `SnapshotExporter` writes the same redacted view of a repo to a local directory (one
file per visible text file, line for line), for tools that only read plain files.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Annotated, Literal, Protocol

from pydantic import AfterValidator, BaseModel, ConfigDict, Field


def _tz_aware(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("date must be timezone-aware")
    return value


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class RepoMatch(BaseModel):
    """A repos.yaml entry's `match` block: case signals that select the repo for investigation.

    Shared by the code catalog and the investigate lane, so both read the same repos.yaml.
    """

    model_config = ConfigDict(extra="forbid")

    routes: list[str] = Field(default_factory=lambda: list[str]())
    labels: list[str] = Field(default_factory=lambda: list[str]())
    components: list[str] = Field(default_factory=lambda: list[str]())
    keywords: list[str] = Field(default_factory=lambda: list[str]())


class RepoInfo(_Model):
    name: str
    description: str
    default_branch: str


class CodeHit(_Model):
    path: str
    line: int = Field(ge=1)
    snippet: str


class CodeSlice(_Model):
    path: str
    commit: str
    start_line: int
    end_line: int
    total_lines: int
    text: str
    truncated: bool


class CommitInfo(_Model):
    sha: str
    date: Annotated[datetime, AfterValidator(_tz_aware)]
    subject: str
    files: tuple[str, ...]
    files_total: int


SkipReason = Literal[
    "denied",
    "excluded",
    "symlink",
    "not_a_file",
    "unsafe_path",
    "too_large",
    "binary",
    "redaction_failed",
    "unwritable",
    "over_total_cap",
]


class SkippedPath(_Model):
    path: str
    reason: SkipReason


class SnapshotInfo(_Model):
    repo: str
    commit: str
    repo_dir: Path  # <root>/<repo>
    files: tuple[str, ...]  # repo-relative, sorted, written
    file_count: int
    total_bytes: int  # bytes written
    skipped: tuple[SkippedPath, ...]  # listed up to 1000
    skipped_total: int
    truncated: bool
    truncated_reason: Literal["size", "time"] | None


class CodeReaderError(Exception):
    """Base class for every error a code reader raises."""


class UnknownRepoError(CodeReaderError):
    """The repo is not in the catalog."""


class InvalidRequestError(CodeReaderError):
    """The request itself is malformed (bad query, glob or range)."""


class PathNotAllowedError(CodeReaderError):
    """The path is unsafe, denied or otherwise not visible."""


class PathNotFoundError(CodeReaderError):
    """The path does not exist at the pinned commit."""


class QueryTimeoutError(CodeReaderError):
    """The search exceeded its deadline."""


class RepoUnavailableError(CodeReaderError):
    """The repo mirror is missing, empty or unreadable."""


class CodeReader(Protocol):
    def repos(self) -> list[RepoInfo]: ...

    def search(
        self,
        repo: str,
        query: str,
        *,
        regex: bool = False,
        path_glob: str | None = None,
        max_hits: int = 20,
    ) -> list[CodeHit]: ...

    def read(
        self,
        repo: str,
        path: str,
        start_line: int = 1,
        end_line: int | None = None,
    ) -> CodeSlice: ...

    def list_paths(
        self,
        repo: str,
        glob: str | None = None,
        *,
        max_paths: int = 200,
    ) -> list[str]: ...

    def recent_changes(
        self,
        repo: str,
        path: str | None = None,
        *,
        since: datetime | None = None,
        max_commits: int = 20,
    ) -> list[CommitInfo]: ...


class SnapshotExporter(Protocol):
    """Writes a redacted, line-preserving copy of a catalog repo to `<root>/<repo>/`.

    The same rules as `CodeReader.read` decide what is written, at the catalog commit:
    denied, excluded, symlinked, non-file, unclean-path, oversized, binary and
    unredactable entries are left out and listed in `skipped`, as are names the
    destination filesystem cannot hold (`unwritable`). A listed path that is not clean
    is escaped to one line of printable ASCII. Each written file has exactly its
    source's lines (CRLF becomes LF), so line numbers cited from the copy hold in the
    repo. `<root>/<repo>` must not exist yet; files end up `0444` and directories
    `0555`. `ref` is None or the full sha of the catalog commit.
    """

    def export_snapshot(
        self,
        repo: str,
        root: Path,
        *,
        ref: str | None = None,
        max_total_bytes: int = 256 * 1024 * 1024,
    ) -> SnapshotInfo: ...


@dataclass(frozen=True)
class RealFile:
    """A file's raw bytes at a commit, and whether git marks it executable. The bytes are
    real (unredacted): they never appear in a repr, a log line or an error."""

    data: bytes = field(repr=False)
    executable: bool


class RealCodeReader(Protocol):
    """Reads the real (unredacted) tree of a catalog repo at a pinned commit.

    For the fix lane's own checks only: nothing it returns may reach a model. A denied
    path raises `PathNotAllowedError`; a commit the mirror does not hold raises
    `RepoUnavailableError`.
    """

    def real_file(
        self, repo: str, commit: str, path: str, *, max_bytes: int | None = None
    ) -> RealFile | None:
        """The file's bytes at `commit`, or None when no regular file is at `path`.

        With `max_bytes`, a file larger than that is not read and None is returned.
        """
        ...

    def real_paths(self, repo: str, commit: str) -> frozenset[str]:
        """Every tree entry at `commit` (files, symlinks and submodules; skipped ones too)."""
        ...
