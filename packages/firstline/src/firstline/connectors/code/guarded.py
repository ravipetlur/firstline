"""`GuardedCodeReader`: every CodeReader safety rule, enforced over a small backend protocol.

A backend only lists the entries of one commit, returns blob bytes, may prefilter literal
searches and returns raw first-parent commits. The guard decides everything the model
sees: catalog-only repos, one fixed commit per call, path safety, the deny-list,
include/exclude, size and count caps and a per-call search deadline. File content is
redacted whole (the code pre-scrub, then one `Redactor` per file) before any slicing,
capping or matching, so every copy of a secret is caught once any copy is detectable.
Matching runs on the redacted text with every placeholder and pre-scrub marker masked
by NULs, so no query matches inside or across a replacement. `export_snapshot` applies
the same rules and redaction to write a line-preserving copy of a repo to disk (the
writing itself is `snapshot.SnapshotWriter`'s).
"""

from __future__ import annotations

import errno
import logging
import re
import string
import time
import unicodedata
from collections.abc import Generator, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Literal, Protocol

import regex as rx

from firstline.connectors.code.catalog import RepoCatalog, RepoSpec
from firstline.connectors.code.paths import (
    glob_match,
    is_denied,
    is_included,
    normalize_path,
    validate_glob,
)
from firstline.connectors.code.snapshot import SnapshotWriter, UnwritablePathError
from firstline.connectors.code.text import (
    MARK_CREDENTIAL,
    MARK_PRIVATE_KEY,
    SCRUB_TIMEOUT_S,
    decode,
    is_binary,
    line_of,
    prescrub,
    snippet_window,
    split_lines,
)
from firstline.ports.code import (
    CodeHit,
    CodeSlice,
    CommitInfo,
    InvalidRequestError,
    PathNotAllowedError,
    PathNotFoundError,
    QueryTimeoutError,
    RealFile,
    RepoInfo,
    RepoUnavailableError,
    SkippedPath,
    SkipReason,
    SnapshotInfo,
)
from firstline.safety.redact import RedactionError, Redactor, normalize

log = logging.getLogger(__name__)

_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\N{LINE SEPARATOR}\N{PARAGRAPH SEPARATOR}]")
_MAX_SUBJECT = 200
_SUBJECT_WITHHELD = "[subject withheld]"
_REDACT_CHUNK_CHARS = 100_000  # per Redactor call (its input cap is 200_000)
_COMMIT_SHA_RE = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")  # sha-1 or sha-256, full, lowercase
_MAX_SKIPPED_LISTED = 1000  # `SnapshotInfo.skipped`; `skipped_total` counts them all

# Text the redaction layers write: `<KIND_hhhhhh>` placeholders (the kinds of
# `firstline.safety.redact`) and the pre-scrub markers. Matching sees each as NULs.
_PLACEHOLDER_KINDS = ("SECRET", "CARD", "EMAIL", "PHONE", "IP")
_MARKERS = (MARK_PRIVATE_KEY, MARK_CREDENTIAL)
_MASK_RE = re.compile(
    "<(?:" + "|".join(_PLACEHOLDER_KINDS) + ")_[0-9a-f]{6}>|" + "|".join(map(re.escape, _MARKERS))
)

# Regex queries: `regex.compile` expands counted repeats eagerly (see `_check_regex`).
_MAX_COUNTED_REPEATS = 2
_MAX_REPEAT_BOUND = 100
_MAX_REPEAT_PRODUCT = 1000
_REPEAT_BODY = re.compile(r"[0-9,\s]*")
_FLAG_CHARS = frozenset(string.ascii_letters + string.digits + "+-")
_HEX_ESCAPE_DIGITS = {"x": 2, "u": 4, "U": 8}
_OCTAL = frozenset("01234567")


@dataclass(frozen=True)
class Entry:
    path: str
    kind: Literal["file", "symlink", "other"]
    size: int
    oid: str
    executable: bool = False


@dataclass(frozen=True)
class Snapshot:
    commit: str
    entries: Mapping[str, Entry]


@dataclass(frozen=True)
class RawCommit:
    sha: str
    date: datetime
    subject: str
    files: tuple[str, ...]


