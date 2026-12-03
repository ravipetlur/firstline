from __future__ import annotations

import os
import stat
from collections.abc import Iterator
from pathlib import Path

import pytest
from contract.code_reader_contract import make_writable
from contract.code_repo import REPO, spec

from firstline.connectors.code.fake import FakeCodeReader, FakeRepo
from firstline.engine.fix_rules import PathRules
from firstline.engine.fix_workspace import CleanMap, Workspace
from firstline.ports.agent import ToolError
from firstline.ports.code import SnapshotInfo

SHA = "f" * 40
APP = "\n".join(
    [
        "def run():",
        "    return 1",
        "",
        'OWNER = "ops@example.com"',
        "WIDTH = １２３",
        "def other():",
        "    return 2",
        "",
    ]
)
CRLF = "alpha = 1\r\nbeta = 2\r\ngamma = 3"  # CRLF, no final newline
RULES = PathRules(paths=("**",), allow_manifests=False)


@pytest.fixture(autouse=True)
def _writable_on_teardown(tmp_path: Path) -> Iterator[None]:
    yield
    make_writable(tmp_path)


def _repo(extra: dict[str, bytes | str] | None = None) -> FakeRepo:
    files: dict[str, bytes | str] = {
        "src/app.py": APP,
        "src/crlf.py": CRLF.encode(),
        "src/bom.py": b"\xef\xbb\xbfx = 1\ny = 2\n",
        "src/bad.py": b"ok = 1\nbad = '\xff'\n",
        "assets/logo.png": b"\x89PNG\0\0png",
        ".env": "FLAG=1\n",
        **(extra or {}),
    }
    return FakeRepo(spec=spec("file:///fake/web-app.git"), files=files, commit=SHA)


def _setup(
    tmp_path: Path,
    repo: FakeRepo | None = None,
    *,
    max_files: int = 10,
    max_lines: int = 300,
) -> tuple[Workspace, SnapshotInfo, FakeCodeReader, CleanMap]:
    reader = FakeCodeReader([repo or _repo()])
    snap = reader.export_snapshot(REPO, tmp_path / "snap")
    clean = CleanMap.build(snap, reader)
    ws = Workspace.create(
        snap,
        tmp_path / "scratch",
        clean=clean,
        rules=RULES,
        real_paths=reader.real_paths(REPO, SHA),
        max_files=max_files,
        max_changed_lines=max_lines,
        originals=frozenset({"ops@example.com"}),
    )
    return ws, snap, reader, clean


def test_clean_map_marks_redacted_and_nfkc_lines(tmp_path: Path) -> None:
    _, _, _, clean = _setup(tmp_path)
    assert clean.protected_lines("src/app.py") == [4, 5]
    assert clean.is_protected("src/app.py", 4) and clean.is_protected("src/app.py", 5)
    assert not clean.is_protected("src/app.py", 2)


def test_clean_map_fails_closed_for_unknown_paths_and_lines(tmp_path: Path) -> None:
    _, _, _, clean = _setup(tmp_path)
    assert clean.is_protected("src/nope.py", 1)
    assert clean.is_protected("src/app.py", 0)
    assert clean.is_protected("src/app.py", 9)
    assert clean.is_protected("src/app.py", 999)


def test_clean_map_replacement_char_and_bom(tmp_path: Path) -> None:
    _, _, _, clean = _setup(tmp_path)
    assert clean.protected_lines("src/bad.py") == [2]  # decoded real text holds U+FFFD
    assert clean.protected_lines("src/bom.py") == [1]  # line 1 of a BOM file


def test_edit_changes_a_clean_line(tmp_path: Path) -> None:
    ws, *_ = _setup(tmp_path)
    ws.edit_file("src/app.py", "return 1", "return 10")
    change = ws.change()
    assert [f.path for f in change.files] == ["src/app.py"]
    assert "+    return 10" in ws.view_diff()
    assert " def run():" in ws.view_diff()  # context lines come from the snapshot


