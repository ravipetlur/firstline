"""`SnapshotWriter`: writes one redacted repo snapshot to `<root>/<repo>/`, safely.

The guard decides what a snapshot holds and redacts it; this module only writes. It never
writes outside `<root>/<repo>` and never follows a symlink inside it:

- `<root>` is resolved to an absolute path and created (`0700`) if missing; the caller
  chose it, so symlinks above it are fine. A root that cannot be used (a file, not
  writable, cannot be created) is an `InvalidRequestError`.
- `<root>/<repo>` must not exist yet (`InvalidRequestError`); it is created here and
  opened with `O_NOFOLLOW`, so a snapshot never mixes with or overwrites another.
- Every path is repo-relative and clean (`normalize_path` leaves it unchanged: no `..`,
  no absolute path, no backslash or control character); anything else is refused.
- Directories below the repo dir are created here and opened one component at a time,
  relative to their parent, with `O_DIRECTORY | O_NOFOLLOW`; files are created with
  `O_CREAT | O_EXCL | O_NOFOLLOW`. Nothing is ever followed or overwritten. A symlink
  found in the destination means something else writes into the tree: the write fails
  with `PathNotAllowedError` and the export stops. A name this filesystem cannot hold
  (names that differ only by case or Unicode normalisation on a case- or
  normalisation-insensitive filesystem, a name too long, a file where a directory is
  needed) fails with `UnwritablePathError`, and the export skips that file. A file that
  cannot be written completely is removed.

Files are `0444` once written. `seal` (run by `__exit__`, also after a failure) makes
the directories created here `0555`, deepest first and the repo dir last.
"""

from __future__ import annotations

import contextlib
import errno
import os
import stat
from collections.abc import Sequence
from pathlib import Path
from types import TracebackType

from firstline.connectors.code.paths import normalize_path
from firstline.ports.code import InvalidRequestError, PathNotAllowedError

FILE_MODE = 0o444
DIR_MODE = 0o555
_PRIVATE_DIR_MODE = 0o700  # the root when created here, and every directory while writing
_PRIVATE_FILE_MODE = 0o600
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_FILE_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
# Creating or opening a name fails like this when the filesystem cannot hold it.
_UNWRITABLE_ERRNOS = frozenset(
    {errno.EEXIST, errno.ENAMETOOLONG, errno.ENOTDIR, errno.EISDIR, errno.EILSEQ, errno.EINVAL}
)
_SYMLINK_FOUND = "snapshot destination contains a symlink"


class UnwritablePathError(OSError):
    """The destination cannot hold this path (a name clash, too long, invalid, ...)."""