class CodeBackend(Protocol):
    def snapshot(self, spec: RepoSpec) -> Snapshot:
        """Every entry at the default branch's commit; `RepoUnavailableError` if unreadable."""
        ...

    def tree_at(self, spec: RepoSpec, commit: str) -> Snapshot:
        """Every entry at `commit` (a full sha); `RepoUnavailableError` if it is not held."""
        ...

    def blob(self, spec: RepoSpec, oid: str) -> bytes: ...

    def blobs(
        self, spec: RepoSpec, entries: Sequence[Entry], deadline: float
    ) -> Iterator[tuple[Entry, bytes]]:
        """`(entry, data)` in order; `QueryTimeoutError` once `time.monotonic()` passes deadline."""
        ...

    def files_containing(
        self, spec: RepoSpec, commit: str, literal: str, deadline: float
    ) -> set[str] | None:
        """None (no prefilter), or a superset of the files whose redacted text could hold it.

        The result must not depend on secret content: every file whose raw bytes contain
        `literal`, plus every text file holding any byte >= 0x80 (NFKC normalisation and
        format-character stripping only change non-ASCII text). The guard asks for every
        literal query: it matches with placeholders and markers masked, so a hit in a pure
        ASCII file always lies in text the raw bytes hold too.
        """
        ...

    def log(
        self,
        spec: RepoSpec,
        commit: str,
        path: str | None,
        since: datetime | None,
        limit: int,
    ) -> list[RawCommit]:
        """At most `limit` first-parent commits from `commit`, newest first.

        `path` keeps commits touching that file or directory; `since` is inclusive.
        """
        ...


@dataclass(frozen=True)
class CodeLimits:
    max_file_bytes: int = 512 * 1024
    search_timeout_s: float = 5.0
    max_hits: int = 100
    max_paths: int = 1000
    max_commits: int = 100
    max_read_lines: int = 400
    max_read_bytes: int = 64 * 1024
    max_line_chars: int = 4000
    snippet_chars: int = 240
    max_files_per_commit: int = 50
    max_query_chars: int = 256
    export_timeout_s: float = 600.0  # one whole `export_snapshot`


DEFAULT_LIMITS = CodeLimits()


@dataclass
class _ExportRun:
    """What one `export_snapshot` wrote, what it left out after reading, and why it stopped."""

    files: list[str] = field(default_factory=lambda: list[str]())
    total_bytes: int = 0
    skipped: list[SkippedPath] = field(default_factory=lambda: list[SkippedPath]())
    stopped: Literal["size", "time"] | None = None


