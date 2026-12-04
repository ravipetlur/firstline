"""Tool guard for an agent run: allowlist, path confinement, call cap, output redaction.

The SDK adapter calls `ToolGuard.pre` from a PreToolUse hook on every tool call and
`ToolGuard.post` from a PostToolUse hook on every result. This module must not import
`claude_agent_sdk`, so it is testable without the SDK. Neither method raises: any internal
error denies the call (`pre`) or withholds the output (`post`).

Profiles. The built-in tools are Read, Grep and Glob in every run. A `ToolProfile` adds the
run's MCP tools with their argument lists and rules: `INVESTIGATE_PROFILE` (the four
read-only tools of `AgentTools`), `SPEC_PROFILE` (the same object: drafting a fix spec is
read-only and uses the same tools) and `BUILD_PROFILE` (the four tools of `FixTools`:
`edit_file`, `create_file`, `run_tests`, `view_diff`). The root is the snapshot root, or the
scratch root for a build; "snapshot root" below means whichever root the guard was given.
These name the MCP tools as the Claude SDK does (`mcp__firstline__kb_search`). Firstline's
own loop offers the same tools by their bare names (`kb_search`), so its profiles
(`LOCAL_INVESTIGATE_PROFILE`, `LOCAL_SPEC_PROFILE`, the same object, and
`LOCAL_BUILD_PROFILE`) are derived from these by `bare_profile`, with every rule unchanged;
under them a prefixed name is not in the allowlist.

`pre` denies, in this order: every call once the run is aborted; a call when the checkpoint
(run on the first call, every 5th call, and when 60 s have passed since the last check)
returns False or raises, which also sets `aborted`; every call past `max_tool_calls` (denied
calls count too); a tool not in the profile's allowlist (exact name match); an argument the
tool does not take (per-tool lists; the MCP ones are fixed by the ports); a name argument
(`recent_changes.repo`, `logs_summarize.query_name`) that is missing or not a plain name
(`_NAME`, no ".."); and a path-like argument that fails the path rules below.

Path-like arguments are Read's `file_path`, `path` (Grep, Glob, `recent_changes`, and the
build's `edit_file` and `create_file`), Glob's `pattern` and Grep's `glob`. Each is denied
when it is not a string or is empty, or when its raw value or its NFKC form (so look-alikes
such as fullwidth dots, solidus or tilde are caught):
- is longer than MAX_PATH_CHARS;
- holds a control, format (invisible), surrogate, private-use, unassigned or line/paragraph
  separator character (this covers NUL), or starts or ends with whitespace;
- holds "..", "~", "$" or "`" anywhere ("~", "$" and "`" because some path layers expand
  them, and the guard must not guess which);
- has a Windows drive or UNC prefix or starts with "\\";
- is a Glob `pattern` or Grep `glob` holding "{" or "}": brace expansion can build ".." or
  an absolute path that no substring test sees ("{,}/etc/*", ".{.,}/*"), whatever glob
  backend the SDK uses. The reason asks the model for several plain globs instead;
- is a Grep `glob` holding whitespace or ",": the tool splits it into several globs, none of
  which would have been checked on its own;
- is an absolute Glob `pattern` or Grep `glob` (the tool glob-expands a pattern's absolute
  prefix, so resolving it literally proves nothing; the directory belongs in `path`), or an
  absolute `path` of a tool whose path is relative to a repo (the profile's
  `relative_paths`: `recent_changes`, `edit_file`, `create_file`), never to the host;
- holds a backslash, for a tool that writes the file it names (the profile's
  `write_paths`: `edit_file`, `create_file`), whose `path` is also required;
- cannot be resolved (a symlink loop) or does not resolve, with `Path.resolve(strict=False)`
  (which follows symlinks), under the resolved snapshot root (`is_relative_to`, a
  path-component comparison, so a sibling such as `<root>2/f` is outside).
An absolute `file_path` or `path` that resolves under the root is allowed (the SDK's Read
takes absolute paths). A relative one resolves against the root, except that Glob's
`pattern` and Grep's `glob` resolve against the call's search path.

A missing, null or empty `path` for Grep or Glob means the tool's working directory, which
the adapter sets to the snapshot root, so it is allowed and recorded as DEFAULT_PATH_SHAPE.
Read's `file_path`, Glob's `pattern` and a writing tool's `path` are required; other empty
paths are denied. A writing tool's `path` is relative to the repository, not the root, so
the guard proves only that it is a clean relative path that stays under the root; the tool
itself (`Workspace`) holds it to the repository and its fix path rules.

Directory searches (Glob, and Grep on anything but a regular file) cannot be checked file by
file. The first one scans the snapshot for symlinks that resolve outside it; if there is one
(or a directory cannot be listed), every directory search in the run is denied. Read and a
single-file Grep are checked exactly and are unaffected.

`post` truncates the raw output at the last line break within `max_tool_result_chars` (no
redaction detector matches across a line break, so a secret is never cut into an
undetectable prefix; a single over-long line is dropped whole), redacts it, cuts again if
the placeholders made it longer than the cap, and appends TRUNCATED_MARKER when anything was
cut. If redaction fails, or no allowed call is waiting for this result, it returns
WITHHELD_MARKER instead. A caller whose tool refused or failed passes `failed=True`: the
model still gets the tool's message, and the record keeps the fixed FAILED_REASON (still
`allowed`, since the guard allowed it), so the audit never reads as a call that returned
content.

Audit: `records` holds one ToolCallRecord per `pre` call (and one per unmatched `post`).
`arg_shape` keeps the argument keys and, as values: for path fields, the path relative to the
snapshot root when allowed, else the NFKC form of the value given; for names (repo, query
name, Grep output mode and type), the value when it is a plain identifier; for
other strings (search patterns, queries, commands) `<str len=N>`; for mappings
`<object keys=N>`; for lists `<list len=N>`; for anything else its type name. Strings are
escaped and cut to 120 characters. `result_chars` is the raw output length. Results are
matched to calls by the CLI's `tool_use_id` (a failed call gets no result, and parallel calls
of one tool may finish in any order); without an id, first-in, first-out per tool name. A
result whose id matches no allowed call of that tool waiting for one is withheld.

Not thread-safe: the SDK runs hooks on a single event loop.
"""

