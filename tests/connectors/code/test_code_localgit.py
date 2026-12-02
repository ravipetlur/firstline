import logging
import os
import re
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from contract.code_reader_contract import SUBJECTS, CodeReaderContract
from contract.code_repo import (
    REPO,
    TEST_LIMITS,
    build_git_repo,
    commit_dates,
    final_files,
    fixture_git,
    spec,
)

from firstline.connectors.code import localgit
from firstline.connectors.code.catalog import RepoCatalog, RepoSpec
from firstline.connectors.code.git import GitError, GitTimeoutError, mirror_path, sync_mirror
from firstline.connectors.code.guarded import Entry
from firstline.connectors.code.localgit import LocalGitBackend, LocalGitCodeReader
from firstline.ports.code import QueryTimeoutError, RepoUnavailableError

SECRET = b"localgit-test"


def _reader(repo_spec: RepoSpec, mirrors: Path, **kwargs: Any) -> LocalGitCodeReader:
    catalog = RepoCatalog(repos=(repo_spec,))
    return LocalGitCodeReader(catalog, mirror_dir=mirrors, redaction_secret=SECRET, **kwargs)


def _sync(repo_spec: RepoSpec, mirrors: Path) -> RepoSpec:
    result = sync_mirror(repo_spec, mirrors)
    assert result.ok, result.error
    return repo_spec


def _make_repo(dest: Path, files: dict[str, bytes]) -> Path:
    dest.mkdir(parents=True)
    fixture_git(dest, "init", "-q", "-b", "main")
    for path, data in files.items():
        (dest / path).parent.mkdir(parents=True, exist_ok=True)
        (dest / path).write_bytes(data)
    fixture_git(dest, "add", "-A")
    fixture_git(dest, "commit", "-q", "-m", "Add files")
    return dest


def _every_call(reader: LocalGitCodeReader) -> list[Callable[[], object]]:
    return [
        lambda: reader.read(REPO, "README.md"),
        lambda: reader.search(REPO, "currency mismatch"),
        lambda: reader.search(REPO, "currency", regex=True),
        lambda: reader.list_paths(REPO),
        lambda: reader.recent_changes(REPO),
    ]


@pytest.fixture(scope="module")
def contract_mirror(tmp_path_factory: pytest.TempPathFactory) -> tuple[RepoSpec, Path]:
    """The contract repo, built and synced once; every test only reads it."""
    base = tmp_path_factory.mktemp("localgit")
    src = build_git_repo(base / "src")
    mirrors = base / "mirrors"
    return _sync(spec(f"file://{src}"), mirrors), mirrors


class TestLocalGitContract(CodeReaderContract):
    __test__ = True

    @pytest.fixture
    def reader(self, contract_mirror: tuple[RepoSpec, Path]) -> LocalGitCodeReader:
        repo_spec, mirrors = contract_mirror
        return _reader(repo_spec, mirrors, limits=TEST_LIMITS)


def test_reads_fixed_ref_until_sync(tmp_path: Path) -> None:
    src = build_git_repo(tmp_path / "src")
    mirrors = tmp_path / "mirrors"
    repo_spec = _sync(spec(f"file://{src}"), mirrors)
    reader = _reader(repo_spec, mirrors)
    old = reader.read(REPO, "README.md")
    assert old.text == "# Web app\nSynthetic fixture repo."
    (src / "README.md").write_bytes(b"# Web app v2\n")
    fixture_git(src, "commit", "-q", "-am", "Update readme")
    still = reader.read(REPO, "README.md")
    assert (still.text, still.commit) == (old.text, old.commit)
    assert reader.search(REPO, "Web app v2") == []
    assert [c.subject for c in reader.recent_changes(REPO)][0] == SUBJECTS[0]
    _sync(repo_spec, mirrors)
    new = reader.read(REPO, "README.md")
    assert new.text == "# Web app v2"
    assert new.commit == fixture_git(src, "rev-parse", "HEAD") != old.commit
    assert [h.path for h in reader.search(REPO, "Web app v2")] == ["README.md"]
    assert reader.recent_changes(REPO)[0].subject == "Update readme"


