"""`LocalGitBackend` and `LocalGitCodeReader`: the CodeReader over local bare mirrors.

Reads only touch the mirror that `firstline code sync` maintains, never the network (not
even a promisor's lazy fetch), and each call pins the default branch's commit. Every git
call goes through the hardened `run_git` (fixed argv, timeout, isolated environment,
neutral cwd). Git failures surface as `RepoUnavailableError` with a fixed message, and
git timeouts as `QueryTimeoutError`; the sanitised git error goes to the log only.
"""

from __future__ import annotations

import functools
import logging
import math
import re
import secrets
import time
from collections.abc import Container, Iterator, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from firstline.connectors.code.catalog import RepoCatalog, RepoSpec
from firstline.connectors.code.git import (
    GitError,
    GitTimeoutError,
    mirror_path,
    parse_git_version,
    run_git,
)
from firstline.connectors.code.guarded import (
    DEFAULT_LIMITS,
    CodeLimits,
    Entry,
    GuardedCodeReader,
    RawCommit,
    Snapshot,
)
from firstline.ports.code import QueryTimeoutError, RepoUnavailableError

log = logging.getLogger(__name__)

BATCH_BYTES = 8 * 1024 * 1024  # summed blob sizes fed to one `git cat-file --batch`

_READ_ENV = {"GIT_NO_LAZY_FETCH": "1"}  # a promisor mirror must never fetch on read
_OID_RE = re.compile(r"[0-9a-f]{40,64}")
# A log header after its `\x1e<nonce>\x1f` frame: sha, committer ISO date, subject.
_HEADER_RE = re.compile(rb"([0-9a-f]{40,64})\x1f([^\x1f]+)\x1f(.*)", re.DOTALL)
_SINCE_AS_FILTER_VERSION = (2, 39)
# One byte in 0x80-0xff: argv is fs-encoded with surrogateescape (U+DC80 -> b"\x80"), and
# git runs with LC_ALL=C, so the bracket range is bytewise.
_NON_ASCII_BYTE = "[\udc80-\udcff]"
_EXECUTABLE_MODE = b"100755"
_FILE_MODES = (b"100644", _EXECUTABLE_MODE)
_SYMLINK_MODE = b"120000"
# git's date parser reads 1970-2099 only; a later `--since` is silently ignored.
_GIT_MAX_TIMESTAMP = 4_102_444_799  # 2099-12-31T23:59:59Z


