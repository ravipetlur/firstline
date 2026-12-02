import json
import os
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from firstline.config import ConfigError, GitCredentialConfig, SecretRef
from firstline.connectors.code import git as git_mod
from firstline.connectors.code.catalog import RepoSpec
from firstline.connectors.code.git import (
    SYNC_FILE,
    GitError,
    GitNotFoundError,
    GitTimeoutError,
    credential_for,
    git_env,
    git_version,
    last_sync,
    ls_remote,
    mirror_path,
    parse_git_version,
    run_git,
    sync_mirror,
)

GIT_TEST_ENV = {
    **os.environ,
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "fixture",
    "GIT_AUTHOR_EMAIL": "fixture@example.com",
    "GIT_COMMITTER_NAME": "fixture",
    "GIT_COMMITTER_EMAIL": "fixture@example.com",
}


def g(cwd: Path, *args: str) -> str:
    out = subprocess.run(
        ["git", *args], cwd=cwd, env=GIT_TEST_ENV, check=True, capture_output=True, text=True
    )
    return out.stdout.strip()


def commit(src: Path, name: str) -> str:
    (src / name).write_text(f"content {name}\n")
    g(src, "add", name)
    g(src, "commit", "-q", "-m", name)
    return g(src, "rev-parse", "HEAD")


def make_source(tmp_path: Path) -> Path:
    src = tmp_path / "src"
    src.mkdir()
    g(src, "init", "-q", "-b", "main")
    commit(src, "a.txt")
    commit(src, "b.txt")
    return src


def spec_for(src: Path) -> RepoSpec:
    return RepoSpec(name="demo", url=f"file://{src}", default_branch="main")


def test_git_env_is_minimal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FIRSTLINE_TEST_LEAK", "x")
    env = git_env()
    assert "FIRSTLINE_TEST_LEAK" not in env
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert env["GIT_CONFIG_GLOBAL"] == os.devnull


def test_sync_creates_bare_mirror(tmp_path: Path) -> None:
    src = make_source(tmp_path)
    head = g(src, "rev-parse", "HEAD")
    res = sync_mirror(spec_for(src), tmp_path / "m")
    assert res.ok and res.commit == head and res.error is None
    mirror = mirror_path(tmp_path / "m", "demo")
    assert (mirror / "HEAD").exists() and (mirror / "objects").is_dir()
    assert not (mirror / "a.txt").exists() and not (mirror / "src").exists()
    assert g(mirror, "config", "--get", "core.bare") == "true"
    assert [p.name for p in (tmp_path / "m").iterdir()] == ["demo.git"]
    cfg = (mirror / "config").read_text()
    assert "url" not in cfg and "token" not in cfg


def test_sync_records_time_and_commit(tmp_path: Path) -> None:
    src = make_source(tmp_path)
    before = datetime.now(UTC).replace(microsecond=0)
    res = sync_mirror(spec_for(src), tmp_path / "m")
    mirror = mirror_path(tmp_path / "m", "demo")
    record = json.loads((mirror / SYNC_FILE).read_text())
    assert set(record) == {"synced_at", "commit"} and record["commit"] == res.commit
    synced = datetime.fromisoformat(record["synced_at"])
    assert synced.utcoffset() == timedelta(0)
    assert before <= synced <= datetime.now(UTC)
    assert last_sync(mirror) == synced
    assert [p.name for p in mirror.iterdir() if p.name.startswith(".firstline")] == []  # no temp
    new = commit(src, "c.txt")
    assert sync_mirror(spec_for(src), tmp_path / "m").ok
    assert json.loads((mirror / SYNC_FILE).read_text())["commit"] == new


def test_failed_sync_writes_no_record(tmp_path: Path) -> None:
    src = make_source(tmp_path)
    missing = RepoSpec(name="demo", url=f"file://{src}", default_branch="release")
    assert not sync_mirror(missing, tmp_path / "m").ok
    mirror = mirror_path(tmp_path / "m", "demo")
    assert (mirror / "HEAD").exists() and not (mirror / SYNC_FILE).exists()
    assert last_sync(mirror) is None


@pytest.mark.parametrize(
    "content", ["", "{", "[]", '{"synced_at": "yesterday"}', '{"synced_at": "2026-11-01T10:00:00"}']
)
def test_unreadable_sync_record_is_unknown(tmp_path: Path, content: str) -> None:
    (tmp_path / SYNC_FILE).write_text(content)
    assert last_sync(tmp_path) is None