def test_unsynced_repo_is_unavailable(tmp_path: Path) -> None:
    reader = _reader(spec(f"file://{tmp_path}/upstream"), tmp_path / "mirrors")
    for call in _every_call(reader):
        with pytest.raises(RepoUnavailableError, match="not synced yet; run `firstline code sync`"):
            call()


def test_missing_branch_is_unavailable(tmp_path: Path) -> None:
    src = build_git_repo(tmp_path / "src")
    mirrors = tmp_path / "mirrors"
    release = RepoSpec(name=REPO, url=f"file://{src}", default_branch="release")
    result = sync_mirror(release, mirrors)
    assert not result.ok and result.error
    assert (mirror_path(mirrors, REPO) / "HEAD").exists()  # the mirror exists, the branch not
    reader = _reader(release, mirrors)
    for call in _every_call(reader):
        with pytest.raises(RepoUnavailableError):
            call()


def test_latin1_and_unicode_paths(tmp_path: Path) -> None:
    name = "docs/café notes.md"
    src = _make_repo(tmp_path / "src", {name: b"caf\xe9 au lait\n", "docs/plain.md": b"plain\n"})
    # A path that is not valid UTF-8, put straight into the index (some file systems
    # refuse such names); it holds the query too, so the prefilter sees it.
    oid = fixture_git(src, "hash-object", "-w", "--stdin", stdin=b"au lait too\n")
    bad = os.fsdecode(b"docs/bad\xff.md")
    fixture_git(src, "update-index", "--add", "--cacheinfo", f"100644,{oid},{bad}")
    fixture_git(src, "commit", "-q", "-m", "Add a path that is not UTF-8")
    mirrors = tmp_path / "mirrors"
    reader = _reader(_sync(spec(f"file://{src}"), mirrors), mirrors)
    assert reader.list_paths(REPO) == [name, "docs/plain.md"]
    hits = reader.search(REPO, "au lait")
    assert [(h.path, h.line) for h in hits] == [(name, 1)]
    assert hits[0].snippet == "caf\ufffd au lait"
    assert reader.read(REPO, name).text == "caf\ufffd au lait"
    # U+FFFD exists only in the decoded text; the file has bytes >= 0x80, so it stays a
    # prefilter candidate.
    assert [h.path for h in reader.search(REPO, "caf\ufffd")] == [name]
    changed = {f for c in reader.recent_changes(REPO) for f in c.files}
    assert changed == {name, "docs/plain.md"}


def test_option_like_query_is_literal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    files = {"opts/dash.txt": b"run it with -e set\n", "opts/output.txt": b"pass --output=x on\n"}
    src = _make_repo(tmp_path / "src", files)
    # Positive control: files literally named like git options.
    named = {"-e": "dash e file body", "--output=x": "output file body"}
    for name, body in named.items():
        (src / name).write_text(body + "\n")
    fixture_git(src, "add", "--", *named)
    fixture_git(src, "commit", "-q", "-m", "Add option-like names")
    mirrors = tmp_path / "mirrors"
    repo_spec = _sync(spec(f"file://{src}"), mirrors)
    reader = _reader(repo_spec, mirrors)
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    before = sorted(tmp_path.rglob("*"))
    assert [h.path for h in reader.search(REPO, "-e")] == ["opts/dash.txt"]
    assert [h.path for h in reader.search(REPO, "--output=x")] == ["opts/output.txt"]
    assert reader.list_paths(REPO, glob=":(top)*") == []
    for name, body in named.items():
        assert [(h.path, h.line) for h in reader.search(REPO, body)] == [(name, 1)]
        assert reader.read(REPO, name).text == body
        [change] = reader.recent_changes(REPO, name)
        assert (change.subject, change.files) == ("Add option-like names", (name,))
    for path in (":(top)opts", "opts/*"):
        assert reader.recent_changes(REPO, path) == [], path
    [only] = reader.recent_changes(REPO, "opts")
    assert only.files == ("opts/dash.txt", "opts/output.txt")
    # The guard would drop such commits anyway; the backend itself must pass paths to
    # `git log` as literal pathspecs (no magic, no wildcards, no options).
    backend = LocalGitBackend(mirrors)
    commit = backend.snapshot(repo_spec).commit
    for path in (":(top)opts", ":(glob)**", "opts/*", "opts/dash.tx?"):
        assert backend.log(repo_spec, commit, path, None, 10) == [], path
    for name in named:
        [change] = backend.log(repo_spec, commit, name, None, 10)
        assert change.files == (name,)
    assert len(backend.log(repo_spec, commit, "opts", None, 10)) == 1
    assert sorted(tmp_path.rglob("*")) == before


