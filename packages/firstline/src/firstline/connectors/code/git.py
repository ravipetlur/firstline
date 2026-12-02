"""Hardened `git` subprocess runner and read-only mirror sync.

Every call uses a fixed argv (no shell), a timeout, an allowlisted environment and no hooks.
Mirrors are bare repos fed by `git fetch` only; nothing here pushes or creates a working tree.
Credentials travel in the environment of the child process and are read by an inline helper;
they never appear in argv, URLs, the mirror's config, exception messages or logs.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import signal
import subprocess
import tempfile
from collections.abc import Container, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from firstline.config import ConfigError, GitCredentialConfig
from firstline.connectors.code.catalog import RepoSpec, url_host

ENV_ALLOWLIST = (
    "PATH",
    "HOME",
    "LANG",
    "TMPDIR",
    "SSH_AUTH_SOCK",
    "HTTPS_PROXY",
    "https_proxy",
    "HTTP_PROXY",
    "http_proxy",
    "NO_PROXY",
    "no_proxy",
    "ALL_PROXY",
    "all_proxy",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "GIT_SSL_CAINFO",
)

BASE_ARGS = (
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "core.fsmonitor=false",
    "-c",
    "credential.helper=",
    "-c",
    "gc.autoDetach=false",
    "-c",
    "submodule.recurse=false",
    "-c",
    "http.followRedirects=false",
)

CREDENTIAL_HELPER = (
    '!f() { test "$1" = get && printf "username=%s\\npassword=%s\\n" '
    '"$FIRSTLINE_GIT_USERNAME" "$FIRSTLINE_GIT_PASSWORD"; }; f'
)

_URL_USERINFO_RE = re.compile(r"://[^/@\s]*@")
_MAX_ERROR_CHARS = 200
_VERSION_RE = re.compile(r"git version (\d+)\.(\d+)")

SYNC_FILE = "firstline-sync.json"  # in each mirror: {"synced_at": <UTC ISO>, "commit": <sha>}


class GitError(Exception):
    """A git failure. The message is already sanitised."""


class GitTimeoutError(GitError):
    pass


class GitNotFoundError(GitError):
    """The git executable is not installed (or not on PATH)."""


def git_env(extra: Mapping[str, str] | None = None) -> dict[str, str]:
    env = {k: os.environ[k] for k in ENV_ALLOWLIST if k in os.environ}
    env.update(
        {
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_ALLOW_PROTOCOL": "https:ssh:file",
            "GIT_SSH_COMMAND": "ssh -o BatchMode=yes",
            "GIT_OPTIONAL_LOCKS": "0",
            "LC_ALL": "C",
        }
    )
    if extra:
        env.update(extra)
    return env


def _sanitise(text: str) -> str:
    return _URL_USERINFO_RE.sub("://***@", text)


def _subcommand(args: Sequence[str]) -> str:
    """First argument that is not a leading `-c key=value` pair."""
    i = 0
    while i + 1 < len(args) and args[i] == "-c":
        i += 2
    return args[i] if i < len(args) else "git"


def run_git(
    args: Sequence[str],
    *,
    git_dir: Path | None,
    timeout_s: float,
    env_extra: Mapping[str, str] | None = None,
    stdin: bytes | None = None,
    ok_codes: Container[int] = (0,),
) -> bytes:
    argv = ["git", *BASE_ARGS]
    if git_dir is not None:
        argv.append(f"--git-dir={git_dir}")
    argv.extend(args)
    # Run in an empty private directory so repo discovery never reads a repository's config.
    with tempfile.TemporaryDirectory(prefix="firstline-git-") as cwd:
        env = git_env(env_extra)
        env["GIT_CEILING_DIRECTORIES"] = str(Path(cwd).parent)
        try:
            proc = subprocess.Popen(
                argv,
                shell=False,
                stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
                cwd=cwd,
                start_new_session=True,
            )
        except FileNotFoundError:
            raise GitNotFoundError("git executable not found") from None
        except OSError as exc:
            raise GitError(f"git could not be started: {exc.strerror or 'os error'}") from None
        try:
            stdout, stderr = proc.communicate(input=stdin, timeout=timeout_s)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                proc.kill()
            proc.wait()
            raise GitTimeoutError(
                f"git {_subcommand(args)} timed out after {timeout_s:g}s"
            ) from None
    returncode = proc.returncode
    if returncode not in ok_codes:
        text = stderr.decode("utf-8", errors="replace").strip()
        first = _sanitise(text.splitlines()[0]) if text else ""
        raise GitError(
            f"git {_subcommand(args)} failed (exit {returncode}): {first[:_MAX_ERROR_CHARS]}"
        )
    return stdout


def parse_git_version(text: str) -> tuple[int, int] | None:
    """(major, minor) from `git version X.Y...` output; None if it does not parse."""
    match = _VERSION_RE.match(text.strip())
    return None if match is None else (int(match[1]), int(match[2]))


def git_version(timeout_s: float = 30) -> tuple[int, int] | None:
    """The installed git's (major, minor); None if unparseable.

    Raises `GitNotFoundError` when git is missing, `GitError` when it fails.
    """
    out = run_git(["version"], git_dir=None, timeout_s=timeout_s)
    return parse_git_version(out.decode("utf-8", errors="replace"))


def credential_for(
    url: str, credentials: Sequence[GitCredentialConfig]
) -> tuple[list[str], dict[str, str]]:
    host = url_host(url)
    if host is None:
        return [], {}
    port = urlsplit(url).port
    netloc = host if port is None else f"{host}:{port}"
    for cred in credentials:
        if cred.host == host:
            token = cred.token.resolve(f"git credential for {cred.host}")
            return (
                ["-c", f"credential.https://{netloc}.helper={CREDENTIAL_HELPER}"],
                {"FIRSTLINE_GIT_USERNAME": cred.username, "FIRSTLINE_GIT_PASSWORD": token},
            )
    return [], {}


def mirror_path(mirror_dir: Path, name: str) -> Path:
    return mirror_dir / f"{name}.git"


@dataclass(frozen=True)
class SyncResult:
    name: str
    ok: bool
    commit: str | None = None
    error: str | None = None


def resolve_commit(git_dir: Path, branch: str, timeout_s: float) -> str | None:
    out = run_git(
        ["rev-parse", "--verify", "--quiet", f"refs/heads/{branch}^{{commit}}"],
        git_dir=git_dir,
        timeout_s=timeout_s,
        ok_codes=(0, 1),
    )
    sha = out.decode("ascii", errors="replace").strip()
    return sha or None


def sync_mirror(
    spec: RepoSpec,
    mirror_dir: Path,
    *,
    credentials: Sequence[GitCredentialConfig] = (),
    timeout_s: float = 300,
) -> SyncResult:
    """Fetch the default branch into a bare mirror. Never raises for git or credential errors."""
    try:
        cred_args, cred_env = credential_for(spec.url, credentials)
        path = mirror_path(mirror_dir, spec.name)
        mirror_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
        if not (path / "HEAD").exists():
            run_git(
                [
                    "init",
                    "--bare",
                    "-q",
                    "--template=",
                    f"--initial-branch={spec.default_branch}",
                    "--",
                    str(path),
                ],
                git_dir=None,
                timeout_s=60,
            )
        branch = spec.default_branch
        run_git(
            [
                *cred_args,
                "fetch",
                "--no-tags",
                "--prune",
                "--no-recurse-submodules",
                "--quiet",
                "--no-write-fetch-head",
                spec.url,
                f"+refs/heads/{branch}:refs/heads/{branch}",
            ],
            git_dir=path,
            timeout_s=timeout_s,
            env_extra=cred_env,
        )
        commit = resolve_commit(path, branch, 60)
        if commit is None:
            return SyncResult(spec.name, False, error=f"branch {branch} not found after fetch")
        _write_sync_record(path, commit)
        return SyncResult(spec.name, True, commit=commit)
    except (GitError, ConfigError) as exc:
        return SyncResult(spec.name, False, error=str(exc))
    except OSError as exc:
        return SyncResult(spec.name, False, error=f"mirror directory error: {exc.strerror}")


def _write_sync_record(git_dir: Path, commit: str) -> None:
    """Record a successful sync in `<mirror>/SYNC_FILE`, atomically (temp file + rename)."""
    record = {"synced_at": datetime.now(UTC).isoformat(timespec="seconds"), "commit": commit}
    fd, tmp = tempfile.mkstemp(prefix=".firstline-sync-", suffix=".tmp", dir=git_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(record) + "\n")
        os.replace(tmp, git_dir / SYNC_FILE)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def last_sync(git_dir: Path) -> datetime | None:
    """When `sync_mirror` last succeeded for this mirror; None if unknown or unreadable."""
    try:
        record: Any = json.loads((git_dir / SYNC_FILE).read_text(encoding="utf-8"))
        synced = datetime.fromisoformat(record["synced_at"])
    except Exception:  # unreadable or malformed stamp (RecursionError included): unknown
        return None
    if synced.utcoffset() is None or synced > datetime.now(UTC):
        return None  # naive, or dated in the future: not a usable sync time
    return synced


def ls_remote(
    spec: RepoSpec,
    *,
    credentials: Sequence[GitCredentialConfig] = (),
    timeout_s: float = 30,
) -> str:
    """Return the branch sha. Callers catch both `GitError` and `ConfigError` (missing secret)."""
    cred_args, cred_env = credential_for(spec.url, credentials)
    out = run_git(
        [*cred_args, "ls-remote", spec.url, f"refs/heads/{spec.default_branch}"],
        git_dir=None,
        timeout_s=timeout_s,
        env_extra=cred_env,
    )
    ref = f"refs/heads/{spec.default_branch}"
    for line in out.decode("utf-8", errors="replace").splitlines():
        sha, _, name = line.partition("\t")
        if name.strip() == ref and sha:
            return sha
    raise GitError(f"branch {spec.default_branch} not found on remote")
