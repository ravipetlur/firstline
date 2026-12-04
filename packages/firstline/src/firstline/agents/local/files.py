"""Firstline's own Read, Grep and Glob, confined to a redacted snapshot or scratch tree.

They take the argument names of the SDK's built-ins (a subset of what the guard allows) and
run on the loop thread after `ToolGuard` has checked the call. Each still checks confinement
itself:

- A path is resolved with symlinks followed and must stay under the resolved root, so a
  symlink never leads out. Paths on the code reader's secret deny list are refused, as the
  path is written and as it resolves. An absolute path's written form is what follows its
  shortest prefix that is the root directory, which may spell the root unresolved (/var
  for /private/var on macOS); an absolute path with no such prefix is refused. Only regular
  files are read, opened without following a final symlink.
- Directory walks (Grep, Glob) use `os.scandir` and never follow a symlink. They stop at the
  deadline with a note.
- A key outside the tool's arguments is refused. A null is an absent argument; a wrongly
  typed number is the default and an out-of-range one is clamped; other wrong values raise
  `ToolError`.
- A `ToolError` is fixed text: it never holds file content or the model's argument values.
  Names the model sent are echoed only when they are arguments of the SDK's built-ins.

Line numbers are those of `safety.textfile.split_lines` (CRLF stripped, a leading BOM
dropped, no line for a final newline), which is what the investigate evidence check counts.
"""

from __future__ import annotations

import os
import stat
import time
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path, PurePosixPath
from typing import Any

import regex as rx

from firstline.llm.converse import ToolSpec
from firstline.ports.agent import ToolError
from firstline.ports.code import InvalidRequestError, PathNotAllowedError
from firstline.safety.paths import (
    CONTROL_RE,
    glob_match,
    is_denied,
    normalize_path,
    validate_glob,
)
from firstline.safety.regexcheck import check_regex
from firstline.safety.textfile import decode, is_binary, split_lines

__all__ = [
    "FILE_TOOL_SPECS",
    "GLOB_MAX",
    "GREP_CONTEXT_MAX",
    "GREP_DEADLINE_S",
    "GREP_HEAD_LIMIT",
    "GREP_HEAD_LIMIT_MAX",
    "GREP_MAX_FILE_BYTES",
    "LINE_MAX_CHARS",
    "PATTERN_MAX_CHARS",
    "READ_MAX_BYTES",
    "READ_MAX_LINES",
    "FileTools",
]

READ_MAX_LINES = 2000
LINE_MAX_CHARS = 2000
GREP_DEADLINE_S = 10.0
GREP_MAX_FILE_BYTES = 2_000_000
GREP_HEAD_LIMIT = 100
GREP_HEAD_LIMIT_MAX = 500
GREP_CONTEXT_MAX = 10
GLOB_MAX = 200
PATTERN_MAX_CHARS = 1000
# Read decodes a whole file to number it; a larger file is refused rather than loaded.
READ_MAX_BYTES = 20_000_000

_LINE_CUT = "…[line cut]"
_NOTE_ROOM = 120  # characters kept free for a closing note
_TIME_NOTE = "[search stopped at the time limit; results are partial]"
_OUTPUT_MODES = ("files_with_matches", "content", "count")
# Arguments of the SDK's built-ins: the only names an error may repeat.
_KNOWN_ARGS = frozenset(
    {
        "file_path",
        "offset",
        "limit",
        "pages",
        "pattern",
        "path",
        "glob",
        "type",
        "output_mode",
        "-A",
        "-B",
        "-C",
        "context",
        "-n",
        "-i",
        "head_limit",
        "multiline",
    }
)
_READ_ARGS = frozenset({"file_path", "offset", "limit"})
_GREP_ARGS = frozenset({"pattern", "path", "glob", "output_mode", "context", "head_limit"})
_GLOB_ARGS = frozenset({"pattern", "path"})

_NOT_ALLOWED = "path is outside the working tree or not allowed"


def _schema(properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
    }