def test_deeply_nested_sync_record_is_unknown(tmp_path: Path) -> None:
    (tmp_path / SYNC_FILE).write_text("[" * 100000)
    assert last_sync(tmp_path) is None


def test_future_dated_sync_record_is_unknown(tmp_path: Path) -> None:
    future = (datetime.now(UTC) + timedelta(days=2)).isoformat()
    (tmp_path / SYNC_FILE).write_text(json.dumps({"synced_at": future, "commit": "a" * 40}))
    assert last_sync(tmp_path) is None


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("git version 2.54.0 (Apple Git-157)\n", (2, 54)),
        ("git version 2.39.0", (2, 39)),
        ("git version 2.43.0.windows.1", (2, 43)),
        ("git version 3.0", (3, 0)),
        ("git version 2", None),
        ("version 2.40.0", None),
        ("", None),
    ],
)
def test_parse_git_version(text: str, expected: tuple[int, int] | None) -> None:
    assert parse_git_version(text) == expected


def test_git_version_reads_installed_git() -> None:
    version = git_version()
    assert version is not None and version >= (2, 0)


def test_git_version_without_git(monkeypatch: pytest.MonkeyPatch) -> None:
    def missing(*_a: object, **_k: object) -> object:
        raise FileNotFoundError("git")

    monkeypatch.setattr(git_mod.subprocess, "Popen", missing)
    with pytest.raises(GitNotFoundError, match="git executable not found"):
        git_version()


def test_sync_is_incremental(tmp_path: Path) -> None:
    src = make_source(tmp_path)
    first = sync_mirror(spec_for(src), tmp_path / "m")
    new = commit(src, "c.txt")
    second = sync_mirror(spec_for(src), tmp_path / "m")
    assert first.ok and second.ok and second.commit == new != first.commit


def test_sync_failure_is_reported(tmp_path: Path) -> None:
    spec = RepoSpec(name="demo", url=f"file://{tmp_path}/missing", default_branch="main")
    res = sync_mirror(spec, tmp_path / "m")
    assert not res.ok and res.commit is None
    assert res.error is not None and res.error.startswith("git fetch failed")


def test_hooks_never_run(tmp_path: Path) -> None:
    src = make_source(tmp_path)
    assert sync_mirror(spec_for(src), tmp_path / "m").ok
    hooks = mirror_path(tmp_path / "m", "demo") / "hooks"
    hooks.mkdir(exist_ok=True)
    hook = hooks / "reference-transaction"
    hook.write_text(f"#!/bin/sh\ntouch {tmp_path / 'ran'}\n")
    hook.chmod(0o755)
    commit(src, "c.txt")
    assert sync_mirror(spec_for(src), tmp_path / "m").ok
    assert not (tmp_path / "ran").exists()


def cred() -> GitCredentialConfig:
    return GitCredentialConfig(host="git.example.com", token=SecretRef("env:FL_TEST_TOKEN"))


def test_credentials_reach_git_only_via_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FL_TEST_TOKEN", "tok-FAKE")
    args, env = credential_for("https://git.example.com/a.git", [cred()])
    assert not any("tok-FAKE" in a for a in args)
    assert env["FIRSTLINE_GIT_PASSWORD"] == "tok-FAKE"
    out = run_git(
        [*args, "credential", "fill"],
        git_dir=None,
        timeout_s=10,
        env_extra=env,
        stdin=b"protocol=https\nhost=git.example.com\n\n",
    )
    assert b"password=tok-FAKE" in out
    assert credential_for("ssh://git.example.com/a.git", [cred()]) == ([], {})
    assert credential_for("https://other.example.com/a.git", [cred()]) == ([], {})