class GuardedCodeReader:
    """A `CodeReader` that applies every rule of the code-reader spec over a `CodeBackend`."""

    def __init__(
        self,
        catalog: RepoCatalog,
        backend: CodeBackend,
        *,
        redaction_secret: bytes,
        limits: CodeLimits = DEFAULT_LIMITS,
    ) -> None:
        if not redaction_secret:
            raise ValueError("redaction_secret must not be empty")
        self._catalog = catalog
        self._backend = backend
        self._secret = redaction_secret
        self._limits = limits
        # repo name -> (snapshot, its visible entries sorted by path); reused only for the
        # very same Snapshot object, so a backend that caches snapshots skips the rescan.
        self._visible_cache: dict[str, tuple[Snapshot, list[Entry]]] = {}

    @property
    def catalog(self) -> RepoCatalog:
        """The repo catalog this reader serves (read once, when the reader was built)."""
        return self._catalog

    @property
    def limits(self) -> CodeLimits:
        """The limits this reader applies (the fix lane's test trees reuse `max_file_bytes`)."""
        return self._limits

    # -- rules -------------------------------------------------------------------------

    def visible(self, spec: RepoSpec, entry: Entry) -> bool:
        """A regular file at most `max_file_bytes`, clean path, included and not denied."""
        return self._hidden_reason(spec, entry) is None

    def _hidden_reason(self, spec: RepoSpec, entry: Entry) -> SkipReason | None:
        """Why the tree alone hides `entry` from every call, or None if it is visible.

        The first that applies, in this order: denied, excluded, symlink, not_a_file
        (submodules and other non-blobs), unsafe_path, too_large. Binary content and
        redaction failures need the blob and are decided later.
        """
        if is_denied(entry.path):
            return "denied"
        if not is_included(entry.path, spec.include, spec.exclude):
            return "excluded"
        if entry.kind == "symlink":
            return "symlink"
        if entry.kind != "file":
            return "not_a_file"
        if not _is_clean_path(entry.path):
            return "unsafe_path"
        if entry.size > self._limits.max_file_bytes:
            return "too_large"
        return None

    def _visible_entries(self, spec: RepoSpec, snap: Snapshot) -> list[Entry]:
        cached = self._visible_cache.get(spec.name)
        if cached is not None and cached[0] is snap:
            return cached[1]
        entries = sorted(
            (e for e in snap.entries.values() if self.visible(spec, e)), key=lambda e: e.path
        )
        self._visible_cache[spec.name] = (snap, entries)
        return entries

    def _has_visible_under(self, spec: RepoSpec, snap: Snapshot, path: str) -> bool:
        prefix = path + "/"
        return any(e.path.startswith(prefix) for e in self._visible_entries(spec, snap))

    def _redactor(self, spec: RepoSpec) -> Redactor:
        return Redactor(f"code:{spec.name}", self._secret)

    def _prescrubbed(self, path: str, data: bytes, deadline: float | None) -> str:
        """A text blob decoded and pre-scrubbed; the scrub is bounded by `deadline`."""
        timeout = None if deadline is None else min(SCRUB_TIMEOUT_S, _left(deadline))
        return prescrub(decode(data), path, timeout_s=timeout)

    def _redacted_lines(
        self, spec: RepoSpec, path: str, data: bytes, deadline: float | None
    ) -> list[str]:
        """A text blob's lines, pre-scrubbed and redacted as a whole (one Redactor per file).

        Raises `RedactionError` (fail closed) or, past `deadline`, `QueryTimeoutError`.
        """
        text = self._prescrubbed(path, data, deadline)
        return _redact_lines(self._redactor(spec), split_lines(text), deadline)

    # -- CodeReader --------------------------------------------------------------------

    def repos(self) -> list[RepoInfo]:
        return [spec.info() for spec in self._catalog.repos]

    def search(
        self,
        repo: str,
        query: str,
        *,
        regex: bool = False,
        path_glob: str | None = None,
        max_hits: int = 20,
    ) -> list[CodeHit]:
        spec = self._catalog.get(repo)
        pattern = self._compile(query, regex)
        glob = None if path_glob is None else validate_glob(path_glob)
        cap = _clamp(max_hits, self._limits.max_hits)
        deadline = time.monotonic() + self._limits.search_timeout_s
        hits: list[CodeHit] = []
        try:
            snap = self._backend.snapshot(spec)
            candidates = [
                e
                for e in self._visible_entries(spec, snap)
                if glob is None or glob_match(glob, e.path)
            ]
            if not regex and candidates:
                # Raw bytes only choose candidate files; matching runs on masked redacted text.
                narrowed = self._backend.files_containing(spec, snap.commit, query, deadline)
                if narrowed is not None:
                    candidates = [e for e in candidates if e.path in narrowed]
            literal = None if regex else query
            blobs = self._backend.blobs(spec, candidates, deadline)
            try:
                for entry, data in blobs:
                    lines = self._search_lines(spec, entry.path, data, deadline, literal)
                    hits += self._line_hits(entry.path, lines, pattern, deadline, cap - len(hits))
                    if len(hits) >= cap:
                        break
            finally:
                _close(blobs)
        except (TimeoutError, QueryTimeoutError) as exc:
            raise QueryTimeoutError(
                f"search did not finish within {self._limits.search_timeout_s:g}s; "
                "narrow it with path_glob or a more specific query"
            ) from exc
        return hits

    def _compile(self, query: str, is_regex: bool) -> rx.Pattern[str]:
        limit = self._limits.max_query_chars
        if not 1 <= len(query) <= limit or any(ch in query for ch in "\n\r\0"):
            raise InvalidRequestError(f"query must be 1-{limit} characters with no newline or NUL")
        if is_regex:
            _check_regex(query)
        try:
            return rx.compile(
                query if is_regex else rx.escape(query), rx.MULTILINE, cache_pattern=False
            )
        except (rx.error, OverflowError, RecursionError) as exc:
            raise InvalidRequestError(f"invalid regex: {exc}") from exc

    def _search_lines(
        self, spec: RepoSpec, path: str, data: bytes, deadline: float, literal: str | None
    ) -> list[str]:
        """The redacted lines of one candidate file.

        [] for a binary or unredactable file, and for a non-ASCII file that a `literal`
        search cannot match (skipped without running the Redactor).
        """
        if is_binary(data):
            return []
        try:
            text = self._prescrubbed(path, data, deadline)
            # A superset check only: it can skip a file, never make a hit. The Redactor
            # returns `normalize` of the pre-scrubbed text with spans swapped for ASCII
            # placeholders, and matching masks every placeholder and marker with NULs. A
            # literal holds no NUL and no newline, so any match lies inside one unreplaced
            # run, which `normalize(text)` holds too. (The one exception only loses hits,
            # whatever the hidden value: NFKC may compose a placeholder's `>` with a
            # following U+0338.) The pre-scrubbed text, not the raw one, is normalised so
            # that a hidden value cannot compose with the visible text next to it. Pure
            # ASCII files need no check: they come from the raw prefilter and normalising
            # leaves them unchanged.
            if literal is not None and not data.isascii() and literal not in normalize(text):
                return []
            return _redact_lines(self._redactor(spec), split_lines(text), deadline)
        except RedactionError:
            _left(deadline)  # past the deadline this is a timeout, not a skipped file
            log.warning("code search skipped %s in repo %s: not safely redactable", path, spec.name)
            return []

    def _line_hits(
        self,
        path: str,
        lines: list[str],
        pattern: rx.Pattern[str],
        deadline: float,
        room: int,
    ) -> list[CodeHit]:
        """At most `room` hits in redacted `lines`, one per line, each matching its line.

        Matching runs on a masked view: every placeholder and pre-scrub marker becomes as
        many NULs, which no query may contain or name, so nothing matches inside or across
        a replacement. Snippets come from the unmasked line at the same positions.
        """
        found: list[CodeHit] = []
        if not lines:
            return found
        masked = [_mask(line) for line in lines]
        text = "\n".join(masked)
        starts = _line_offsets(masked)
        pos = 0
        while len(found) < room and pos <= len(text):
            match = pattern.search(text, pos, timeout=_left(deadline))
            if match is None:
                break
            number = line_of(starts, match.start())
            in_line = pattern.search(masked[number - 1], timeout=_left(deadline))
            if in_line is not None:
                line = lines[number - 1]
                snippet = snippet_window(line, in_line.start(), self._limits.snippet_chars)
                found.append(CodeHit(path=path, line=number, snippet=snippet))
            # One hit per line: continue at the next line's first character.
            pos = starts[number] if number < len(starts) else len(text) + 1
        return found

    def read(
        self,
        repo: str,
        path: str,
        start_line: int = 1,
        end_line: int | None = None,
    ) -> CodeSlice:
        spec = self._catalog.get(repo)
        norm = normalize_path(path)
        if is_denied(norm) or not is_included(norm, spec.include, spec.exclude):
            raise PathNotAllowedError(f"{norm!r} is not readable (denied or excluded path)")
        snap = self._backend.snapshot(spec)
        entry = snap.entries.get(norm)
        if entry is None:
            if self._has_visible_under(spec, snap, norm):
                raise PathNotFoundError(f"{norm!r} is a directory; use list_paths to see its files")
            raise PathNotFoundError(f"{norm!r} does not exist in repo {spec.name!r}")
        if entry.kind != "file":
            raise PathNotAllowedError(f"{norm!r} is not a regular file")
        if entry.size > self._limits.max_file_bytes:
            raise PathNotAllowedError(
                f"{norm!r} is larger than {self._limits.max_file_bytes} bytes"
            )
        data = self._backend.blob(spec, entry.oid)
        if is_binary(data):
            raise PathNotAllowedError(f"{norm!r} is a binary file")
        if start_line < 1 or (end_line is not None and end_line < start_line):
            raise InvalidRequestError("start_line must be >= 1 and end_line >= start_line")
        try:
            lines = self._redacted_lines(spec, norm, data, None)
        except RedactionError as exc:
            raise PathNotAllowedError(f"{norm!r} could not be safely redacted") from exc
        total = len(lines)
        if start_line > max(total, 1):
            raise InvalidRequestError(f"start_line {start_line} is past the end ({total} lines)")
        last = total if end_line is None else min(end_line, total)
        taken, cut = self._take(lines, start_line, last)
        end = start_line + len(taken) - 1
        return CodeSlice(
            path=norm,
            commit=snap.commit,
            start_line=start_line,
            end_line=end,
            total_lines=total,
            text="\n".join(taken),
            truncated=cut or end < last,
        )

    def _take(self, lines: list[str], start: int, last: int) -> tuple[list[str], bool]:
        """Redacted lines `start..last` under the line and byte caps, and whether one was cut.

        A line over `max_line_chars` becomes a marker. The joined text never exceeds
        `max_read_bytes`: reading stops before a line that would pass it, except that a
        first line alone over the cap is cut at the cap.
        """
        limits = self._limits
        taken: list[str] = []
        used = 0
        for number in range(start, last + 1):
            if len(taken) >= limits.max_read_lines:
                break
            line = lines[number - 1]
            if len(line) > limits.max_line_chars:
                line = f"[line {number} omitted: {len(line)} characters]"
            size = len(line.encode()) + (1 if taken else 0)
            if used + size > limits.max_read_bytes:
                if not taken:
                    head = line.encode()[: limits.max_read_bytes].decode(errors="ignore")
                    return [head], True
                break
            taken.append(line)
            used += size
        return taken, False

    def list_paths(
        self,
        repo: str,
        glob: str | None = None,
        *,
        max_paths: int = 200,
    ) -> list[str]:
        spec = self._catalog.get(repo)
        pattern = None if glob is None else validate_glob(glob)
        cap = _clamp(max_paths, self._limits.max_paths)
        snap = self._backend.snapshot(spec)
        paths = [
            e.path
            for e in self._visible_entries(spec, snap)
            if pattern is None or glob_match(pattern, e.path)
        ]
        return paths[:cap]

    def recent_changes(
        self,
        repo: str,
        path: str | None = None,
        *,
        since: datetime | None = None,
        max_commits: int = 20,
    ) -> list[CommitInfo]:
        spec = self._catalog.get(repo)
        if since is not None and since.utcoffset() is None:
            raise InvalidRequestError("since must be timezone-aware")
        norm = None if path is None else normalize_path(path)
        if norm is not None and is_denied(norm):
            raise PathNotAllowedError(f"{norm!r} is a denied path")
        limit = _clamp(max_commits, self._limits.max_commits)
        snap = self._backend.snapshot(spec)
        # A directory counts as included when it holds a visible file, so `include`
        # globs such as `*.py` do not hide directories.
        if norm is not None and not (
            is_included(norm, spec.include, spec.exclude)
            or self._has_visible_under(spec, snap, norm)
        ):
            raise PathNotAllowedError(f"{norm!r} is excluded from repo {spec.name!r}")
        # With a path, commits touching only hidden files are dropped, so ask for the
        # hard cap and cut after filtering.
        fetch = limit if norm is None else self._limits.max_commits
        redactor = self._redactor(spec)
        out: list[CommitInfo] = []
        for commit in self._backend.log(spec, snap.commit, norm, since, fetch):
            if len(out) >= limit:
                break
            files = self._commit_files(spec, snap, commit, norm)
            if norm is not None and not files:
                continue
            out.append(self._commit_info(redactor, commit, files))
        return out

    def _commit_files(
        self, spec: RepoSpec, snap: Snapshot, commit: RawCommit, norm: str | None
    ) -> list[str]:
        """The commit's files the model may see: under `norm` (if given), a clean path,
        included, not denied, and not a symlink or other non-file at the pinned commit
        (deleted files stay)."""
        files: list[str] = []
        for name in commit.files:
            if norm is not None and name != norm and not name.startswith(norm + "/"):
                continue
            if not _is_clean_path(name):
                continue
            if is_denied(name) or not is_included(name, spec.include, spec.exclude):
                continue
            entry = snap.entries.get(name)
            if entry is not None and entry.kind != "file":
                continue
            files.append(name)
        return files

    def _commit_info(self, redactor: Redactor, commit: RawCommit, files: list[str]) -> CommitInfo:
        try:
            subject = prescrub(_CONTROL_RE.sub(" ", commit.subject), "")
            subject = redactor.redact(subject)[:_MAX_SUBJECT]
        except RedactionError:
            subject = _SUBJECT_WITHHELD
        return CommitInfo(
            sha=commit.sha,
            date=commit.date,
            subject=subject,
            files=tuple(files[: self._limits.max_files_per_commit]),
            files_total=len(files),
        )

    # -- RealCodeReader ----------------------------------------------------------------

    def real_file(
        self, repo: str, commit: str, path: str, *, max_bytes: int | None = None
    ) -> RealFile | None:
        """The real bytes of `path` at `commit`; None when it is not a regular file there.

        Only for the fix lane's own checks (never shown to a model). The deny-list and the
        catalog's include/exclude still apply: such a path raises `PathNotAllowedError`.
        A file over `max_bytes` (when given) is not read: None.
        """
        spec = self._catalog.get(repo)
        _check_commit(commit)
        norm = normalize_path(path)
        if is_denied(norm) or not is_included(norm, spec.include, spec.exclude):
            raise PathNotAllowedError(f"{norm!r} is not readable (denied or excluded path)")
        entry = self._backend.tree_at(spec, commit).entries.get(norm)
        if entry is None or entry.kind != "file":
            return None
        if max_bytes is not None and entry.size > max_bytes:
            return None  # the tree's size, checked before the blob is read
        return RealFile(data=self._backend.blob(spec, entry.oid), executable=entry.executable)

    def real_paths(self, repo: str, commit: str) -> frozenset[str]:
        """Every tree entry at `commit`, skipped and denied ones included."""
        spec = self._catalog.get(repo)
        _check_commit(commit)
        return frozenset(self._backend.tree_at(spec, commit).entries)

    # -- SnapshotExporter --------------------------------------------------------------

    def export_snapshot(
        self,
        repo: str,
        root: Path,
        *,
        ref: str | None = None,
        max_total_bytes: int = 256 * 1024 * 1024,
    ) -> SnapshotInfo:
        """Write the repo's visible text files, redacted, to `<root>/<repo>/`.

        `read`'s rules decide what is written, at the catalog commit (`ref` may only name
        that commit): the deny-list, include/exclude, the size cap, no symlinks, submodules
        or unclean paths, no binary or unredactable content; each left-out entry is listed
        in `skipped` with its reason. Every file is pre-scrubbed and redacted as a whole as
        for `read`, without line markers or byte caps, and keeps exactly its source's lines.
        Files are written in sorted path order until the next one would pass
        `max_total_bytes` or `export_timeout_s` runs out; the rest count as
        `over_total_cap`. Requests are validated before anything is created on disk.
        """
        deadline = time.monotonic() + self._limits.export_timeout_s
        spec = self._catalog.get(repo)
        if max_total_bytes < 0:
            raise InvalidRequestError("max_total_bytes must be >= 0")
        if ref is not None and not _COMMIT_SHA_RE.fullmatch(ref):
            raise InvalidRequestError("ref must be None or a full lowercase commit sha")
        snap = self._backend.snapshot(spec)
        if ref is not None and ref != snap.commit:
            raise InvalidRequestError(
                f"ref is not the current commit of repo {spec.name!r}; only the current "
                "commit can be exported (pass ref=None)"
            )
        skipped = [
            SkippedPath(path=_listed_path(entry.path), reason=reason)
            for entry in snap.entries.values()
            if (reason := self._hidden_reason(spec, entry)) is not None
        ]
        candidates = self._visible_entries(spec, snap)
        with SnapshotWriter(root, spec.name) as writer:
            run = self._export_files(spec, candidates, writer, max_total_bytes, deadline)
        skipped += run.skipped
        skipped.sort(key=lambda s: s.path)
        return SnapshotInfo(
            repo=spec.name,
            commit=snap.commit,
            repo_dir=writer.repo_dir,
            files=tuple(run.files),
            file_count=len(run.files),
            total_bytes=run.total_bytes,
            skipped=tuple(skipped[:_MAX_SKIPPED_LISTED]),
            skipped_total=len(skipped),
            truncated=run.stopped is not None,
            truncated_reason=run.stopped,
        )

    def _export_files(
        self,
        spec: RepoSpec,
        candidates: Sequence[Entry],
        writer: SnapshotWriter,
        max_total_bytes: int,
        deadline: float,
    ) -> _ExportRun:
        """Write the visible `candidates` (sorted by path) in order until a cap stops it.

        Blobs come from the backend's batch read on the mirror (no checkout, no filters);
        only their bytes are used, and each must arrive for the expected candidate. A path
        the destination cannot hold is skipped (`unwritable`). Candidates not written or
        skipped when a cap stops the run are `over_total_cap`.
        """
        run = _ExportRun()
        handled = 0
        blobs = self._backend.blobs(spec, candidates, deadline)
        try:
            for got, data in blobs:
                entry = _expected_entry(spec, candidates, handled, got)
                content = self._export_content(spec, entry.path, data, deadline)
                if isinstance(content, bytes):
                    if run.total_bytes + len(content) > max_total_bytes:
                        run.stopped = "size"
                        break
                    try:
                        writer.write(entry.path, content)
                    except UnwritablePathError as exc:
                        log.warning(
                            "code export skipped %s in repo %s: %s",
                            entry.path,
                            spec.name,
                            errno.errorcode.get(exc.errno or 0, "cannot be created"),
                        )
                        run.skipped.append(SkippedPath(path=entry.path, reason="unwritable"))
                    else:
                        run.files.append(entry.path)
                        run.total_bytes += len(content)
                else:
                    run.skipped.append(SkippedPath(path=entry.path, reason=content))
                handled += 1
        except QueryTimeoutError:
            run.stopped = "time"
        finally:
            _close(blobs)
        run.skipped += [
            SkippedPath(path=e.path, reason="over_total_cap") for e in candidates[handled:]
        ]
        return run

    def _export_content(
        self, spec: RepoSpec, path: str, data: bytes, deadline: float
    ) -> bytes | Literal["binary", "redaction_failed"]:
        """A text file as the snapshot holds it, or why it is left out.

        The redacted lines, each without trailing CRs (so CRLF becomes LF), joined with LF;
        long lines stay whole. A final newline follows when the source has one (a newline
        byte always decodes to one) or when the last line is empty, so that line is kept
        (`"x\\n\\r"` is written `"x\\n\\n"`). The written text must split into as many
        lines as the source, or the file is left out, closed. Raises `QueryTimeoutError`
        past `deadline`.
        """
        if is_binary(data):
            return "binary"
        try:
            lines = [line.rstrip("\r") for line in self._redacted_lines(spec, path, data, deadline)]
            text = "\n".join(lines)
            if data.endswith(b"\n") or (lines and not lines[-1]):
                text += "\n"
            if len(split_lines(text)) != len(split_lines(decode(data))):
                raise RedactionError("the snapshot text would change the number of lines")
        except RedactionError:
            _left(deadline)  # past the deadline this is a timeout, not a skipped file
            log.warning("code export skipped %s in repo %s: not safely redactable", path, spec.name)
            return "redaction_failed"
        return text.encode("utf-8")


