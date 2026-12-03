"""In-memory code backend and `FakeCodeReader` for tests.

`FakeCodeReader` is the production `GuardedCodeReader` over dict-held repos, so lane tests
get every real rule (deny-list, caps, redaction, timeouts). Repos are read live: changing a
`FakeRepo` after the reader is built is visible to the next call.
"""

from __future__ import annotations

import hashlib
import time
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from datetime import datetime

from firstline.connectors.code.catalog import RepoCatalog, RepoSpec
from firstline.connectors.code.guarded import (
    DEFAULT_LIMITS,
    CodeLimits,
    Entry,
    GuardedCodeReader,
    RawCommit,
    Snapshot,
)
from firstline.ports.code import QueryTimeoutError, RepoUnavailableError


@dataclass
class FakeRepo:
    spec: RepoSpec
    files: dict[str, bytes | str] = field(default_factory=lambda: dict[str, bytes | str]())
    symlinks: dict[str, str] = field(default_factory=lambda: dict[str, str]())
    commits: list[RawCommit] = field(default_factory=lambda: list[RawCommit]())  # newest first
    commit: str = "f" * 40
    synced: bool = True
    executable: set[str] = field(default_factory=lambda: set[str]())  # paths with mode 100755


def _as_bytes(content: bytes | str) -> bytes:
    return content.encode() if isinstance(content, str) else content


def _oid(data: bytes) -> str:
    return hashlib.sha1(data, usedforsecurity=False).hexdigest()


class InMemoryBackend:
    """A `CodeBackend` over `FakeRepo`s; blob ids are the sha1 of the content."""

    def __init__(self, repos: Sequence[FakeRepo]) -> None:
        self._repos = {repo.spec.name: repo for repo in repos}

    def _repo(self, spec: RepoSpec) -> FakeRepo:
        repo = self._repos.get(spec.name)
        if repo is None or not repo.synced:
            raise RepoUnavailableError(
                f"repo {spec.name!r} is not synced yet; run `firstline code sync`"
            )
        return repo

    def _objects(self, repo: FakeRepo) -> dict[str, bytes]:
        objects: dict[str, bytes] = {}
        for content in [*repo.files.values(), *repo.symlinks.values()]:
            data = _as_bytes(content)
            objects[_oid(data)] = data
        return objects

    def snapshot(self, spec: RepoSpec) -> Snapshot:
        repo = self._repo(spec)
        entries: dict[str, Entry] = {}
        for path, content in repo.files.items():
            data = _as_bytes(content)
            entries[path] = Entry(
                path=path,
                kind="file",
                size=len(data),
                oid=_oid(data),
                executable=path in repo.executable,
            )
        for path, target in repo.symlinks.items():
            data = target.encode()
            entries[path] = Entry(path=path, kind="symlink", size=len(data), oid=_oid(data))
        return Snapshot(commit=repo.commit, entries=entries)

    def tree_at(self, spec: RepoSpec, commit: str) -> Snapshot:
        """Only the repo's current commit is held."""
        snap = self.snapshot(spec)
        if commit != snap.commit:
            raise RepoUnavailableError(f"repo {spec.name!r} does not hold that commit")
        return snap

    def blob(self, spec: RepoSpec, oid: str) -> bytes:
        data = self._objects(self._repo(spec)).get(oid)
        if data is None:
            raise RepoUnavailableError(f"repo {spec.name!r} is missing an object")
        return data

    def blobs(
        self, spec: RepoSpec, entries: Sequence[Entry], deadline: float
    ) -> Iterator[tuple[Entry, bytes]]:
        objects = self._objects(self._repo(spec))
        for entry in entries:
            if time.monotonic() > deadline:
                raise QueryTimeoutError("search deadline passed")
            data = objects.get(entry.oid)
            if data is None:
                raise RepoUnavailableError(f"repo {spec.name!r} is missing an object")
            yield entry, data

    def files_containing(
        self, spec: RepoSpec, commit: str, literal: str, deadline: float
    ) -> set[str] | None:
        """No prefilter: every candidate file is scanned."""
        return None

    def log(
        self,
        spec: RepoSpec,
        commit: str,
        path: str | None,
        since: datetime | None,
        limit: int,
    ) -> list[RawCommit]:
        out: list[RawCommit] = []
        for raw in self._repo(spec).commits:
            if len(out) >= limit:
                break
            if path is not None and not any(
                f == path or f.startswith(path + "/") for f in raw.files
            ):
                continue
            if since is not None and raw.date < since:
                continue
            out.append(raw)
        return out


class FakeCodeReader(GuardedCodeReader):
    """`GuardedCodeReader` over an `InMemoryBackend`; the catalog is built from the specs."""

    def __init__(
        self,
        repos: Sequence[FakeRepo],
        *,
        redaction_secret: bytes = b"fake-code-reader",
        limits: CodeLimits = DEFAULT_LIMITS,
    ) -> None:
        catalog = RepoCatalog(repos=tuple(repo.spec for repo in repos))
        super().__init__(
            catalog, InMemoryBackend(repos), redaction_secret=redaction_secret, limits=limits
        )