def test_edit_refuses_protected_line_and_names_it(tmp_path: Path) -> None:
    ws, *_ = _setup(tmp_path)
    with pytest.raises(ToolError) as err:
        ws.edit_file("src/app.py", "WIDTH =", "SIZE =")
    assert "5" in str(err.value) and "protected" in str(err.value)
    assert "１２３" not in str(err.value) and "ops@example.com" not in str(err.value)
    assert ws.change().files == []
    assert "WIDTH" in (ws.repo_dir / "src/app.py").read_text()


def test_edit_ambiguous_old_text_refused(tmp_path: Path) -> None:
    ws, *_ = _setup(tmp_path)
    with pytest.raises(ToolError, match="2 places"):
        ws.edit_file("src/app.py", "return", "yield")
    with pytest.raises(ToolError, match="not found"):
        ws.edit_file("src/app.py", "zzz", "y")
    with pytest.raises(ToolError, match="empty"):
        ws.edit_file("src/app.py", "", "y")
    with pytest.raises(ToolError):
        ws.edit_file("src/missing.py", "a", "b")
    with pytest.raises(ToolError):
        ws.edit_file("../etc/passwd", "a", "b")


def test_edit_refuses_added_secret_and_placeholder(tmp_path: Path) -> None:
    ws, *_ = _setup(tmp_path)
    with pytest.raises(ToolError, match="redacted original"):
        ws.edit_file("src/app.py", "return 1", "return 'ops@example.com'")
    with pytest.raises(ToolError, match="placeholder"):
        ws.edit_file("src/app.py", "return 1", "return '<EMAIL_abcdef>'")
    assert ws.change().files == []


def test_edit_refuses_line_separator_characters(tmp_path: Path) -> None:
    ws, *_ = _setup(tmp_path)
    with pytest.raises(ToolError, match="line-separator"):
        ws.edit_file("src/app.py", "return 1", "return 1\x0c")
    assert ws.change().files == []


def test_create_file(tmp_path: Path) -> None:
    ws, *_ = _setup(tmp_path)
    ws.create_file("src/new/mod.py", "x = 1")
    change = ws.change()
    assert [(f.path, f.action) for f in change.files] == [("src/new/mod.py", "create")]
    assert (ws.repo_dir / "src/new/mod.py").read_text() == "x = 1\n"
    ws.edit_file("src/new/mod.py", "x = 1", "x = 2")  # a created file stays editable
    assert change.base_commit == SHA
    assert ws.change().files[0].hunks[0].new == ["x = 2"]
    with pytest.raises(ToolError, match="already exists"):
        ws.create_file("src/new/mod.py", "y")
    with pytest.raises(ToolError, match="already exists"):
        ws.create_file("src/app.py", "y")


def test_create_existing_real_path_refused(tmp_path: Path) -> None:
    ws, *_ = _setup(tmp_path)
    with pytest.raises(ToolError):  # skipped as `denied`, but real
        ws.create_file(".env", "FLAG=2\n")
    with pytest.raises(ToolError):  # skipped as `binary`
        ws.create_file("assets/logo.png", "x\n")
    with pytest.raises(ToolError):  # a parent is a real file
        ws.create_file("src/app.py/x.py", "x\n")
    with pytest.raises(ToolError):  # a parent is a created file
        ws.create_file("src/a.py", "x\n")
        ws.create_file("src/a.py/b.py", "x\n")
    assert not (ws.repo_dir / ".env").exists()
    assert [f.path for f in ws.change().files] == ["src/a.py"]


def test_edit_then_undo_drops_file(tmp_path: Path) -> None:
    ws, *_ = _setup(tmp_path, max_files=1)
    ws.edit_file("src/app.py", "return 1", "return 10")
    assert len(ws.change().files) == 1
    ws.edit_file("src/app.py", "return 10", "return 1")
    assert ws.change().files == []
    assert ws.view_diff() == "no changes yet"
    ws.edit_file("src/crlf.py", "alpha = 1", "alpha = 5")  # the budget of one file is free again