def test_missing_credential_env_fails_sync(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("FL_TEST_TOKEN", raising=False)
    spec = RepoSpec(name="demo", url="https://git.example.com/a.git")
    res = sync_mirror(spec, tmp_path / "m", credentials=[cred()])
    assert not res.ok and res.error is not None and "FL_TEST_TOKEN" in res.error
    assert not (tmp_path / "m" / "demo.git").exists()


def test_timeout_maps_to_git_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    killed: list[int] = []

    class FakeProc:
        pid = 424242
        returncode = -9

        def __init__(self, *_a: object, **_k: object) -> None:
            pass

        def communicate(self, input: bytes | None = None, timeout: float | None = None) -> object:
            raise subprocess.TimeoutExpired(cmd="git", timeout=1)

        def wait(self) -> int:
            return -9

    monkeypatch.setattr(git_mod.subprocess, "Popen", FakeProc)
    monkeypatch.setattr(git_mod.os, "killpg", lambda pid, _sig: killed.append(pid))
    with pytest.raises(GitTimeoutError):
        run_git(["--version"], git_dir=None, timeout_s=1)
    assert killed == [424242]


def test_sanitise_strips_userinfo() -> None:
    out = git_mod._sanitise("fatal: https://user:pw@h.example/x.git denied")  # pyright: ignore[reportPrivateUsage]
    assert "pw" not in out and "user" not in out


def test_helper_is_scoped_to_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FL_TEST_TOKEN", "tok-FAKE")
    args, env = credential_for("https://git.example.com/a.git", [cred()])
    ok = run_git(
        [*args, "credential", "fill"],
        git_dir=None,
        timeout_s=10,
        env_extra=env,
        stdin=b"protocol=https\nhost=git.example.com\n\n",
    )
    assert b"password=tok-FAKE" in ok
    try:
        other = run_git(
            [*args, "credential", "fill"],
            git_dir=None,
            timeout_s=10,
            env_extra=env,
            stdin=b"protocol=https\nhost=evil.example.net\n\n",
        )
    except GitError as exc:
        assert "tok-FAKE" not in str(exc)
    else:
        assert b"tok-FAKE" not in other
    pargs, _ = credential_for("https://Git.Example.com:8443/a.git", [cred()])
    assert pargs[1].startswith("credential.https://git.example.com:8443.helper=")


def test_cwd_repo_config_is_ignored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    good = make_source(tmp_path)
    evil = tmp_path / "evil"
    evil.mkdir()
    g(evil, "init", "-q", "-b", "main")
    commit(evil, "x.txt")
    work = tmp_path / "work"
    work.mkdir()
    g(work, "init", "-q", "-b", "main")
    g(work, "config", f"url.file://{evil}.insteadOf", f"file://{good}")
    monkeypatch.chdir(work)
    assert ls_remote(spec_for(good)) == g(good, "rev-parse", "HEAD")


def test_ls_remote_exact_ref_match(tmp_path: Path) -> None:
    src = make_source(tmp_path)
    main = g(src, "rev-parse", "HEAD")
    g(src, "checkout", "-q", "-b", "a/refs/heads/main")
    commit(src, "d.txt")
    g(src, "checkout", "-q", "main")
    assert ls_remote(spec_for(src)) == main


def test_mirror_stores_no_url_or_fetch_head(tmp_path: Path) -> None:
    src = make_source(tmp_path)
    assert sync_mirror(spec_for(src), tmp_path / "m").ok
    mirror = mirror_path(tmp_path / "m", "demo")
    assert not (mirror / "FETCH_HEAD").exists()
    assert g(mirror, "symbolic-ref", "HEAD") == "refs/heads/main"
    for p in mirror.rglob("*"):
        if p.is_file() and "objects" not in p.parts:
            assert str(src).encode() not in p.read_bytes()


def test_sync_oserror_is_reported(tmp_path: Path) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("x")
    res = sync_mirror(spec_for(make_source(tmp_path)), blocker / "m")
    assert not res.ok and res.error


def test_ls_remote_missing_credential_env_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FL_TEST_TOKEN", raising=False)
    spec = RepoSpec(name="demo", url="https://git.example.com/a.git")
    with pytest.raises(ConfigError, match="FL_TEST_TOKEN"):
        ls_remote(spec, credentials=[cred()])


def test_nonzero_exit_is_sanitised() -> None:
    with pytest.raises(GitError, match=r"^git fetch failed \(exit \d+\)") as exc:
        run_git(["fetch", "file:///nonexistent-firstline-path"], git_dir=None, timeout_s=10)
    assert "\n" not in str(exc.value)


def test_ls_remote_file_url(tmp_path: Path) -> None:
    src = make_source(tmp_path)
    assert ls_remote(spec_for(src)) == g(src, "rev-parse", "HEAD")
    bad = RepoSpec(name="demo", url=f"file://{src}", default_branch="nope")
    with pytest.raises(GitError):
        ls_remote(bad)