def test_literal_prefilter_used(
    contract_mirror: tuple[RepoSpec, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[list[str]] = []
    real = LocalGitBackend.blobs

    def recording(
        self: LocalGitBackend, spec: RepoSpec, entries: list[Entry], deadline: float
    ) -> Any:
        seen.append([e.path for e in entries])
        return real(self, spec, entries, deadline)

    monkeypatch.setattr(LocalGitBackend, "blobs", recording)
    reader = _reader(*contract_mirror, limits=TEST_LIMITS)
    hits = reader.search(REPO, "currency mismatch")
    assert [h.path for h in hits] == ["src/billing/invoice.py"]
    assert seen == [["src/billing/invoice.py"]]
    seen.clear()
    reader.search(REPO, "currency mismatch", regex=True)  # regex mode: no prefilter
    assert len(seen) == 1 and len(seen[0]) > 1


def test_first_parent_history_and_committer_dates(tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    fixture_git(src, "init", "-q", "-b", "main")

    def commit(name: str, subject: str, authored: str, committed: str) -> None:
        (src / name).write_text(f"{name}\n")
        fixture_git(src, "add", name)
        dates = {"GIT_AUTHOR_DATE": authored, "GIT_COMMITTER_DATE": committed}
        fixture_git(src, "commit", "-q", "-m", subject, env=dates)

    commit("a.py", "Base", "2026-11-01T10:00:00+00:00", "2026-11-01T10:00:00+00:00")
    fixture_git(src, "checkout", "-q", "-b", "side")
    commit("side.py", "Side work", "2026-11-02T10:00:00+00:00", "2026-11-02T10:00:00+00:00")
    fixture_git(src, "checkout", "-q", "main")
    commit("main.py", "Main work", "2026-10-01T08:00:00+00:00", "2026-11-04T09:00:00+02:00")
    merged = "2026-11-05T10:00:00Z"
    dates = {"GIT_AUTHOR_DATE": merged, "GIT_COMMITTER_DATE": merged}
    fixture_git(src, "merge", "-q", "--no-ff", "side", "-m", "Merge side", env=dates)
    mirrors = tmp_path / "mirrors"
    reader = _reader(_sync(spec(f"file://{src}"), mirrors), mirrors)
    commits = reader.recent_changes(REPO)
    assert [c.subject for c in commits] == ["Merge side", "Main work", "Base"]  # C9
    assert commits[0].files == ("side.py",)  # the merge against its first parent
    assert commits[1].date == datetime(2026, 11, 4, 7, 0, tzinfo=UTC)  # C10: committer date
    assert [c.subject for c in reader.recent_changes(REPO, "side.py")] == ["Merge side"]


def test_since_outside_git_date_range(contract_mirror: tuple[RepoSpec, Path]) -> None:
    reader = _reader(*contract_mirror, limits=TEST_LIMITS)
    assert reader.recent_changes(REPO, since=datetime(2200, 1, 1, tzinfo=UTC)) == []
    assert len(reader.recent_changes(REPO, since=datetime(1900, 1, 1, tzinfo=UTC))) == 3
    newest = commit_dates()[0]
    assert len(reader.recent_changes(REPO, since=newest)) == 1
    assert reader.recent_changes(REPO, since=newest + timedelta(microseconds=1)) == []


def _linear_repo(dest: Path, commits: list[tuple[str, str]]) -> Path:
    """`main` with one commit per (subject, ISO date), in order; commit n adds `n.txt`."""
    dest.mkdir(parents=True)
    fixture_git(dest, "init", "-q", "-b", "main")
    for n, (subject, date) in enumerate(commits, start=1):
        (dest / f"{n}.txt").write_text(f"{subject}\n")
        fixture_git(dest, "add", f"{n}.txt")
        dates = {"GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date}
        fixture_git(dest, "commit", "-q", "-m", subject, env=dates)
    return dest


# Committer dates out of order along the first-parent chain (newest first: Apr, Feb, Mar, Jan).
OUT_OF_ORDER = [
    ("Jan", "2026-01-10T10:00:00Z"),
    ("Mar", "2026-03-10T10:00:00Z"),
    ("Feb", "2026-02-10T10:00:00Z"),
    ("Apr", "2026-04-10T10:00:00Z"),
]
FEB_15 = datetime(2026, 2, 15, tzinfo=UTC)


def test_since_checks_every_commit(tmp_path: Path) -> None:
    installed = re.match(r"git version (\d+)\.(\d+)", fixture_git(tmp_path, "version"))
    if installed is None or (int(installed[1]), int(installed[2])) < (2, 39):
        pytest.skip("the installed git has no --since-as-filter (needs 2.39+)")
    src = _linear_repo(tmp_path / "src", OUT_OF_ORDER)
    mirrors = tmp_path / "mirrors"
    reader = _reader(_sync(spec(f"file://{src}"), mirrors), mirrors)
    assert [c.subject for c in reader.recent_changes(REPO, since=FEB_15)] == ["Apr", "Mar"]
    assert [c.subject for c in reader.recent_changes(REPO, since=FEB_15, max_commits=1)] == ["Apr"]


def test_since_falls_back_on_older_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src = _linear_repo(tmp_path / "src", OUT_OF_ORDER)
    mirrors = tmp_path / "mirrors"
    reader = _reader(_sync(spec(f"file://{src}"), mirrors), mirrors)
    monkeypatch.setattr(localgit, "_since_flag", lambda: "--since")
    subjects = [c.subject for c in reader.recent_changes(REPO, since=FEB_15)]
    # Documented limitation: `--since` may stop at Feb and miss Mar; never anything older.
    assert subjects[:1] == ["Apr"] and set(subjects) <= {"Apr", "Mar"}


def test_since_flag_is_detected_once(monkeypatch: pytest.MonkeyPatch) -> None:
    flag = localgit._since_flag  # pyright: ignore[reportPrivateUsage]
    calls: list[list[str]] = []

    def answering(out: bytes | None) -> Callable[..., bytes]:
        def fake(args: list[str], **kwargs: Any) -> bytes:
            calls.append(list(args))
            if out is None:
                raise GitError("git version failed (exit 1): boom")
            return out

        return fake

    try:
        for out, expected in [
            (b"git version 2.38.5\n", "--since"),
            (b"git version 2.39.0\n", "--since-as-filter"),
            (b"git version 2.54.0 (Apple Git-157)\n", "--since-as-filter"),
            (b"not a version\n", "--since"),
            (None, "--since"),
        ]:
            monkeypatch.setattr(localgit, "run_git", answering(out))
            flag.cache_clear()
            calls.clear()
            assert (flag(), flag()) == (expected, expected), out
            assert calls == [["version"]]  # asked once per process
    finally:
        flag.cache_clear()


def test_file_names_cannot_forge_commits(tmp_path: Path) -> None:
    src = _linear_repo(tmp_path / "src", [("Base", "2026-11-01T10:00:00Z")])
    forged = "\x1e" + "ab" * 20 + "\x1f2030-01-01T00:00:00+00:00\x1fForged subject"
    oid = fixture_git(src, "hash-object", "-w", "--stdin", stdin=b"x\n")
    fixture_git(src, "update-index", "--add", "--cacheinfo", f"100644,{oid},{forged}")
    (src / "b.py").write_text("b\n")
    fixture_git(src, "add", "b.py")
    when = "2026-11-02T10:00:00Z"
    dates = {"GIT_AUTHOR_DATE": when, "GIT_COMMITTER_DATE": when}
    fixture_git(src, "commit", "-q", "-m", "Add files", env=dates)
    mirrors = tmp_path / "mirrors"
    repo_spec = _sync(spec(f"file://{src}"), mirrors)
    backend = LocalGitBackend(mirrors)
    commit = backend.snapshot(repo_spec).commit
    commits = backend.log(repo_spec, commit, None, None, 10)
    real_shas = fixture_git(src, "rev-list", "--first-parent", "main").split()
    assert [c.sha for c in commits] == real_shas
    assert [c.subject for c in commits] == ["Add files", "Base"]
    assert commits[0].files == (forged, "b.py")  # the real commit keeps its files
    assert backend.log(repo_spec, commit, None, None, 1) == commits[:1]
    assert backend.log(repo_spec, commit, None, datetime(2029, 1, 1, tzinfo=UTC), 10) == []
    subjects = [c.subject for c in _reader(repo_spec, mirrors).recent_changes(REPO)]
    assert subjects == ["Add files", "Base"]


def test_reads_never_lazy_fetch(
    contract_mirror: tuple[RepoSpec, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_spec, mirrors = contract_mirror
    seen: list[tuple[str, object]] = []
    real = localgit.run_git

    def recording(args: list[str], **kwargs: Any) -> bytes:
        command = "log" if "log" in args[:2] else args[0]
        seen.append((command, kwargs.get("env_extra")))
        return real(args, **kwargs)

    monkeypatch.setattr(localgit, "run_git", recording)
    backend = LocalGitBackend(mirrors)
    snap = backend.snapshot(repo_spec)
    readme = snap.entries["README.md"]
    backend.blob(repo_spec, readme.oid)
    list(backend.blobs(repo_spec, [readme], time.monotonic() + 30))
    backend.files_containing(repo_spec, snap.commit, "Synthetic", time.monotonic() + 30)
    backend.log(repo_spec, snap.commit, "src", None, 5)
    assert {command for command, _ in seen} == {"rev-parse", "ls-tree", "cat-file", "grep", "log"}
    assert all(env == {"GIT_NO_LAZY_FETCH": "1"} for _, env in seen)


def test_missing_object_fails_closed_and_is_logged(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    src = _make_repo(tmp_path / "src", {"a.txt": b"alpha text\n", "b.txt": b"beta\n"})
    mirrors = tmp_path / "mirrors"
    repo_spec = _sync(spec(f"file://{src}"), mirrors)
    backend = LocalGitBackend(mirrors)
    entry = backend.snapshot(repo_spec).entries["a.txt"]  # taken before the blob goes
    loose = mirror_path(mirrors, REPO) / "objects" / entry.oid[:2] / entry.oid[2:]
    assert loose.is_file()  # a small fetch is stored as loose objects
    loose.unlink()
    with caplog.at_level(logging.WARNING, logger=localgit.__name__):
        with pytest.raises(RepoUnavailableError, match="is missing an object"):
            list(backend.blobs(repo_spec, [entry], time.monotonic() + 30))
        with pytest.raises(RepoUnavailableError, match="is missing an object"):
            _reader(repo_spec, mirrors).list_paths(REPO)  # fresh ls-tree prints size BAD
    assert caplog.text.count("object missing in mirror") == 2
    assert caplog.text.count("'a.txt'") == 2 and "alpha" not in caplog.text


# `main` would satisfy ls-tree, but a snapshot must pin a sha, never a moving ref.
@pytest.mark.parametrize("answer", [b"main\n", b"--output=x\n"])
def test_resolved_commit_must_be_an_object_id(
    contract_mirror: tuple[RepoSpec, Path], monkeypatch: pytest.MonkeyPatch, answer: bytes
) -> None:
    repo_spec, mirrors = contract_mirror
    real = localgit.run_git

    def odd_rev_parse(args: list[str], **kwargs: Any) -> bytes:
        return answer if args[0] == "rev-parse" else real(args, **kwargs)

    monkeypatch.setattr(localgit, "run_git", odd_rev_parse)
    with pytest.raises(RepoUnavailableError, match="git failed for repo"):
        LocalGitBackend(mirrors).snapshot(repo_spec)


def test_backend_log_filters_by_path_since_and_limit(
    contract_mirror: tuple[RepoSpec, Path],
) -> None:
    repo_spec, mirrors = contract_mirror
    backend = LocalGitBackend(mirrors)
    commit = backend.snapshot(repo_spec).commit
    by_dir = backend.log(repo_spec, commit, "src/api", None, 10)
    assert [c.subject for c in by_dir] == ["Add retry to export handler", "Initial import"]
    assert backend.log(repo_spec, commit, "src/ap", None, 10) == []
    assert len(backend.log(repo_spec, commit, "src/billing/invoice.py", None, 10)) == 2
    since = commit_dates()[1]
    assert len(backend.log(repo_spec, commit, None, since, 10)) == 2  # inclusive
    assert len(backend.log(repo_spec, commit, None, None, 1)) == 1
    [first] = backend.log(repo_spec, commit, None, None, 10)[2:]
    assert "src/link_to_env" in first.files and "README.md" in first.files


def test_snapshot_kinds_and_cache(contract_mirror: tuple[RepoSpec, Path]) -> None:
    repo_spec, mirrors = contract_mirror
    backend = LocalGitBackend(mirrors)
    snap = backend.snapshot(repo_spec)
    assert backend.snapshot(repo_spec) is snap  # same commit: cached
    link = snap.entries["src/link_to_env"]
    assert (link.kind, link.size) == ("symlink", len("../.env"))
    files = {p: e for p, e in snap.entries.items() if e.kind == "file"}
    assert {p: e.size for p, e in files.items()} == {p: len(d) for p, d in final_files().items()}
    assert backend.blob(repo_spec, files["README.md"].oid) == final_files()["README.md"]


def test_blobs_are_batched_by_size(
    contract_mirror: tuple[RepoSpec, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_spec, mirrors = contract_mirror
    backend = LocalGitBackend(mirrors)
    entries = sorted(
        (e for e in backend.snapshot(repo_spec).entries.values() if e.kind == "file"),
        key=lambda e: e.path,
    )
    calls: list[str] = []
    real = localgit.run_git

    def counting(args: list[str], **kwargs: Any) -> bytes:
        calls.append(args[0])
        return real(args, **kwargs)

    monkeypatch.setattr(localgit, "run_git", counting)
    monkeypatch.setattr(localgit, "BATCH_BYTES", 4096)
    got = list(backend.blobs(repo_spec, entries, time.monotonic() + 30))
    assert [e.path for e, _ in got] == [e.path for e in entries]
    assert {e.path: data for e, data in got} == final_files()
    assert calls.count("cat-file") > 2  # big/data.txt (5000 bytes) goes alone
    assert list(backend.blobs(repo_spec, [], time.monotonic() + 30)) == []


def test_backend_deadlines(
    contract_mirror: tuple[RepoSpec, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_spec, mirrors = contract_mirror
    backend = LocalGitBackend(mirrors)
    snap = backend.snapshot(repo_spec)
    readme = [snap.entries["README.md"]]
    with pytest.raises(QueryTimeoutError):
        list(backend.blobs(repo_spec, readme, time.monotonic() - 1))
    with pytest.raises(QueryTimeoutError):
        backend.files_containing(repo_spec, snap.commit, "x", time.monotonic() - 1)
    found = backend.files_containing(repo_spec, snap.commit, "Synthetic", time.monotonic() + 30)
    assert found == {"README.md"}

    def timing_out(args: list[str], **kwargs: Any) -> bytes:
        raise GitTimeoutError(f"git {args[0]} timed out after 1s")

    monkeypatch.setattr(localgit, "run_git", timing_out)
    with pytest.raises(QueryTimeoutError):
        backend.files_containing(repo_spec, snap.commit, "x", time.monotonic() + 30)
    with pytest.raises(QueryTimeoutError):
        list(backend.blobs(repo_spec, readme, time.monotonic() + 30))
    with pytest.raises(QueryTimeoutError):  # no deadline: still a timeout, not a broken repo
        backend.blob(repo_spec, readme[0].oid)


@pytest.mark.parametrize("slow", ["rev-parse", "ls-tree", "cat-file", "log"])
def test_slow_git_reads_time_out(
    contract_mirror: tuple[RepoSpec, Path],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    slow: str,
) -> None:
    repo_spec, mirrors = contract_mirror
    real = localgit.run_git

    def timing_out(args: list[str], **kwargs: Any) -> bytes:
        if slow in args[:2]:
            raise GitTimeoutError(f"git {slow} timed out after 30s")
        return real(args, **kwargs)

    monkeypatch.setattr(localgit, "run_git", timing_out)
    reader = _reader(repo_spec, mirrors)
    calls = {
        "rev-parse": lambda: reader.list_paths(REPO),
        "ls-tree": lambda: reader.list_paths(REPO),
        "cat-file": lambda: reader.read(REPO, "README.md"),
        "log": lambda: reader.recent_changes(REPO),
    }
    with caplog.at_level(logging.WARNING, logger=localgit.__name__):
        with pytest.raises(QueryTimeoutError, match="timed out") as excinfo:
            calls[slow]()
    assert not isinstance(excinfo.value, RepoUnavailableError)
    assert f"git {slow} timed out" in caplog.text


def test_git_failure_is_unavailable_and_logged(
    contract_mirror: tuple[RepoSpec, Path],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    repo_spec, mirrors = contract_mirror

    def failing(args: list[str], **kwargs: Any) -> bytes:
        raise GitError("git ls-tree failed (exit 128): fatal: bad object in /srv/hidden")

    monkeypatch.setattr(localgit, "run_git", failing)
    reader = _reader(repo_spec, mirrors)
    with caplog.at_level(logging.WARNING, logger=localgit.__name__):
        with pytest.raises(RepoUnavailableError) as excinfo:
            reader.list_paths(REPO)
    assert str(excinfo.value) == f"git failed for repo {REPO!r}"
    assert excinfo.value.__cause__ is None and excinfo.value.__suppress_context__
    assert "/srv/hidden" in caplog.text


def test_prefilter_adds_every_non_ascii_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = {
        "ascii.txt": b"plain ascii\n",
        "crlf.txt": b"one\r\ntwo\r\n",
        "latin1.txt": b"caf\xe9\n",
        "nb.md": "# XY\u00adZW note\n".encode(),
        "late.txt": b"a" * 10_000 + "\n\u00e9\n".encode(),
        "bin.dat": b"\0\xe9\xff",  # binary: never searched
    }
    src = _make_repo(tmp_path / "src", files)
    mirrors = tmp_path / "mirrors"
    repo_spec = _sync(spec(f"file://{src}"), mirrors)
    backend = LocalGitBackend(mirrors)
    commit = backend.snapshot(repo_spec).commit
    deadline = time.monotonic() + 30
    non_ascii = {"latin1.txt", "nb.md", "late.txt"}
    # Files holding the literal, plus every text file with a byte >= 0x80 (with or without it).
    plain = backend.files_containing(repo_spec, commit, "plain", deadline)
    assert plain == {"ascii.txt"} | non_ascii
    assert backend.files_containing(repo_spec, commit, "no such text", deadline) == non_ascii
    assert backend.files_containing(repo_spec, commit, "caf\ufffd", deadline) == non_ascii
    assert backend.files_containing(repo_spec, commit, "\ud800", deadline) is None  # not UTF-8
    calls: list[list[str]] = []
    real = localgit.run_git

    def counting(args: list[str], **kwargs: Any) -> bytes:
        calls.append(list(args))
        return real(args, **kwargs)

    monkeypatch.setattr(localgit, "run_git", counting)
    backend.files_containing(repo_spec, commit, "ascii", deadline)
    assert [c[:2] for c in calls] == [["grep", "-l"]] and "-F" in calls[0]  # non-ASCII set cached


@pytest.mark.parametrize("hidden", ["AKIAFAKEFAKEFAKE0000", "AKIA" + "XYZW" + "FAKEFAKE0000"])
def test_normalised_hit_does_not_depend_on_hidden_value(tmp_path: Path, hidden: str) -> None:
    # Redacted text is NFKC with format characters removed, so line 1 reads `XYZW` although
    # its raw bytes hold a soft hyphen. Whether the hidden key on line 2 contains `XYZW`
    # must not change the answer (a raw-bytes-only prefilter would leak that bit).
    text = f"# XY\u00adZW note\nk = '{hidden}'\n"
    src = _make_repo(tmp_path / "src", {"docs/nb.md": text.encode()})
    mirrors = tmp_path / "mirrors"
    reader = _reader(_sync(spec(f"file://{src}"), mirrors), mirrors)
    hits = reader.search(REPO, "XYZW")
    assert [(h.path, h.line) for h in hits] == [("docs/nb.md", 1)]
    assert "XYZW" in hits[0].snippet and hidden not in hits[0].snippet
    assert "AKIA" not in reader.read(REPO, "docs/nb.md").text