FILE_TOOL_SPECS: tuple[ToolSpec, ToolSpec, ToolSpec] = (
    ToolSpec(
        "Read",
        "Read a text file with numbered lines. Long files are read in parts: pass offset "
        "(first line, from 1) and limit (at most 2000 lines).",
        _schema(
            {
                "file_path": {"type": "string", "description": "Path of the file."},
                "offset": {"type": "integer", "minimum": 1},
                "limit": {"type": "integer", "minimum": 1, "maximum": READ_MAX_LINES},
            },
            ["file_path"],
        ),
    ),
    ToolSpec(
        "Grep",
        "Search file contents with a regular expression (write (?i) at the start to ignore "
        "case). output_mode is files_with_matches (default), content (path:line:text, with "
        "context lines either side) or count.",
        _schema(
            {
                "pattern": {"type": "string", "description": "Regular expression."},
                "path": {"type": "string", "description": "File or directory to search."},
                "glob": {"type": "string", "description": "Only search files matching this."},
                "output_mode": {"type": "string", "enum": list(_OUTPUT_MODES)},
                "context": {"type": "integer", "minimum": 0, "maximum": GREP_CONTEXT_MAX},
                "head_limit": {"type": "integer", "minimum": 1, "maximum": GREP_HEAD_LIMIT_MAX},
            },
            ["pattern"],
        ),
    ),
    ToolSpec(
        "Glob",
        "List files by glob pattern. A pattern without / matches file names at any depth; "
        "** spans directories.",
        _schema(
            {
                "pattern": {"type": "string", "description": "Glob pattern, e.g. **/*.py."},
                "path": {"type": "string", "description": "Directory to search."},
            },
            ["pattern"],
        ),
    ),
)


def _int(value: object, default: int, low: int, high: int) -> int:
    """An integer argument: absent, null or wrongly typed is `default`; else clamped."""
    if isinstance(value, bool) or not isinstance(value, int):
        return default
    return max(low, min(high, value))


def _text(args: Mapping[str, object], key: str, *, required: bool = False) -> str | None:
    """A string argument. Null is absent; an empty string is absent unless required."""
    value = args.get(key)
    if value is None:
        if required:
            raise ToolError(f"{key} is required")
        return None
    if not isinstance(value, str):
        raise ToolError(f"{key} must be a string")
    if not value:
        if required:
            raise ToolError(f"{key} is required")
        return None
    return value


def _check_keys(args: Mapping[str, object], allowed: frozenset[str]) -> None:
    for key in args:
        if key in allowed:
            continue
        if key in _KNOWN_ARGS:
            raise ToolError(f"unexpected argument {key}")
        raise ToolError("unexpected argument")


def _shown(rel: str) -> str:
    """A root-relative path that is safe to put on one output line."""
    if CONTROL_RE.search(rel) or not _encodable(rel):
        return rel.encode("unicode_escape").decode("ascii")
    return rel


def _encodable(text: str) -> bool:
    try:
        text.encode()
    except UnicodeEncodeError:
        return False
    return True


def _cut(line: str) -> str:
    return line if len(line) <= LINE_MAX_CHARS else line[:LINE_MAX_CHARS] + _LINE_CUT


# One Grep output line: its head ("path:n:" for a match line, "path-n-" for a context line),
# its text, and whether it is a match line.
type _Row = tuple[str, str, bool]


def _fit(group: list[_Row], room: int) -> tuple[list[str], bool]:
    """The lines of one Grep group that fit in `room` characters, line breaks included, and
    whether the group was cut.

    A cut group ends at its last match line that fits, so context never shows without its
    match. When no match line fits after the context before it, the group is its first
    match line alone, cut to fit if need be, or nothing when not even its head fits.
    """
    lines = [head + text for head, text, _match in group]
    count = 0
    used = 0
    for line in lines:
        if used + len(line) + 1 > room:
            break
        used += len(line) + 1
        count += 1
    if count == len(lines):
        return lines, False
    matches = [index for index, (_head, _text, match) in enumerate(group) if match]
    shown = [index for index in matches if index < count]
    if shown:
        return lines[: shown[-1] + 1], True
    if not matches:
        return [], True
    head, line = group[matches[0]][0], lines[matches[0]]
    if len(line) + 1 <= room:
        return [line], True
    width = room - 1 - len(_LINE_CUT)
    if width < len(head):
        return [], True
    return [line[:width] + _LINE_CUT], True