class LocalGitBackend:
    """A `CodeBackend` over the bare mirrors `<mirror_dir>/<name>.git`."""

    def __init__(self, mirror_dir: Path, *, timeout_s: float = 30.0) -> None:
        self._mirror_dir = mirror_dir
        self._timeout_s = timeout_s
        self._snapshots: dict[str, Snapshot] = {}  # repo name -> last snapshot read
        # repo name -> (commit, its text files holding a byte >= 0x80)
        self._non_ascii: dict[str, tuple[str, frozenset[str]]] = {}

    def _git_dir(self, spec: RepoSpec) -> Path:
        path = mirror_path(self._mirror_dir, spec.name)
        if not (path / "HEAD").exists():
            raise _not_synced(spec)
        return path

    def _git(
        self,
        spec: RepoSpec,
        args: Sequence[str],
        *,
        deadline: float | None = None,
        stdin: bytes | None = None,
        ok_codes: Container[int] = (0,),
    ) -> bytes:
        """Run git on the repo's mirror; with a `deadline`, the timeout is the time left.

        A git timeout is a `QueryTimeoutError` (a slow read, not a broken repo).
        """
        git_dir = self._git_dir(spec)
        timeout = self._timeout_s if deadline is None else _remaining(deadline)
        try:
            return run_git(
                args,
                git_dir=git_dir,
                timeout_s=timeout,
                env_extra=_READ_ENV,
                stdin=stdin,
                ok_codes=ok_codes,
            )
        except GitTimeoutError as exc:
            if deadline is not None:
                raise QueryTimeoutError("search deadline passed") from None
            log.warning("git timed out for code repo %s: %s", spec.name, exc)
            raise QueryTimeoutError(
                f"git timed out reading repo {spec.name!r}; try again or narrow the request"
            ) from None
        except GitError as exc:
            raise _git_failed(spec, exc) from None

    def _resolve(self, spec: RepoSpec) -> str:
        """The default branch's commit (as `git.resolve_commit`, plus the read environment)."""
        ref = f"refs/heads/{spec.default_branch}^{{commit}}"
        out = self._git(spec, ["rev-parse", "--verify", "--quiet", ref], ok_codes=(0, 1))
        commit = out.decode("ascii", errors="replace").strip()
        if not commit:
            raise _not_synced(spec)
        try:
            return _check_oid(commit)
        except ValueError:
            raise _git_output_error(spec, "rev-parse") from None

    def snapshot(self, spec: RepoSpec) -> Snapshot:
        commit = self._resolve(spec)
        cached = self._snapshots.get(spec.name)
        if cached is not None and cached.commit == commit:
            return cached
        snap = self._tree(spec, commit)
        self._snapshots[spec.name] = snap
        return snap

    def tree_at(self, spec: RepoSpec, commit: str) -> Snapshot:
        """Every entry at `commit`; `RepoUnavailableError` if the mirror does not hold it.

        The last tree read per repo is kept, so reading many files at one commit lists the
        tree once.
        """
        cached = self._snapshots.get(spec.name)
        if cached is not None and cached.commit == commit:
            return cached
        try:
            _check_oid(commit)
        except ValueError:
            raise RepoUnavailableError(f"repo {spec.name!r} does not hold that commit") from None
        found = self._git(
            spec, ["rev-parse", "--verify", "--quiet", f"{commit}^{{commit}}"], ok_codes=(0, 1)
        )
        if found.decode("ascii", errors="replace").strip() != commit:
            raise RepoUnavailableError(f"repo {spec.name!r} does not hold that commit")
        snap = self._tree(spec, commit)
        self._snapshots[spec.name] = snap
        return snap

    def _tree(self, spec: RepoSpec, commit: str) -> Snapshot:
        out = self._git(spec, ["ls-tree", "-r", "-l", "-z", "--full-tree", commit])
        return Snapshot(commit=commit, entries=_parse_tree(spec, out))

    def blob(self, spec: RepoSpec, oid: str) -> bytes:
        return self._git(spec, ["cat-file", "blob", _check_oid(oid)])

    def blobs(
        self, spec: RepoSpec, entries: Sequence[Entry], deadline: float
    ) -> Iterator[tuple[Entry, bytes]]:
        for chunk in _chunks(entries, BATCH_BYTES):
            stdin = b"".join(_check_oid(e.oid).encode("ascii") + b"\n" for e in chunk)
            out = self._git(spec, ["cat-file", "--batch"], deadline=deadline, stdin=stdin)
            pos = 0
            for entry in chunk:
                _remaining(deadline)
                data, pos = _batch_record(spec, out, pos, entry)
                yield entry, data

    def files_containing(
        self, spec: RepoSpec, commit: str, literal: str, deadline: float
    ) -> set[str] | None:
        """Text files whose raw bytes hold `literal`, plus every text file with a byte >= 0x80.

        The guard matches redacted text, which is NFKC-normalised with format characters
        removed (and invalid UTF-8 decoded to U+FFFD). Both leave pure ASCII unchanged, so
        only a file with a byte >= 0x80 can hold the literal after decoding without holding
        it raw. Such files are always candidates: keyed on raw bytes alone, the candidate set
        (and so a hit elsewhere in the file) could depend on whether a hidden value holds
        the literal.
        """
        if not _is_utf8(literal):  # git cannot take it as an argument: no prefilter
            return None
        out = self._git(
            spec,
            ["grep", "-l", "-z", "-F", "-I", "-e", literal, _check_oid(commit)],
            deadline=deadline,
            ok_codes=(0, 1),
        )
        return _grep_paths(spec, commit, out) | self._non_ascii_files(spec, commit, deadline)

    def _non_ascii_files(self, spec: RepoSpec, commit: str, deadline: float) -> frozenset[str]:
        """Text files at `commit` holding a byte >= 0x80; cached for the repo's last commit."""
        cached = self._non_ascii.get(spec.name)
        if cached is not None and cached[0] == commit:
            return cached[1]
        out = self._git(
            spec,
            ["grep", "-l", "-z", "-I", "-E", "-e", _NON_ASCII_BYTE, _check_oid(commit)],
            deadline=deadline,
            ok_codes=(0, 1),
        )
        paths = frozenset(_grep_paths(spec, commit, out))
        self._non_ascii[spec.name] = (commit, paths)
        return paths

    def log(
        self,
        spec: RepoSpec,
        commit: str,
        path: str | None,
        since: datetime | None,
        limit: int,
    ) -> list[RawCommit]:
        """First-parent commits from `commit`, newest first (committer dates).

        Each header is framed by a nonce fresh for this call, so no file name can pose as
        a commit. `since` uses `--since-as-filter` (git >= 2.39), which checks every commit.
        Older git gets `--since`, which stops walking at the first commit older than
        `since`: if committer dates on the first-parent chain are out of order, a later-
        dated commit behind an older one is then missed. Either way the result is filtered
        exactly on `since` here (git compares whole seconds and ignores dates it cannot
        parse).
        """
        if limit <= 0:
            return []
        nonce = secrets.token_hex(16)
        args = [
            "--literal-pathspecs",
            "log",
            "-z",
            "--first-parent",
            "--diff-merges=first-parent",
            "--name-only",
            "--no-renames",
            f"--format=%x1e{nonce}%x1f%H%x1f%cI%x1f%s",
            "-n",
            str(limit),
        ]
        since_value = _since_value(since)
        if since_value is not None:
            args.append(f"{_since_flag()}={since_value}")
        args.append(_check_oid(commit))
        if path is not None:
            args += ["--", path]
        commits = _parse_log(spec, self._git(spec, args), nonce)
        return [c for c in commits if since is None or c.date >= since]