from __future__ import annotations

import os
import re
import unicodedata
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path, PurePosixPath, PureWindowsPath
from types import MappingProxyType
from typing import cast

from firstline.clock import utcnow
from firstline.ports.agent import AgentLimits, ToolCallRecord
from firstline.safety.redact import MAX_INPUT, Redactor

ALLOWED_BUILTINS = frozenset({"Read", "Grep", "Glob"})

# Arguments each built-in tool takes. Any other key is denied, so a new SDK argument fails
# closed (with its name in the reason) instead of slipping past the path rules. The MCP
# tools' lists are per profile (below).
_BUILTIN_ARGS: Mapping[str, frozenset[str]] = MappingProxyType(
    {
        "Read": frozenset({"file_path", "offset", "limit", "pages"}),
        "Grep": frozenset(
            {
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
                "offset",
                "multiline",
            }
        ),
        "Glob": frozenset({"pattern", "path"}),
    }
)
_REQUIRED = {"Read": "file_path", "Glob": "pattern"}
_SEARCH_TOOLS = frozenset({"Grep", "Glob"})
# Path-like fields per tool, besides `path`, which is checked for every tool that takes it.
_PATH_FIELDS = {"Read": ("file_path",), "Glob": ("pattern",), "Grep": ("glob",)}
# Recorded verbatim in arg_shape: names chosen from config or the tool schema, not content.
_VERBATIM_KEYS = frozenset({"repo", "query_name", "output_mode", "type"})