def test_max_files_counts_only_changed_files(tmp_path: Path) -> None:
    ws, *_ = _setup(tmp_path, max_files=2)
    ws.edit_file("src/app.py", "return 1", "return 10")
    ws.edit_file("src/app.py", "return 10", "return 1")
    ws.edit_file("src/crlf.py", "alpha = 1", "alpha = 5")
    ws.create_file("src/n.py", "n = 1")
    with pytest.raises(ToolError, match="3 files"):
        ws.create_file("src/m.py", "m = 1")
    assert not (ws.repo_dir / "src/m.py").exists()
    assert {f.path for f in ws.change().files} == {"src/crlf.py", "src/n.py"}


def test_max_changed_lines_refused(tmp_path: Path) -> None:
    ws, *_ = _setup(tmp_path, max_lines=2)
    with pytest.raises(ToolError, match="lines"):
        ws.edit_file("src/app.py", "return 1", "a = 1\nb = 2\nc = 3")


def test_change_matches_snapshot_vs_scratch(tmp_path: Path) -> None:
    ws, snap, *_ = _setup(tmp_path)
    ws.edit_file("src/app.py", "def run():", "def run(x):")
    ws.edit_file("src/app.py", "return 2", "return 20")
    ws.edit_file("src/app.py", "return 20", "return 21")
    change = ws.change()
    (file,) = change.files
    base = (snap.repo_dir / "src/app.py").read_text().split("\n")[:-1]
    new = (ws.repo_dir / "src/app.py").read_text().split("\n")[:-1]
    rebuilt = list(base)
    for h in sorted(file.hunks, key=lambda h: h.start, reverse=True):
        rebuilt[h.start - 1 : h.start - 1 + len(h.old)] = h.new
    assert rebuilt == new
    assert [(h.old, h.new) for h in file.hunks] == [
        (["def run():"], ["def run(x):"]),
        (["    return 2"], ["    return 21"]),
    ]


def test_scratch_modes(tmp_path: Path) -> None:
    ws, *_ = _setup(tmp_path)
    assert ws.scratch_root == tmp_path / "scratch"
    assert stat.S_IMODE(ws.repo_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE((ws.repo_dir / "src").stat().st_mode) == 0o700
    assert stat.S_IMODE((ws.repo_dir / "src/app.py").stat().st_mode) == 0o600
    assert not (ws.repo_dir / ".env").exists()


def test_test_tree_adds_binary_skips_only(tmp_path: Path) -> None:
    ws, snap, reader, _ = _setup(tmp_path)
    ws.edit_file("src/app.py", "return 1", "return 10")
    tree = ws.test_tree(tmp_path / "run", reader)
    assert tree == tmp_path / "run" / REPO
    assert (tree / "assets/logo.png").read_bytes() == b"\x89PNG\0\0png"
    assert not (tree / ".env").exists()  # denied, never copied
    assert "return 10" in (tree / "src/app.py").read_text()
    assert stat.S_IMODE((tmp_path / "run").stat().st_mode) == 0o700
    assert stat.S_IMODE(tree.stat().st_mode) == 0o777
    assert stat.S_IMODE((tree / "src/app.py").stat().st_mode) == 0o666
    # the skip list may not name a path outside the real tree
    assert {s.path for s in snap.skipped if s.reason == "binary"} == {"assets/logo.png"}


def test_test_tree_ignores_binary_skip_missing_from_real_tree(tmp_path: Path) -> None:
    ws, snap, reader, _ = _setup(tmp_path)
    forged = snap.model_copy(
        update={"skipped": (*snap.skipped, type(snap.skipped[0])(path="gone.bin", reason="binary"))}
    )
    ws2 = Workspace(
        forged,
        tmp_path / "scratch2",
        clean=CleanMap({}),
        rules=RULES,
        real_paths=frozenset(),
        max_files=1,
        max_changed_lines=1,
        originals=frozenset(),
    )
    os.makedirs(ws2.repo_dir)
    tree = ws2.test_tree(tmp_path / "run2", reader)
    assert not (tree / "gone.bin").exists()