def _check_commit(commit: str) -> None:
    if not _COMMIT_SHA_RE.fullmatch(commit):
        raise InvalidRequestError("commit must be a full lowercase commit sha")


def _clamp(value: int, cap: int) -> int:
    return max(1, min(value, cap))


def _expected_entry(spec: RepoSpec, candidates: Sequence[Entry], index: int, got: Entry) -> Entry:
    """The candidate a backend's `blobs` must yield at `index`; `got` must be it."""
    if index >= len(candidates) or (got.path, got.oid) != (
        candidates[index].path,
        candidates[index].oid,
    ):
        log.warning("code export: repo %s returned a blob for an unexpected entry", spec.name)
        raise RepoUnavailableError(f"repo {spec.name!r} returned an unexpected object")
    return candidates[index]


def _listed_path(path: str) -> str:
    """`path` as `SnapshotInfo.skipped` lists it: verbatim when clean, else escaped.

    An unclean tree path may hold newlines, terminal escapes or other control characters;
    escaping every backslash and every character that is not printable ASCII (`\\n`,
    `\\x1b`, `\\u2028`, ...) makes it one line of printable ASCII.
    """
    return path if _is_clean_path(path) else path.encode("unicode_escape").decode("ascii")


def _close(it: Iterator[object]) -> None:
    """Close a generator now, so a backend can release its process or file handles."""
    if isinstance(it, Generator):
        it.close()