CHECKPOINT_EVERY_CALLS = 5
CHECKPOINT_INTERVAL = timedelta(seconds=60)
MAX_PATH_CHARS = 4096
TRUNCATED_MARKER = "\n[truncated]"
WITHHELD_MARKER = "[tool output withheld]"
DEFAULT_PATH_SHAPE = "<default: snapshot root>"
# The reason recorded for an allowed call whose tool refused (`ToolError`) or failed. Fixed
# text: the tool's own message reaches the model, never the record.
FAILED_REASON = "tool refused or failed"

_BAD_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"})
_EXPANDING_CHARS = ("~", "$", "`")
_PATTERN_FIELDS = frozenset({"pattern", "glob"})  # glob-expanded by the tool, not literal
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,119}")
_MAX_SHAPE_KEYS = 32
_MAX_SHAPE_CHARS = 120


@dataclass(frozen=True)
class GuardDecision:
    allow: bool
    reason: str | None


class _Denied(Exception):
    """A rule denied the call; the message is the reason shown to the model."""


@dataclass(frozen=True, eq=False)
class ToolProfile:
    """The MCP half of the allowlist for one kind of run (the built-ins are always the same).

    `mcp_args`: each MCP tool and the arguments it takes (its whole input schema).
    `name_args`: required arguments that must be plain names (`_NAME`).
    `relative_paths`: tools whose `path` is relative to a repository: an absolute one is denied.
    `write_paths`: tools whose `path` names the file they write: required, relative, and
    without a backslash. The tables are read-only, and profiles compare by identity.
    """

    name: str
    mcp_args: Mapping[str, frozenset[str]]
    name_args: Mapping[str, tuple[str, ...]]
    relative_paths: frozenset[str]
    write_paths: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        object.__setattr__(self, "mcp_args", MappingProxyType(dict(self.mcp_args)))
        object.__setattr__(self, "name_args", MappingProxyType(dict(self.name_args)))
        tools = frozenset(self.mcp_args)
        if tools & ALLOWED_BUILTINS:
            raise ValueError("a profile cannot redefine a built-in tool")
        for tool, fields in self.name_args.items():
            if tool not in tools or not set(fields) <= self.mcp_args[tool]:
                raise ValueError(f"name arguments of {tool} are not among its arguments")
        if not self.write_paths <= self.relative_paths:
            raise ValueError("a tool that writes a path must also take it as relative")
        for tool in self.relative_paths:
            if "path" not in self.mcp_args.get(tool, frozenset()):
                raise ValueError(f"{tool} takes no path")


INVESTIGATE_PROFILE = ToolProfile(
    name="investigate",
    # Fixed by `AgentTools` (ports/agent.py).
    mcp_args={
        "mcp__firstline__logs_summarize": frozenset({"query_name", "args", "window_hours"}),
        "mcp__firstline__recent_changes": frozenset({"repo", "path", "since_days"}),
        "mcp__firstline__kb_search": frozenset({"query"}),
        "mcp__firstline__similar_tickets": frozenset(),
    },
    # Repo and log query names come from config.
    name_args={
        "mcp__firstline__recent_changes": ("repo",),
        "mcp__firstline__logs_summarize": ("query_name",),
    },
    relative_paths=frozenset({"mcp__firstline__recent_changes"}),
)
# Drafting a fix spec is read-only and uses investigate's four tools.
SPEC_PROFILE = INVESTIGATE_PROFILE
_EDIT_FILE = "mcp__firstline__edit_file"
_CREATE_FILE = "mcp__firstline__create_file"
BUILD_PROFILE = ToolProfile(
    name="build",
    # Fixed by `FixTools` (ports/agent.py). `run_tests` takes no argument: the image and the
    # test command come from the repo's config, never from the model.
    mcp_args={
        _EDIT_FILE: frozenset({"path", "old_text", "new_text"}),
        _CREATE_FILE: frozenset({"path", "content"}),
        "mcp__firstline__run_tests": frozenset(),
        "mcp__firstline__view_diff": frozenset(),
    },
    name_args={},
    relative_paths=frozenset({_EDIT_FILE, _CREATE_FILE}),
    write_paths=frozenset({_EDIT_FILE, _CREATE_FILE}),
)
ALLOWED_MCP = frozenset(INVESTIGATE_PROFILE.mcp_args)

