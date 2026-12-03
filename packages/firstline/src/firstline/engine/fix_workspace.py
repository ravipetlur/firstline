"""The fix lane's scratch workspace and the map of lines the agent may change.

The agent edits a scratch copy of the redacted code snapshot. `CleanMap` knows which lines
are clean (the snapshot line equals the real line), and `Workspace` applies every edit to a
copy of the file text first, re-checks the whole change with `check_change`, and only then
writes the file. The change is always the snapshot against the scratch tree, never a log of
operations, so an edit that is undone leaves no trace. A refusal names a path or protected
line numbers; it never echoes file content.
"""

from __future__ import annotations

import os
import shutil
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from pydantic import ValidationError

from firstline.connectors.code.guarded import DEFAULT_LIMITS
from firstline.connectors.code.paths import normalize_path
from firstline.connectors.code.text import is_binary, split_lines
from firstline.engine.fix_rules import PathRules, check_change, hunks
from firstline.ports.agent import ToolError
from firstline.ports.code import (
    PathNotAllowedError,
    RealCodeReader,
    SnapshotInfo,
)
from firstline.ports.codehost import Change, FileChange, Hunk

_REPLACEMENT = "�"
_BOM = "﻿"
_MAX_MESSAGE = 1000


def _snapshot_lines(data: bytes) -> list[str]:
    """A snapshot file's lines as the exporter wrote them (LF, trailing CRs gone)."""
    return [line.rstrip("\r") for line in split_lines(data.decode("utf-8", errors="replace"))]


@dataclass(frozen=True)
class CleanMap:
    """Which snapshot lines equal the real file's lines (and so may change).

    Fails closed: a path the snapshot does not hold, or a line number outside the file, is
    protected.
    """

    _clean: Mapping[str, tuple[bool, ...]]

    @classmethod
    def build(cls, snapshot: SnapshotInfo, real: RealCodeReader) -> CleanMap:
        clean: dict[str, tuple[bool, ...]] = {}
        for path in snapshot.files:
            redacted = _snapshot_lines((snapshot.repo_dir / path).read_bytes())
            clean[path] = _clean_flags(redacted, _real_text(snapshot, real, path))
        return cls(clean)

    def is_protected(self, path: str, line: int) -> bool:
        flags = self._clean.get(path)
        if flags is None or not 1 <= line <= len(flags):
            return True
        return not flags[line - 1]

    def protected_lines(self, path: str) -> list[int]:
        """The protected line numbers of a snapshot file ([] for a path it does not hold)."""
        flags = self._clean.get(path, ())
        return [n for n, ok in enumerate(flags, start=1) if not ok]


def _real_text(snapshot: SnapshotInfo, real: RealCodeReader, path: str) -> str | None:
    """The real file decoded as the exporter decodes it, or None when it cannot be read."""
    try:
        file = real.real_file(snapshot.repo, snapshot.commit, path)
    except PathNotAllowedError:
        return None  # protected; unavailable or timeout errors propagate
    if file is None:
        return None
    return file.data.decode("utf-8", errors="replace")


def _clean_flags(redacted: list[str], real_text: str | None) -> tuple[bool, ...]:
    """One flag per redacted line: True when the real line is the same text."""
    if real_text is None:
        return (False,) * len(redacted)
    bom = real_text.startswith(_BOM)
    real = [line.rstrip("\r") for line in split_lines(real_text.removeprefix(_BOM))]
    if len(real) != len(redacted):
        return (False,) * len(redacted)
    flags = [r == s and _REPLACEMENT not in r for r, s in zip(real, redacted, strict=True)]
    if bom and flags:
        flags[0] = False
    return tuple(flags)