def _left(deadline: float) -> float:
    """Seconds until `deadline`; `QueryTimeoutError` once it has passed."""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise QueryTimeoutError("search deadline passed")
    return remaining


def _is_clean_path(path: str) -> bool:
    """True if `normalize_path` accepts `path` unchanged, so `read` could open it.

    A git tree can hold names with control characters, backslashes or `..`; such entries
    are never listed, searched or reported.
    """
    try:
        return normalize_path(path) == path
    except PathNotAllowedError:
        return False


def _mask(line: str) -> str:
    """`line` with every placeholder and pre-scrub marker replaced by as many NULs."""
    return _MASK_RE.sub(lambda m: "\0" * len(m.group()), line)


def _check_regex(query: str) -> None:
    """Refuse a regex whose compile could be costly, or that is not simple regex.

    `regex.compile` expands a counted repeat eagerly while holding the GIL, outside any
    deadline (`a{1000000}` takes ~300 MB; `(?:x{9999}){9999}` never finishes). The check is
    conservative rather than a second parser, so it cannot disagree with `regex` in the
    unsafe direction:

    - Character classes are not tracked. Every unescaped `{...}` anywhere counts (inside a
      class it is a literal, and refusing it is fine). One holding only digits, commas and
      whitespace is a counted repeat: at most `_MAX_COUNTED_REPEATS` per query, every
      number at most `_MAX_REPEAT_BOUND` (whitespace dropped, so `{1 01}` is 101). Any
      other brace group is refused (fuzzy constraints such as `{e<=1}` included), except
      the name of `\\p{..}`, `\\P{..}` or `\\N{..}`; so is an unbalanced `{`.
    - A brace after an odd number of backslashes is a literal (escapes pair up).
    - `(?#...)` comments are refused, as is any inline flag group that names `x`
      (verbose: whitespace inside braces is then ignored) or `V` (`(?V0)`, `(?V1)`).
    - Matching masks replacements with NULs, so an escape naming NUL is refused.
    """
    repeats = 0
    product = 1
    i = 0
    while i < len(query):
        ch = query[i]
        body: str | None = None
        if ch == "\\":
            i, body = _skip_escape(query, i)
        elif ch == "(" and query.startswith("?", i + 1):
            _check_group_flags(query, i + 2)
            i += 2
        elif ch == "{":
            close = query.find("}", i + 1)
            if close == -1:
                raise _unbalanced_brace()
            body = query[i + 1 : close]
            if not _REPEAT_BODY.fullmatch(body):
                raise InvalidRequestError(
                    "a regex brace must hold a counted repeat such as {2,5}, or name a "
                    "property or character after \\p, \\P or \\N (fuzzy matching and "
                    "other brace syntax are not supported; escape a literal brace as \\{)"
                )
            i = close + 1
        else:
            i += 1
        if body is not None:
            repeats += 1
            numbers = [int(n) for n in "".join(body.split()).split(",") if n]
            product *= max(numbers, default=1) or 1  # nesting is not tracked: multiply all
            if (
                repeats > _MAX_COUNTED_REPEATS
                or any(n > _MAX_REPEAT_BOUND for n in numbers)
                or product > _MAX_REPEAT_PRODUCT
            ):
                raise InvalidRequestError(
                    f"counted repeats are limited: at most {_MAX_COUNTED_REPEATS} per "
                    f"query, each bound at most {_MAX_REPEAT_BOUND}, "
                    f"their product at most {_MAX_REPEAT_PRODUCT}"
                )