_MCP_PREFIX = "mcp__firstline__"  # how the Claude SDK names our in-process MCP tools


def bare_profile(profile: ToolProfile, *, name: str) -> ToolProfile:
    """`profile` with `mcp__firstline__` dropped from every table: the names Firstline's own loop
    offers the model (the ones the released prompts use). Every name must carry the prefix,
    so deriving twice fails instead of passing a profile through unchanged."""

    def bare(tool: str) -> str:
        if not tool.startswith(_MCP_PREFIX):
            raise ValueError(f"{tool!r} does not start with {_MCP_PREFIX}")
        return tool.removeprefix(_MCP_PREFIX)

    return ToolProfile(
        name=name,
        mcp_args={bare(tool): args for tool, args in profile.mcp_args.items()},
        name_args={bare(tool): fields for tool, fields in profile.name_args.items()},
        relative_paths=frozenset(bare(tool) for tool in profile.relative_paths),
        write_paths=frozenset(bare(tool) for tool in profile.write_paths),
    )


# Firstline's own loop: the same tables, by bare name. The SDK's tables are unchanged.
LOCAL_INVESTIGATE_PROFILE = bare_profile(INVESTIGATE_PROFILE, name="local_investigate")
LOCAL_SPEC_PROFILE = LOCAL_INVESTIGATE_PROFILE
LOCAL_BUILD_PROFILE = bare_profile(BUILD_PROFILE, name="local_build")


