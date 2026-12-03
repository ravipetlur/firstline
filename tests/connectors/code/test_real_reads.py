"""`RealCodeReader`: real file bytes and tree paths, over the fake and the git backend."""

from pathlib import Path

import pytest
from contract.code_repo import REPO, build_git_repo, fake_repo, fixture_git, spec

from firstline.connectors.code.catalog import RepoCatalog
from firstline.connectors.code.fake import FakeCodeReader
from firstline.connectors.code.git import sync_mirror
from firstline.connectors.code.localgit import LocalGitCodeReader
from firstline.ports.code import (
    PathNotAllowedError,
    RealCodeReader,
    RealFile,
    RepoUnavailableError,
)

SHA = "f" * 40


def _real() -> RealCodeReader:
    return FakeCodeReader([fake_repo()])


def test_real_file_and_paths_fake_repo() -> None:
    real = _real()
    file = real.real_file(REPO, SHA, "config/settings.py")
    assert file is not None
    assert b"ops@example.com" in file.data  # the real, unredacted bytes
    assert file.executable is False
    assert real.real_file(REPO, SHA, "src/missing.py") is None
    assert real.real_file(REPO, SHA, "src/link_to_env") is None  # a symlink is no file
    paths = real.real_paths(REPO, SHA)
    assert {"README.md", ".env", "assets/logo.png", "src/link_to_env"} <= paths


def test_real_file_executable_bit_fake_repo() -> None:
    repo = fake_repo()
    repo.executable.add("README.md")
    file = FakeCodeReader([repo]).real_file(REPO, SHA, "README.md")
    assert file == RealFile(data=file.data, executable=True) if file else False


@pytest.mark.parametrize("path", [".env", "keys/id_rsa", "vendor/lib.js", "../x"])
def test_real_file_denied_path_refused(path: str) -> None:
    with pytest.raises(PathNotAllowedError):
        _real().real_file(REPO, SHA, path)


def test_real_file_unknown_commit_unavailable() -> None:
    real = _real()
    with pytest.raises(RepoUnavailableError):
        real.real_file(REPO, "a" * 40, "README.md")
    with pytest.raises(RepoUnavailableError):
        real.real_paths(REPO, "a" * 40)


def test_git_backend_tree_at_and_executable_bit(tmp_path: Path) -> None:
    src = build_git_repo(tmp_path / "src")
    (src / "run.sh").write_bytes(b"#!/bin/sh\necho hi\n")
    (src / "run.sh").chmod(0o755)
    fixture_git(src, "add", "-A")
    fixture_git(src, "commit", "-q", "-m", "Add script")
    head = fixture_git(src, "rev-parse", "HEAD")
    first = fixture_git(src, "rev-list", "--max-parents=0", "HEAD")
    repo_spec = spec(f"file://{src}")
    assert sync_mirror(repo_spec, tmp_path / "mirrors").ok
    reader = LocalGitCodeReader(
        RepoCatalog(repos=(repo_spec,)),
        mirror_dir=tmp_path / "mirrors",
        redaction_secret=b"real-reads",
    )
    script = reader.real_file(REPO, head, "run.sh")
    assert script is not None and script.executable
    readme = reader.real_file(REPO, head, "README.md")
    assert readme is not None and not readme.executable
    assert "run.sh" in reader.real_paths(REPO, head)
    # an older commit the mirror holds reads that commit's tree
    assert "run.sh" not in reader.real_paths(REPO, first)
    assert {".env", "assets/logo.png"} <= reader.real_paths(REPO, head)
    with pytest.raises(RepoUnavailableError):
        reader.real_file(REPO, "c" * 40, "README.md")
    with pytest.raises(PathNotAllowedError):
        reader.real_file(REPO, head, ".env")


def test_real_file_max_bytes_skips_large_files() -> None:
    real = _real()
    assert real.real_file(REPO, SHA, "README.md", max_bytes=10) is None
    assert real.real_file(REPO, SHA, "README.md", max_bytes=10_000) is not None