def _check_group_flags(query: str, start: int) -> None:
    """Refuse `(?#` comments and flag groups such as `(?x)`, `(?ix:`, `(?V1)` at `start`."""
    if query.startswith("#", start):
        raise InvalidRequestError("regex comments (?#...) are not supported")
    end = start
    while end < len(query) and query[end] in _FLAG_CHARS:
        end += 1
    flags = query[start:end]
    if query[end : end + 1] in (")", ":") and ("x" in flags or "V" in flags):
        raise InvalidRequestError(
            "inline verbose (?x) and version (?V0)/(?V1) flags are not supported"
        )


def _unbalanced_brace() -> InvalidRequestError:
    return InvalidRequestError("unbalanced brace in regex; escape a literal one as \\{")


def _skip_escape(query: str, i: int) -> tuple[int, str | None]:
    """The index after the escape at `query[i]`, and a counted-repeat body it holds.

    Refuses an escape that names NUL. `\\p{..}`, `\\P{..}` and `\\N{..}` take their braces
    along (a name, no quantifier), except that `regex` reads a brace body of digits and
    commas (`\\p{1,2}`) as the letter plus a counted repeat: that body is returned.
    """
    kind = query[i + 1 : i + 2]
    if kind in ("p", "P", "N") and query.startswith("{", i + 2):
        close = query.find("}", i + 3)
        if close == -1:
            raise _unbalanced_brace()
        inner = query[i + 3 : close]
        if _REPEAT_BODY.fullmatch(inner):
            return close + 1, inner
        if "{" in inner:  # no property or character name holds a brace
            raise InvalidRequestError("a brace inside \\p{..}, \\P{..} or \\N{..} is not supported")
        if kind == "N" and _char_named(inner) == "\0":
            raise _names_nul()
        return close + 1, None
    value: int | None = None
    if kind in _HEX_ESCAPE_DIGITS:
        width = _HEX_ESCAPE_DIGITS[kind]
        digits = query[i + 2 : i + 2 + width]
        if len(digits) == width and all(d in string.hexdigits for d in digits):
            value = int(digits, 16)
    elif kind == "0":  # `\0` and up to two more octal digits
        octal = "0"
        for d in query[i + 2 : i + 4]:
            if d not in _OCTAL:
                break
            octal += d
        value = int(octal, 8)
    if value == 0:
        raise _names_nul()
    return i + 2, None