class LocalGitCodeReader(GuardedCodeReader):
    """`GuardedCodeReader` over the bare mirrors in `mirror_dir`."""

    def __init__(
        self,
        catalog: RepoCatalog,
        *,
        mirror_dir: Path,
        redaction_secret: bytes,
        limits: CodeLimits = DEFAULT_LIMITS,
        timeout_s: float = 30.0,
    ) -> None:
        super().__init__(
            catalog,
            LocalGitBackend(mirror_dir, timeout_s=timeout_s),
            redaction_secret=redaction_secret,
            limits=limits,
        )


def _not_synced(spec: RepoSpec) -> RepoUnavailableError:
    return RepoUnavailableError(f"repo {spec.name!r} is not synced yet; run `firstline code sync`")


def _git_failed(spec: RepoSpec, exc: GitError) -> RepoUnavailableError:
    log.warning("git failed for code repo %s: %s", spec.name, exc)
    return RepoUnavailableError(f"git failed for repo {spec.name!r}")


def _missing_object(spec: RepoSpec, path: str) -> RepoUnavailableError:
    log.warning("code repo %s: object missing in mirror for path %r", spec.name, path)
    return RepoUnavailableError(f"repo {spec.name!r} is missing an object")


def _git_output_error(spec: RepoSpec, command: str) -> RepoUnavailableError:
    log.warning("unexpected git %s output for code repo %s", command, spec.name)
    return RepoUnavailableError(f"git failed for repo {spec.name!r}")


def _remaining(deadline: float) -> float:
    """Seconds until `deadline`; `QueryTimeoutError` once it has passed."""
    left = deadline - time.monotonic()
    if left <= 0:
        raise QueryTimeoutError("search deadline passed")
    return left


def _check_oid(oid: str) -> str:
    """An object id as git prints it, so it can never be read as an option or a revision."""
    if not _OID_RE.fullmatch(oid):
        raise ValueError("invalid git object id")
    return oid


def _is_utf8(text: str) -> bool:
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _grep_paths(spec: RepoSpec, commit: str, out: bytes) -> set[str]:
    """Paths from `grep -l -z` output (`<commit>:<path>\\0`); non-UTF-8 paths are skipped."""
    prefix = f"{commit}:".encode("ascii")
    paths: set[str] = set()
    for name in out.split(b"\0"):
        if not name:
            continue
        if not name.startswith(prefix):
            raise _git_output_error(spec, "grep")
        try:
            paths.add(name[len(prefix) :].decode("utf-8"))
        except UnicodeDecodeError:
            continue  # never in a snapshot
    return paths


def _parse_tree(spec: RepoSpec, out: bytes) -> dict[str, Entry]:
    """Entries of `ls-tree -r -l -z` output; paths that are not valid UTF-8 are skipped.

    A blob missing from the mirror (size `BAD`) fails the whole snapshot, closed.
    """
    entries: dict[str, Entry] = {}
    for record in out.split(b"\0"):
        if not record:
            continue
        meta, tab, raw_path = record.partition(b"\t")
        fields = meta.split()
        if tab and len(fields) == 4 and fields[3] == b"BAD":
            raise _missing_object(spec, raw_path.decode("utf-8", errors="replace"))
        if not tab or len(fields) != 4 or not (fields[3] == b"-" or fields[3].isdigit()):
            raise _git_output_error(spec, "ls-tree")
        mode, _, oid, size = fields
        try:
            path = raw_path.decode("utf-8")
        except UnicodeDecodeError:
            continue
        kind: Literal["file", "symlink", "other"] = (
            "symlink" if mode == _SYMLINK_MODE else "file" if mode in _FILE_MODES else "other"
        )
        entries[path] = Entry(
            path=path,
            kind=kind,
            size=0 if size == b"-" else int(size),
            oid=oid.decode("ascii", errors="replace"),
            executable=mode == _EXECUTABLE_MODE,
        )
    return entries