class ToolGuard:
    def __init__(
        self,
        root: Path,
        limits: AgentLimits,
        checkpoint: Callable[[], bool],
        clock: Callable[[], datetime] = utcnow,
        *,
        profile: ToolProfile = INVESTIGATE_PROFILE,
    ) -> None:
        try:
            resolved = root.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise ValueError(f"snapshot root does not exist: {root}") from exc
        if not resolved.is_dir():
            raise ValueError(f"snapshot root is not a directory: {root}")
        self._root = resolved
        self._profile = profile
        self._allowed = ALLOWED_BUILTINS | frozenset(profile.mcp_args)
        self._arg_keys: Mapping[str, frozenset[str]] = {**_BUILTIN_ARGS, **profile.mcp_args}
        self._limits = limits
        self._checkpoint = checkpoint
        self._clock = clock
        self._calls = 0
        self._last_check: datetime | None = None
        self._search_blocked: bool | None = None  # computed on the first directory search
        self._pending: dict[str, deque[int]] = {}  # tool name -> record indexes, in order
        self._pending_ids: dict[str, int] = {}  # tool_use_id -> record index
        self.records: list[ToolCallRecord] = []
        self.aborted = False

    @property
    def profile(self) -> ToolProfile:
        """The profile this guard enforces (fixed for the guard's life)."""
        return self._profile

    # --- PreToolUse ----------------------------------------------------------------------

    def pre(
        self, tool: str, tool_input: Mapping[str, object], tool_use_id: str | None = None
    ) -> GuardDecision:
        self._calls += 1
        shape: dict[str, str] = {}
        try:
            self._check(tool, tool_input, shape)
            reason = None
        except _Denied as denied:
            reason = str(denied)
        except Exception as exc:  # fail closed on any guard bug
            reason = f"guard error ({type(exc).__name__})"
        self.records.append(
            ToolCallRecord(
                tool=_clip(tool),
                arg_shape=shape,
                result_chars=0,
                allowed=reason is None,
                reason=reason,
            )
        )
        if reason is None:
            index = len(self.records) - 1
            self._pending.setdefault(tool, deque()).append(index)
            if tool_use_id is not None:
                self._pending_ids[tool_use_id] = index
        return GuardDecision(allow=reason is None, reason=reason)

    def _check(self, tool: str, tool_input: Mapping[str, object], shape: dict[str, str]) -> None:
        raw_input = cast(object, tool_input)  # the hook passes whatever JSON the model sent
        args = cast(Mapping[object, object], raw_input) if isinstance(raw_input, Mapping) else None
        if args is not None:
            shape.update(_shape(tool, args, self._allowed))
        self._run_checkpoint()  # before any other rule, so every call counts toward it
        if self._calls > self._limits.max_tool_calls:
            raise _Denied(f"tool call limit reached ({self._limits.max_tool_calls})")
        if tool not in self._allowed:
            raise _Denied(f"tool {_clip(tool)!r} is not allowed")
        if args is None:
            raise _Denied("tool input must be an object")
        for key in args:
            if not isinstance(key, str):
                raise _Denied("argument names must be strings")
            if key not in self._arg_keys[tool]:
                raise _Denied(f"unexpected argument {_clip(key)!r} for {tool}")
        str_args = cast(Mapping[str, object], args)
        for field in self._profile.name_args.get(tool, ()):
            value = str_args.get(field)
            if not (isinstance(value, str) and _NAME.fullmatch(value) and ".." not in value):
                raise _Denied(
                    f"{field}: must be a plain name (letters, digits, '.', '_', '-'; no '..')"
                )
        self._check_paths(tool, str_args, shape)

    def _run_checkpoint(self) -> None:
        if self.aborted:
            raise _Denied("run stopped (lease lost or kill switch on)")
        now = self._clock()
        due = (
            self._last_check is None
            or self._calls % CHECKPOINT_EVERY_CALLS == 0
            or now - self._last_check >= CHECKPOINT_INTERVAL
        )
        if not due:
            return
        self._last_check = now
        try:
            keep_going = self._checkpoint()
        except Exception as exc:  # fail closed: an unreadable switch stops the run
            self.aborted = True
            raise _Denied(f"run stopped (checkpoint failed: {type(exc).__name__})") from exc
        if not keep_going:
            self.aborted = True
            raise _Denied("run stopped (lease lost or kill switch on)")

    def _check_paths(self, tool: str, args: Mapping[str, object], shape: dict[str, str]) -> None:
        base = self._root
        search_path = args.get("path")
        writes = tool in self._profile.write_paths
        if search_path is None and writes:
            raise _Denied("path: required")
        if search_path is None or (search_path == "" and tool in _SEARCH_TOOLS):
            if tool in _SEARCH_TOOLS:
                shape["path"] = DEFAULT_PATH_SHAPE  # tool's cwd, which is the snapshot root
        else:
            if tool in self._profile.relative_paths and isinstance(search_path, str):
                forms = (search_path, unicodedata.normalize("NFKC", search_path))
                if any(PurePosixPath(form).is_absolute() for form in forms):
                    raise _Denied("path: must be a relative path")
                if writes and any("\\" in form for form in forms):
                    raise _Denied(
                        "path: backslashes are not allowed; separate directories with '/'"
                    )
            base = self._resolve("path", search_path, self._root)
            shape["path"] = _clip(self._relative(base))
        for field in _PATH_FIELDS.get(tool, ()):
            value = args.get(field)
            if value is None:
                if _REQUIRED.get(tool) == field:
                    raise _Denied(f"{field}: required")
                continue
            # Glob's pattern and Grep's glob are matched under the search path.
            against = base if field in _PATTERN_FIELDS else self._root
            shape[field] = _clip(self._relative(self._resolve(field, value, against)))
        if tool == "Glob" or (tool == "Grep" and not base.is_file()):
            if self._snapshot_has_escaping_symlink():
                raise _Denied(
                    "directory search is disabled: the snapshot holds a symlink that leaves it"
                )

    def _resolve(self, field: str, value: object, against: Path) -> Path:
        """Check one path-like value and return its resolved path under the root."""
        if not isinstance(value, str):
            raise _Denied(f"{field}: must be a string")
        if not value:
            raise _Denied(f"{field}: empty path")
        # Every rule runs on the raw value and on its NFKC form.
        forms = dict.fromkeys((value, unicodedata.normalize("NFKC", value)))
        for form in forms:
            if len(form) > MAX_PATH_CHARS:
                raise _Denied(f"{field}: path longer than {MAX_PATH_CHARS} characters")
            if any(unicodedata.category(ch) in _BAD_CATEGORIES for ch in form):
                raise _Denied(f"{field}: control or invisible characters are not allowed")
            if form != form.strip():
                raise _Denied(f"{field}: leading or trailing whitespace is not allowed")
            if ".." in form:
                raise _Denied(f"{field}: '..' is not allowed")
            for ch in _EXPANDING_CHARS:
                if ch in form:
                    raise _Denied(f"{field}: {ch!r} is not allowed")
            if PureWindowsPath(form).drive or form.startswith("\\"):
                raise _Denied(f"{field}: Windows-style absolute paths are not allowed")
            # Brace expansion can build ".." or an absolute path ("{,}/etc", ".{.,}/") that
            # no substring test sees, whatever the backend; Grep's glob is also split on
            # whitespace and commas into several globs that were never checked one by one.
            if field in _PATTERN_FIELDS and ("{" in form or "}" in form):
                raise _Denied(
                    f"{field}: braces are not allowed; make several calls with plain globs instead"
                )
            if field == "glob" and ("," in form or any(ch.isspace() for ch in form)):
                raise _Denied(
                    f"{field}: whitespace and ',' are not allowed; "
                    "make several calls with one plain glob each"
                )
            if field in _PATTERN_FIELDS and PurePosixPath(form).is_absolute():
                raise _Denied(
                    f"{field}: absolute patterns are not allowed; "
                    "give the directory as `path` and a relative pattern"
                )
        resolved: list[Path] = []
        for form in forms:
            try:
                # An absolute form replaces `against`; either way the result must be under root.
                path = (against / form).resolve(strict=False)
            except (OSError, RuntimeError, ValueError) as exc:
                raise _Denied(f"{field}: path could not be resolved") from exc
            if not path.is_relative_to(self._root):
                raise _Denied(f"{field}: resolves outside the snapshot root")
            resolved.append(path)
        return resolved[0]

    def _relative(self, path: Path) -> str:
        return path.relative_to(self._root).as_posix()

    def _snapshot_has_escaping_symlink(self) -> bool:
        if self._search_blocked is None:
            self._search_blocked = _has_escaping_symlink(self._root)
        return self._search_blocked

    # --- PostToolUse ---------------------------------------------------------------------

    def _waiting_call(self, tool: str, tool_use_id: str | None) -> int | None:
        """The record index of the allowed call this result belongs to (taken off the
        waiting list), or None."""
        pending = self._pending.get(tool)
        if not pending:
            return None
        if tool_use_id is not None:
            index = self._pending_ids.get(tool_use_id)
            if index is None or index not in pending:
                return None  # no such call, or a call of another tool
            del self._pending_ids[tool_use_id]
            pending.remove(index)
            return index
        index = pending.popleft()
        for use_id in [k for k, v in self._pending_ids.items() if v == index]:
            del self._pending_ids[use_id]
        return index

    def post(
        self,
        tool: str,
        output: str,
        redactor: Redactor,
        tool_use_id: str | None = None,
        *,
        failed: bool = False,
    ) -> str:
        """`failed`: the tool refused or failed, and `output` is its message. The model still
        gets it (capped and redacted); the record keeps FAILED_REASON, never the message."""
        index = self._waiting_call(tool, tool_use_id)
        if index is None:
            self.records.append(
                ToolCallRecord(
                    tool=_clip(tool),
                    arg_shape={},
                    result_chars=len(output),
                    allowed=False,
                    reason="result without an allowed call; output withheld",
                )
            )
            return WITHHELD_MARKER
        reason = FAILED_REASON if failed else self.records[index].reason
        try:
            text = cap_and_redact(output, redactor, self._limits.max_tool_result_chars)
        except Exception as exc:  # RedactionError or anything else: never pass raw output
            text = WITHHELD_MARKER
            withheld = f"output withheld ({type(exc).__name__})"
            reason = f"{reason}; {withheld}" if reason else withheld
        self.records[index] = self.records[index].model_copy(
            update={"result_chars": len(output), "reason": reason}
        )
        return text