def _char_named(name: str) -> str | None:
    try:
        return unicodedata.lookup(name)
    except KeyError:
        return None


def _names_nul() -> InvalidRequestError:
    return InvalidRequestError("regex must not name NUL (\\0, \\x00, \\u0000, \\N{NULL}, ...)")


def _line_offsets(lines: list[str]) -> list[int]:
    """Offset of each line's first character in the lines joined with newlines."""
    offsets: list[int] = []
    pos = 0
    for line in lines:
        offsets.append(pos)
        pos += len(line) + 1
    return offsets


def _chunk_bounds(lines: list[str]) -> list[tuple[int, int]]:
    """`(start, end)` line ranges of at most `_REDACT_CHUNK_CHARS` (a longer line alone)."""
    bounds: list[tuple[int, int]] = []
    start = 0
    while start < len(lines):
        end, size = start + 1, len(lines[start]) + 1
        while end < len(lines) and size + len(lines[end]) + 1 <= _REDACT_CHUNK_CHARS:
            size += len(lines[end]) + 1
            end += 1
        bounds.append((start, end))
        start = end
    return bounds


def _redact_lines(redactor: Redactor, lines: list[str], deadline: float | None) -> list[str]:
    """Redact a whole file's lines with one Redactor; one line out per line in.

    Chunks stay under the Redactor's input cap. With several chunks, a first pass records
    every detectable value in the file and a second pass redacts the chunks again, so the
    Redactor's literal sweep also removes undetectable (glued) copies in other chunks. A
    single chunk needs one call: the sweep already covers the whole text. Raises
    `RedactionError` (fail closed) if a chunk fails or its line count changes, and
    `QueryTimeoutError` once `deadline` (if any) has passed.
    """
    bounds = _chunk_bounds(lines)
    if len(bounds) > 1:
        for start, end in bounds:
            if deadline is not None:
                _left(deadline)
            redactor.redact("\n".join(lines[start:end]))
    out: list[str] = []
    for start, end in bounds:
        if deadline is not None:
            _left(deadline)
        red = redactor.redact("\n".join(lines[start:end])).split("\n")
        if len(red) != end - start:
            raise RedactionError("redaction changed the number of lines")
        out += red
    return out