def _chunks(entries: Sequence[Entry], budget: int) -> Iterator[list[Entry]]:
    """Consecutive runs of `entries` whose sizes sum to at most `budget` (a larger one alone)."""
    chunk: list[Entry] = []
    used = 0
    for entry in entries:
        if chunk and used + entry.size > budget:
            yield chunk
            chunk, used = [], 0
        chunk.append(entry)
        used += entry.size
    if chunk:
        yield chunk


def _batch_record(spec: RepoSpec, out: bytes, pos: int, entry: Entry) -> tuple[bytes, int]:
    """`entry`'s blob at `pos` in `cat-file --batch` output (`<oid> blob <size>\\n<data>\\n`)."""
    end = out.find(b"\n", pos)
    header = out[pos:end].split(b" ") if end >= 0 else []
    if len(header) == 2:  # `<oid> missing` or `<oid> ambiguous`
        raise _missing_object(spec, entry.path)
    if (
        len(header) != 3
        or header[0] != entry.oid.encode("ascii")
        or header[1] != b"blob"
        or not header[2].isdigit()
    ):
        raise _git_output_error(spec, "cat-file")
    start = end + 1
    stop = start + int(header[2])
    if out[stop : stop + 1] != b"\n":
        raise _git_output_error(spec, "cat-file")
    return out[start:stop], stop + 1


def _since_value(since: datetime | None) -> str | None:
    """`since` for git in UTC ISO form, floored to the second and clamped to git's range.

    None when `since` is before 1970 (every commit git can date is later). `log` then
    filters exactly, so the floor and the clamp never change the result.
    """
    if since is None:
        return None
    stamp = math.floor(since.timestamp())
    if stamp <= 0:
        return None
    utc = datetime.fromtimestamp(min(stamp, _GIT_MAX_TIMESTAMP), UTC)
    return f"{utc:%Y-%m-%dT%H:%M:%SZ}"


@functools.cache
def _since_flag() -> str:
    """`--since-as-filter` if the installed git has it (2.39+), else `--since`; once per process.

    An unreadable or unparseable version counts as unsupported.
    """
    try:
        out = run_git(["version"], git_dir=None, timeout_s=30)
    except GitError as exc:
        log.warning("could not read the git version (%s); recent changes use --since", exc)
        return "--since"
    version = parse_git_version(out.decode("utf-8", errors="replace"))
    if version is not None and version >= _SINCE_AS_FILTER_VERSION:
        return "--since-as-filter"
    log.warning("git older than 2.39 or unknown version; recent changes use --since")
    return "--since"


def _parse_log(spec: RepoSpec, out: bytes, nonce: str) -> list[RawCommit]:
    """Commits from `log -z --name-only` output, newest first.

    Output is NUL-separated: a header `\\x1e<nonce>\\x1f<sha>\\x1f<committer ISO date>\\x1f
    <subject>`, then the commit's files, the first of them after a `\\n` separator. Only a
    token carrying this call's nonce is a header; anything else is a file name. File names
    that are not valid UTF-8 are skipped; so is a commit whose date does not parse.
    """
    frame = b"\x1e" + nonce.encode("ascii") + b"\x1f"
    parsed: list[tuple[bytes, bytes, bytes, list[str]]] = []
    after_header = False
    for token in out.split(b"\0"):
        if after_header and token.startswith(b"\n"):
            token = token[1:]
        after_header = token.startswith(frame)
        if after_header:
            match = _HEADER_RE.fullmatch(token, len(frame))
            if match is None:
                raise _git_output_error(spec, "log")
            parsed.append((match[1], match[2], match[3], []))
        elif token and parsed:
            try:
                parsed[-1][3].append(token.decode("utf-8"))
            except UnicodeDecodeError:
                continue
    commits: list[RawCommit] = []
    for sha, iso, subject, files in parsed:
        try:
            date = datetime.fromisoformat(iso.decode("ascii"))
        except (UnicodeDecodeError, ValueError):
            date = None
        if date is None or date.utcoffset() is None:
            log.warning("code repo %s: skipped a commit with an unreadable date", spec.name)
            continue
        commits.append(
            RawCommit(
                sha=sha.decode("ascii"),
                date=date,
                subject=subject.decode("utf-8", errors="replace"),
                files=tuple(files),
            )
        )
    return commits