class SnapshotWriter:
    """Creates `<root>/<name>/` and writes read-only files below it; see the module doc."""

    def __init__(self, root: Path, name: str) -> None:
        if "/" in name:
            raise PathNotAllowedError(f"{name!r} is not a safe snapshot directory name")
        _parts(name)  # refuses "", ".", "..", backslashes and control characters
        try:
            root = root.resolve()
            root.mkdir(mode=_PRIVATE_DIR_MODE, parents=True, exist_ok=True)
            root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        except (OSError, RuntimeError) as exc:
            raise InvalidRequestError(f"the snapshot root is not usable ({_reason(exc)})") from None
        try:
            try:
                os.mkdir(name, _PRIVATE_DIR_MODE, dir_fd=root_fd)
            except FileExistsError:
                raise InvalidRequestError(
                    f"a snapshot of repo {name!r} already exists in this root; "
                    "export into a new root"
                ) from None
            except OSError as exc:
                raise InvalidRequestError(
                    f"cannot create a snapshot in this root ({_reason(exc)})"
                ) from None
            try:
                self._repo_fd = os.open(name, _DIR_FLAGS, dir_fd=root_fd)
            except OSError as exc:
                with contextlib.suppress(OSError):
                    os.rmdir(name, dir_fd=root_fd)  # just created and still empty
                if exc.errno == errno.ELOOP:
                    raise PathNotAllowedError(_SYMLINK_FOUND) from None
                raise InvalidRequestError(
                    f"cannot open the snapshot directory ({_reason(exc)})"
                ) from None
        finally:
            os.close(root_fd)
        self.repo_dir = root / name
        self._dirs: set[tuple[str, ...]] = set()  # directories created below the repo dir
        self._sealed = False

    def __enter__(self) -> SnapshotWriter:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        # After a failure, seal what was written but let the original error propagate.
        self.seal(best_effort=exc_type is not None)

    def write(self, path: str, data: bytes) -> None:
        """Create the repo-relative `path` holding `data`, mode `0444`.

        Raises `PathNotAllowedError` for a path that is not clean or a symlink in the
        destination, `UnwritablePathError` when this filesystem cannot hold the path, and
        `OSError` for any other failure.
        """
        if self._sealed:
            raise RuntimeError("the snapshot is sealed")
        *parents, base = _parts(path)
        dir_fd = self._open_dir(parents, create=True, path=path)
        try:
            try:
                fd = os.open(base, _FILE_FLAGS, _PRIVATE_FILE_MODE, dir_fd=dir_fd)
            except OSError as exc:
                _refuse(exc, path, base, dir_fd)
                raise
            try:
                _write_all(fd, data)
                os.fchmod(fd, FILE_MODE)
            except BaseException:
                with contextlib.suppress(OSError):
                    os.unlink(base, dir_fd=dir_fd)  # never leave a partial file behind
                raise
            finally:
                os.close(fd)
        finally:
            os.close(dir_fd)

    def seal(self, *, best_effort: bool = False) -> None:
        """Make every directory created here `0555`, deepest first, the repo dir last.

        With `best_effort` (after a failed export) errors are suppressed, so as much as
        possible ends up read-only. Writing is refused afterwards.
        """
        if self._sealed:
            return
        self._sealed = True
        try:
            for parts in sorted(self._dirs, key=len, reverse=True):
                try:
                    fd = self._open_dir(parts, create=False, path="/".join(parts))
                    try:
                        os.fchmod(fd, DIR_MODE)
                    finally:
                        os.close(fd)
                except OSError:
                    if not best_effort:
                        raise
            try:
                os.fchmod(self._repo_fd, DIR_MODE)
            except OSError:
                if not best_effort:
                    raise
        finally:
            os.close(self._repo_fd)

    def _open_dir(self, parts: Sequence[str], *, create: bool, path: str) -> int:
        """An fd for the directory `parts` below the repo dir, never following a symlink.

        With `create`, missing components are made (and remembered for `seal`), and a
        failure is classified as for a file (see `_refuse`).
        """
        fd = os.dup(self._repo_fd)
        try:
            for depth, part in enumerate(parts, start=1):
                try:
                    if create:
                        try:
                            os.mkdir(part, _PRIVATE_DIR_MODE, dir_fd=fd)
                            self._dirs.add(tuple(parts[:depth]))
                        except FileExistsError:
                            pass  # made earlier in this run, or not ours: the open decides
                    child = os.open(part, _DIR_FLAGS, dir_fd=fd)
                except OSError as exc:
                    if create:
                        _refuse(exc, path, part, fd)
                    raise
                os.close(fd)
                fd = child
        except BaseException:
            os.close(fd)
            raise
        return fd


def _refuse(exc: OSError, path: str, name: str, dir_fd: int) -> None:
    """Raise the writer's own error for `exc`, a failure to create or open `name`.

    A symlink there (`O_NOFOLLOW` gives `ELOOP`, or the name is a link): something else
    writes into the destination, so `PathNotAllowedError` stops the export. A name the
    filesystem cannot hold: `UnwritablePathError`, and the export skips the file. Returns
    for any other failure, which the caller re-raises.
    """
    if exc.errno == errno.ELOOP or _is_symlink(name, dir_fd):
        raise PathNotAllowedError(_SYMLINK_FOUND) from None
    if exc.errno in _UNWRITABLE_ERRNOS:
        raise UnwritablePathError(
            exc.errno, f"{path!r} cannot be created here: {_reason(exc)}"
        ) from None


def _is_symlink(name: str, dir_fd: int) -> bool:
    try:
        return stat.S_ISLNK(os.lstat(name, dir_fd=dir_fd).st_mode)
    except OSError:
        return False


def _reason(exc: BaseException) -> str:
    """A short, path-free description of `exc`, safe to show the model."""
    if isinstance(exc, OSError) and exc.strerror:
        return exc.strerror
    return type(exc).__name__


def _parts(path: str) -> list[str]:
    """The segments of a clean repo-relative path; `PathNotAllowedError` otherwise."""
    if normalize_path(path) != path:
        raise PathNotAllowedError(f"{path!r} is not a clean repo-relative path")
    return path.split("/")


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError("short write")
        view = view[written:]