def cap_and_redact(text: str, redactor: Redactor, cap: int) -> str:
    """The guard's rule: cut at a line break within the cap, redact, cut again if longer.

    No redaction detector matches across a line break, so the cut never leaves an
    undetectable prefix of a secret; a single line longer than the cap is dropped whole.
    TRUNCATED_MARKER follows anything cut. A redaction failure raises, and the caller
    withholds the text.
    """
    cap = max(0, min(cap, MAX_INPUT))
    truncated = len(text) > cap
    if truncated:
        text = text[: max(text.rfind("\n", 0, cap + 1), 0)]
    out = redactor.redact(text)
    if len(out) > cap:  # a placeholder can be longer than the value it replaces
        out, truncated = out[:cap], True
    return out + TRUNCATED_MARKER if truncated else out


def _has_escaping_symlink(root: Path) -> bool:
    """True if any symlink under root resolves outside it, or a directory cannot be listed."""
    stack = [root]
    while stack:
        directory = stack.pop()
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    path = Path(entry.path)
                    if entry.is_symlink():
                        try:
                            target = path.resolve(strict=False)
                        except (OSError, RuntimeError, ValueError):
                            return True
                        if not target.is_relative_to(root):
                            return True
                    elif entry.is_dir(follow_symlinks=False):
                        stack.append(path)
        except OSError:
            return True
    return False