def _open_regular(path: str) -> int | None:
    """A read-only descriptor for a regular file, never through a final symlink, else None."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            return None
    except OSError:
        os.close(fd)
        return None
    return fd


def _read_bytes(path: str, limit: int) -> bytes | None:
    """At most `limit` + 1 bytes of a regular file, or None when it cannot be opened."""
    fd = _open_regular(path)
    if fd is None:
        return None
    with os.fdopen(fd, "rb") as handle:
        return handle.read(limit + 1)


class FileTools:
    """Read, Grep and Glob over one tree. `max_chars` bounds every answer, and
    `grep_deadline_s` (on `clock`) the time of each Grep and each Glob."""

    def __init__(
        self,
        root: Path,
        *,
        max_chars: int,
        grep_deadline_s: float = GREP_DEADLINE_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._root = root.resolve()
        self._max_chars = max_chars
        self._deadline_s = grep_deadline_s
        self._clock = clock

    # --- paths -----------------------------------------------------------------------------

    def _resolve(self, given: str) -> tuple[Path, str]:
        """The resolved path and its root-relative form ("" for the root itself).

        Refuses a path that resolves outside the root, or whose written or resolved form
        names a deny-listed segment. A relative path and an absolute one alike are checked as
        written, so a symlinked directory in either is checked by its own name and by its
        target's.
        """
        try:
            if Path(given).is_absolute():
                rel_given = self._written(given)
            else:
                rel_given = normalize_path(given)
            resolved = (self._root / rel_given).resolve()
            rel = resolved.relative_to(self._root).as_posix()
        except (OSError, ValueError, RuntimeError, PathNotAllowedError):
            raise ToolError(_NOT_ALLOWED) from None
        rel = "" if rel == "." else rel
        if (rel_given and is_denied(rel_given)) or (rel and is_denied(rel)):
            raise ToolError(_NOT_ALLOWED)
        return resolved, rel

    def _written(self, given: str) -> str:
        """An absolute path's written form relative to the root ("" for the root itself).

        The root is the shortest prefix of the path that is the root directory, so it may be
        spelled unresolved (/var for /private/var on macOS). The rest is normalized as a
        relative path is. Raises `PathNotAllowedError` when no prefix is the root.
        """
        parts = [part for part in given.split("/") if part not in ("", ".")]
        root = os.stat(self._root)
        for index in range(len(parts) + 1):
            try:
                prefix = os.stat("/" + "/".join(parts[:index]))
            except (OSError, ValueError):
                break
            if os.path.samestat(prefix, root):
                rest = "/".join(parts[index:])
                return normalize_path(rest) if rest else ""
            if not stat.S_ISDIR(prefix.st_mode):
                break
        raise PathNotAllowedError("path is not under the root")

    def _file(self, given: str) -> tuple[Path, str]:
        path, rel = self._resolve(given)
        if not rel or not path.is_file():
            raise ToolError("not a readable file")
        return path, rel

    def _base(self, args: Mapping[str, object]) -> tuple[Path, str]:
        """The search path of Grep and Glob (the root when absent)."""
        given = _text(args, "path")
        if given is None:
            return self._root, ""
        path, rel = self._resolve(given)
        if not path.exists():
            raise ToolError("path not found")
        return path, rel

    def _walk(self, base: Path, base_rel: str, deadline: float) -> Iterator[tuple[str, str, int]]:
        """Regular files under `base` as (absolute path, root-relative path, size), by name.

        Symlinks are neither followed nor listed; deny-listed names are skipped. Raises
        `TimeoutError` once the deadline passes, checked at every entry.
        """
        stack: list[tuple[str, str]] = [(str(base), base_rel)]
        while stack:
            directory, rel_dir = stack.pop()
            try:
                with os.scandir(directory) as it:
                    entries = sorted(it, key=lambda e: e.name)
            except OSError:
                continue
            subdirs: list[tuple[str, str]] = []
            for entry in entries:
                if self._clock() >= deadline:
                    raise TimeoutError
                rel = f"{rel_dir}/{entry.name}" if rel_dir else entry.name
                try:
                    if entry.is_symlink() or is_denied(entry.name):
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        subdirs.append((entry.path, rel))
                    elif entry.is_file(follow_symlinks=False):
                        yield entry.path, rel, entry.stat(follow_symlinks=False).st_size
                except OSError:
                    continue
            stack.extend(reversed(subdirs))

    # --- Read ------------------------------------------------------------------------------

    def read(self, args: Mapping[str, object]) -> str:
        _check_keys(args, _READ_ARGS)
        given = _text(args, "file_path", required=True)
        assert given is not None
        offset = _int(args.get("offset"), 1, 1, 2**62)
        limit = _int(args.get("limit"), READ_MAX_LINES, 1, READ_MAX_LINES)
        path, _rel = self._file(given)
        data = _read_bytes(str(path), READ_MAX_BYTES)
        if data is None:
            raise ToolError("not a readable file")
        if len(data) > READ_MAX_BYTES:
            raise ToolError("file is too large to read")
        if is_binary(data):
            raise ToolError("file is binary")
        lines = split_lines(decode(data))
        total = len(lines)
        if total == 0:
            return "[file is empty]"
        if offset > total:
            return f"[offset is past the end; the file has {total} lines]"
        out: list[str] = []
        used = 0
        budget = self._max_chars - _NOTE_ROOM
        last = offset - 1
        for number in range(offset, min(total, offset + limit - 1) + 1):
            row = f"{number:>6}\t{_cut(lines[number - 1])}"
            if used + len(row) + 1 > budget:
                if not out:  # even one line does not fit: show the front of it
                    room = max(0, budget - 8)
                    out.append(row[:room] + _LINE_CUT)
                    last = number
                break
            out.append(row)
            used += len(row) + 1
            last = number
        if last < total:
            out.append(
                f"[showing lines {offset}-{last} of {total}; "
                f"call Read with offset={last + 1} to read on]"
            )
        return "\n".join(out)

    # --- Grep ------------------------------------------------------------------------------

    def grep(self, args: Mapping[str, object]) -> str:
        _check_keys(args, _GREP_ARGS)
        pattern_text = _text(args, "pattern", required=True)
        assert pattern_text is not None
        if len(pattern_text) > PATTERN_MAX_CHARS:
            raise ToolError(f"pattern is longer than {PATTERN_MAX_CHARS} characters")
        mode = args.get("output_mode")
        if not isinstance(mode, str) or not mode:
            mode = "files_with_matches"
        if mode not in _OUTPUT_MODES:
            raise ToolError("output_mode must be files_with_matches, content or count")
        context = _int(args.get("context"), 0, 0, GREP_CONTEXT_MAX)
        head = _int(args.get("head_limit"), GREP_HEAD_LIMIT, 1, GREP_HEAD_LIMIT_MAX)
        glob_text = _text(args, "glob")
        try:
            glob = None if glob_text is None else validate_glob(glob_text)
            check_regex(pattern_text)
        except InvalidRequestError as exc:
            raise ToolError(str(exc)) from None
        try:
            pattern = rx.compile(pattern_text, cache_pattern=False)
        except (rx.error, ValueError, OverflowError, RecursionError):
            raise ToolError("pattern is not a valid regular expression") from None
        base, base_rel = self._base(args)

        deadline = self._clock() + self._deadline_s
        files = self._grep_candidates(base, base_rel, glob, deadline)
        groups: list[list[str]] = []
        stopped = ""
        matched = 0
        used = 0
        budget = self._max_chars - _NOTE_ROOM
        try:
            for abs_path, rel, size in files:
                if self._clock() >= deadline:
                    raise TimeoutError
                if size > GREP_MAX_FILE_BYTES:
                    continue
                data = _read_bytes(abs_path, GREP_MAX_FILE_BYTES)
                if data is None or len(data) > GREP_MAX_FILE_BYTES or is_binary(data):
                    continue
                lines = split_lines(decode(data))
                hits = self._matching_lines(pattern, lines, deadline, head - matched + 1, mode)
                if not hits:
                    continue
                more = len(hits) > head - matched if mode == "content" else matched >= head
                if more:
                    stopped = "head"
                    hits = hits[: head - matched]
                    if not hits:
                        break
                shown = _shown(rel)
                new: list[list[_Row]]
                if mode == "content":
                    new = self._render_groups(shown, lines, hits, context)
                    matched += len(hits)
                elif mode == "count":
                    new = [[("", f"{shown}:{len(hits)}", False)]]
                    matched += 1
                else:
                    new = [[("", shown, False)]]
                    matched += 1
                for group in new:  # fill the budget line by line, never drop a file whole
                    kept, cut = _fit(group, budget - used)
                    if kept:
                        groups.append(kept)
                        used += sum(len(line) + 1 for line in kept) + 3
                    if cut:
                        stopped = "size"
                        break
                if stopped == "size" or more:
                    break
        except TimeoutError:
            stopped = "time"
        if not groups and not stopped:
            return "No matches found."
        out: list[str] = []
        for index, group in enumerate(groups):
            if index and mode == "content" and context:
                out.append("--")
            out.extend(group)
        if stopped == "head":
            out.append(f"[stopped at head_limit={head}]")
        elif stopped == "time":
            out.append(_TIME_NOTE)
        elif stopped == "size":
            out.append("[stopped at the size limit; results are partial]")
        return "\n".join(out) if out else "No matches found."

    def _grep_candidates(
        self, base: Path, base_rel: str, glob: str | None, deadline: float
    ) -> Iterator[tuple[str, str, int]]:
        if not base.is_dir():
            if not base_rel:
                return
            fd_ok = _open_regular(str(base))
            if fd_ok is None:
                raise ToolError("not a readable file")
            os.close(fd_ok)
            if glob is None or glob_match(glob, PurePosixPath(base_rel).name):
                try:
                    yield str(base), base_rel, base.stat().st_size
                except OSError:
                    return
            return
        prefix = f"{base_rel}/" if base_rel else ""
        for abs_path, rel, size in self._walk(base, base_rel, deadline):
            if glob is None or glob_match(glob, rel[len(prefix) :]):
                yield abs_path, rel, size

    def _matching_lines(
        self,
        pattern: rx.Pattern[str],
        lines: list[str],
        deadline: float,
        room: int,
        mode: str,
    ) -> list[int]:
        """1-based numbers of matching lines (all of them for count; capped for the rest).

        Raises `TimeoutError` when the deadline passes during a search.
        """
        hits: list[int] = []
        for number, line in enumerate(lines, 1):
            left = deadline - self._clock()
            if left <= 0:
                raise TimeoutError
            if pattern.search(line, timeout=left) is not None:
                hits.append(number)
                if mode == "files_with_matches":
                    break
                if mode == "content" and len(hits) >= room:
                    break
        return hits

    @staticmethod
    def _render_groups(
        shown: str, lines: list[str], hits: list[int], context: int
    ) -> list[list[_Row]]:
        hit_set = set(hits)
        windows: list[list[int]] = []
        for number in hits:
            start, end = max(1, number - context), min(len(lines), number + context)
            if windows and start <= windows[-1][1] + 1:
                windows[-1][1] = max(windows[-1][1], end)
            else:
                windows.append([start, end])

        def row(n: int) -> _Row:
            mark = ":" if n in hit_set else "-"
            return f"{shown}{mark}{n}{mark}", _cut(lines[n - 1]), n in hit_set

        return [[row(n) for n in range(start, end + 1)] for start, end in windows]

    # --- Glob ------------------------------------------------------------------------------

    def glob(self, args: Mapping[str, object]) -> str:
        _check_keys(args, _GLOB_ARGS)
        pattern_text = _text(args, "pattern", required=True)
        assert pattern_text is not None
        try:
            pattern = validate_glob(pattern_text)
        except InvalidRequestError as exc:
            raise ToolError(str(exc)) from None
        base, base_rel = self._base(args)
        if not base.is_dir():
            raise ToolError("path is not a directory")
        deadline = self._clock() + self._deadline_s
        prefix = f"{base_rel}/" if base_rel else ""
        found: list[str] = []
        timed_out = False
        try:
            for _abs, rel, _size in self._walk(base, base_rel, deadline):
                if glob_match(pattern, rel[len(prefix) :]):
                    found.append(rel)
        except TimeoutError:
            timed_out = True
        if not found and not timed_out:
            return "No files found."
        found.sort()
        out: list[str] = []
        used = 0
        budget = self._max_chars - _NOTE_ROOM
        for rel in found[:GLOB_MAX]:
            line = _shown(rel)
            if used + len(line) + 1 > budget:
                break
            out.append(line)
            used += len(line) + 1
        if len(found) > len(out):
            out.append(f"[{len(found) - len(out)} more not shown]")
        if timed_out:
            out.append(_TIME_NOTE)
        return "\n".join(out)