class Workspace:
    """A scratch copy of the snapshot that the agent edits, and the change it amounts to."""

    def __init__(
        self,
        snapshot: SnapshotInfo,
        scratch_root: Path,
        *,
        clean: CleanMap,
        rules: PathRules,
        real_paths: frozenset[str],
        max_files: int,
        max_changed_lines: int,
        originals: frozenset[str],
        max_binary_bytes: int = DEFAULT_LIMITS.max_file_bytes,
    ) -> None:
        self._max_binary_bytes = max_binary_bytes
        self._snapshot = snapshot
        self.scratch_root = scratch_root
        self._clean = clean
        self._rules = rules
        self._real_paths = real_paths
        self._max_files = max_files
        self._max_changed_lines = max_changed_lines
        self._originals = originals
        self._files = frozenset(snapshot.files)
        self._base: dict[str, list[str]] = {}
        self._touched: set[str] = set()
        self._created: set[str] = set()

    @classmethod
    def create(
        cls,
        snapshot: SnapshotInfo,
        scratch_root: Path,
        *,
        clean: CleanMap,
        rules: PathRules,
        real_paths: frozenset[str],
        max_files: int,
        max_changed_lines: int,
        originals: frozenset[str],
        max_binary_bytes: int = DEFAULT_LIMITS.max_file_bytes,
    ) -> Workspace:
        """Copy `snapshot.repo_dir` to `<scratch_root>/<repo>` (dirs 0700, files 0600)."""
        scratch_root.mkdir(parents=True, exist_ok=True)
        os.chmod(scratch_root, 0o700)
        dest = scratch_root / snapshot.repo
        dest.mkdir(mode=0o700)
        os.chmod(dest, 0o700)
        for src_dir, dirs, names in os.walk(snapshot.repo_dir):
            rel = Path(src_dir).relative_to(snapshot.repo_dir)
            for name in dirs:
                target = dest / rel / name
                if (Path(src_dir) / name).is_symlink():
                    continue
                target.mkdir(mode=0o700)
                os.chmod(target, 0o700)
            for name in names:
                source = Path(src_dir) / name
                if source.is_symlink() or not source.is_file():
                    continue
                target = dest / rel / name
                target.write_bytes(source.read_bytes())
                os.chmod(target, 0o600)
        return cls(
            snapshot,
            scratch_root,
            clean=clean,
            rules=rules,
            real_paths=real_paths,
            max_files=max_files,
            max_changed_lines=max_changed_lines,
            originals=originals,
            max_binary_bytes=max_binary_bytes,
        )

    @property
    def repo_dir(self) -> Path:
        return self.scratch_root / self._snapshot.repo

    # -- edits -------------------------------------------------------------------------

    def edit_file(self, path: str, old_text: str, new_text: str) -> str:
        """Replace the one place `old_text` occurs in `path` with `new_text`."""
        path = self._known_path(path)
        if not old_text:
            raise ToolError("old_text must not be empty")
        old_text, new_text = _lf(old_text), _lf(new_text)
        current = self._read(path)
        count = current.count(old_text)
        if count == 0:
            raise ToolError("old_text was not found in the file; view it again and copy exactly")
        if count > 1:
            raise ToolError(
                f"old_text matches {count} places in the file; add surrounding lines to make "
                "it unique"
            )
        updated = current.replace(old_text, new_text, 1)
        self._commit(path, updated, create=False)
        return f"edited {path}"

    def create_file(self, path: str, content: str) -> str:
        """Add a new file; refused when the path exists in the repo or the scratch tree."""
        clean_path = _clean_path(path)
        if clean_path in self._files or clean_path in self._created:
            raise ToolError(f"{clean_path} already exists; use edit_file")
        folded = clean_path.casefold()
        if any(p.casefold() == folded for p in (*self._files, *self._created)):
            raise ToolError(f"{clean_path} collides with an existing file name")
        target = self.repo_dir / clean_path
        parents = [self.repo_dir / p for p in _parents(clean_path)]
        if any(p.exists() and not p.is_dir() for p in parents):
            raise ToolError(f"a parent of {clean_path} is a file")
        if target.exists():
            raise ToolError(f"{clean_path} is a directory")
        text = _lf(content)
        if text and not text.endswith("\n"):
            text += "\n"
        self._commit(clean_path, text, create=True)
        return f"created {clean_path}"

    def _known_path(self, path: str) -> str:
        clean_path = _clean_path(path)
        if clean_path not in self._files and clean_path not in self._created:
            raise ToolError(f"{clean_path} is not a file in the code snapshot")
        return clean_path

    def _read(self, path: str) -> str:
        return (self.repo_dir / path).read_bytes().decode("utf-8", errors="replace")

    def _base_lines(self, path: str) -> list[str]:
        lines = self._base.get(path)
        if lines is None:
            lines = _snapshot_lines((self._snapshot.repo_dir / path).read_bytes())
            self._base[path] = lines
        return lines

    def _file_change(self, path: str, text: str) -> FileChange | None:
        """The change `text` makes to `path` against the snapshot, or None when none."""
        lines = _scratch_lines(text)
        if path in self._created:
            return FileChange(
                path=path,
                action="create",
                hunks=[Hunk(start=1, old=[], new=lines)] if lines else [],
            )
        found = hunks(self._base_lines(path), lines)
        return FileChange(path=path, action="modify", hunks=found) if found else None

    def _build_change(self, overrides: Mapping[str, str]) -> Change:
        files: list[FileChange] = []
        for path in sorted(self._touched | set(overrides)):
            text = overrides[path] if path in overrides else self._read(path)
            file_change = self._file_change(path, text)
            if file_change is not None:
                files.append(file_change)
        return Change(repo=self._snapshot.repo, base_commit=self._snapshot.commit, files=files)

    def _commit(self, path: str, text: str, *, create: bool) -> None:
        """Check the whole change with `text` in place, then write the file."""
        if create:
            self._created.add(path)
        try:
            try:
                candidate = self._build_change({path: text})
            except ValidationError:
                raise ToolError(
                    "the edit puts a line-separator character (such as a form feed or "
                    "U+2028) in a changed line"
                ) from None
            reasons = check_change(
                candidate,
                protected=self._clean.is_protected,
                rules=self._rules,
                real_paths=self._real_paths,
                max_files=self._max_files,
                max_changed_lines=self._max_changed_lines,
                originals=self._originals,
            )
            if reasons:
                raise ToolError(_short("; ".join(reasons)))
            self._write(path, text)
            self._touched.add(path)
        finally:
            if create and path not in self._touched:
                self._created.discard(path)

    def _write(self, path: str, text: str) -> None:
        target = self.repo_dir / path
        for parent in reversed([self.repo_dir / p for p in _parents(path)]):
            if not parent.exists():
                parent.mkdir(mode=0o700)
                os.chmod(parent, 0o700)
        target.write_bytes(text.encode("utf-8"))
        os.chmod(target, 0o600)

    # -- results -----------------------------------------------------------------------

    def change(self) -> Change:
        """The change from the snapshot to the scratch tree (files back to original drop out)."""
        return self._build_change({})

    def view_diff(self) -> str:
        diff = self.change().unified(
            {p: self._base_lines(p) for p in self._files if p in self._touched}
        )
        return diff or "no changes yet"

    def test_tree(self, dest: Path, real: RealCodeReader) -> Path:
        """`<dest>/<repo>`: the scratch tree plus the real tree's binary files.

        Candidates are the real tree's paths that are not snapshot files, whatever the
        snapshot's (capped) skip list says. Each must be a clean path, readable through
        `real_file` (denied and excluded paths are refused there), no larger than
        `max_binary_bytes` (checked against the tree's size before the blob is read) and
        binary in its real bytes. `dest` is created `0700`; the tree is world read/write so
        a container user can run in it.
        """
        dest.mkdir(parents=True, exist_ok=True)
        os.chmod(dest, 0o700)
        tree = dest / self._snapshot.repo
        if tree.exists():
            shutil.rmtree(tree)
        shutil.copytree(self.repo_dir, tree, symlinks=True)
        candidates = real.real_paths(self._snapshot.repo, self._snapshot.commit) - self._files
        for path in sorted(candidates):
            self._add_binary(tree, real, path)
        _open_up(tree)
        return tree

    def _add_binary(self, tree: Path, real: RealCodeReader, path: str) -> None:
        try:
            if normalize_path(path) != path:
                return
            file = real.real_file(
                self._snapshot.repo, self._snapshot.commit, path, max_bytes=self._max_binary_bytes
            )
        except PathNotAllowedError:
            return
        if file is None or not is_binary(file.data):
            return
        target = tree / path
        if target.exists() or any(
            (tree / p).exists() and not (tree / p).is_dir() for p in _parents(path)
        ):
            return
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(file.data)
        if file.executable:
            os.chmod(target, 0o755)


def _open_up(tree: Path) -> None:
    """`a+rwX` on the whole tree."""
    for current, dirs, names in os.walk(tree):
        os.chmod(current, 0o777)
        for name in dirs:
            os.chmod(Path(current) / name, 0o777)
        for name in names:
            target = Path(current) / name
            mode = stat.S_IMODE(target.lstat().st_mode)
            os.chmod(target, mode | 0o666 | ((mode & 0o111) and 0o111))


def _lf(text: str) -> str:
    return text.replace("\r\n", "\n")


def _scratch_lines(text: str) -> list[str]:
    return split_lines(text)


def _parents(path: str) -> list[str]:
    parts = path.split("/")
    return ["/".join(parts[:i]) for i in range(1, len(parts))]


def _clean_path(path: str) -> str:
    try:
        clean = normalize_path(path)
    except PathNotAllowedError:
        raise ToolError("path is not a clean repo-relative path") from None
    if clean != path:
        raise ToolError("path is not a clean repo-relative path")
    return clean


def _short(message: str) -> str:
    return message if len(message) <= _MAX_MESSAGE else message[: _MAX_MESSAGE - 3] + "..."