def _shape(tool: str, args: Mapping[object, object], allowed: frozenset[str]) -> dict[str, str]:
    """Argument shape for the audit: keys, names and sizes, never free text or contents."""
    shape: dict[str, str] = {}
    for i, (key, value) in enumerate(args.items()):
        if i == _MAX_SHAPE_KEYS:
            shape["<more>"] = f"{len(args) - i} more keys"
            break
        name = _clip(key if isinstance(key, str) else repr(key))
        if tool not in allowed or not isinstance(value, str):
            shape[name] = _value_shape(value)
        elif key in _VERBATIM_KEYS and _IDENTIFIER.fullmatch(value):
            shape[name] = value
        elif _is_path_key(tool, key):
            # Replaced by the root-relative path when the path is allowed.
            shape[name] = _clip(unicodedata.normalize("NFKC", value))
        else:
            shape[name] = _value_shape(value)
    return shape


def _is_path_key(tool: str, key: object) -> bool:
    return key in ("file_path", "path") or (tool, key) in (("Glob", "pattern"), ("Grep", "glob"))


def _value_shape(value: object) -> str:
    if value is None:
        return "<null>"
    if isinstance(value, str):
        return f"<str len={len(value)}>"
    if isinstance(value, Mapping):
        return f"<object keys={len(cast(Mapping[object, object], value))}>"
    if isinstance(value, list | tuple):
        return f"<list len={len(cast(list[object], value))}>"
    return f"<{type(value).__name__}>"


def _clip(text: str) -> str:
    """Escape control and non-ASCII characters and cap the length, for records and reasons."""
    escaped = text.encode("unicode_escape").decode("ascii")
    if len(escaped) <= _MAX_SHAPE_CHARS:
        return escaped
    return escaped[: _MAX_SHAPE_CHARS - 3] + "..."
