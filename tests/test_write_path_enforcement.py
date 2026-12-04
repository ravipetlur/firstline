import ast
import os
import re
from pathlib import Path

import pytest
from importlinter.cli import lint_imports

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "packages" / "firstline" / "src" / "firstline"
WRITE_METHODS = {"post_internal_note", "post_message", "open_draft_pr"}
ALLOWED = "actions/writeback.py"
WRITE_CLIENT = "write_client"
WRITE_CLIENT_ALLOWED = {
    "connectors/jira/writer.py",
    "connectors/slack.py",
    "connectors/http.py",
    "connectors/github/code.py",
}


def find_violations(source: str, names: frozenset[str] | set[str] = WRITE_METHODS) -> list[str]:
    """Every reference to one of `names`: attribute, name, import alias or string."""
    found: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Attribute) and node.attr in names:
            found.append(f"attribute {node.attr}")
        elif isinstance(node, ast.Name) and node.id in names:
            found.append(f"name {node.id}")
        elif isinstance(node, ast.alias) and node.name.split(".")[-1] in names:
            found.append(f"import {node.name}")
        elif isinstance(node, ast.Constant) and node.value in names:
            found.append(f"string {node.value}")
    return found


def test_detector_catches_indirect_references() -> None:
    assert find_violations("w.post_message(c, m)")
    assert find_violations("f = w.post_internal_note")
    assert find_violations("getattr(w, 'post_message')(c, m)")
    assert find_violations("from x import post_message")
    assert find_violations("post_internal_note(k, n)")
    assert not find_violations("def post_message(self): ...")
    assert not find_violations("x = 1")


def test_only_writeback_calls_write_methods() -> None:
    offenders: dict[str, list[str]] = {}
    scanned = 0
    for path in SRC.rglob("*.py"):
        scanned += 1
        rel = path.relative_to(SRC).as_posix()
        if rel == ALLOWED:
            continue
        hits = find_violations(path.read_text(encoding="utf-8"))
        if hits:
            offenders[rel] = hits
    assert scanned > 10
    assert offenders == {}
    assert (SRC / ALLOWED).exists()


def test_write_client_detector() -> None:
    names = {WRITE_CLIENT}
    assert find_violations("from firstline.connectors.http import write_client", names)
    assert find_violations("c = http.write_client(u, a)", names)
    assert find_violations("getattr(http, 'write_client')", names)
    assert not find_violations("read_client(u)", names)


def test_write_client_used_only_by_writers() -> None:
    offenders: dict[str, list[str]] = {}
    for path in SRC.rglob("*.py"):
        rel = path.relative_to(SRC).as_posix()
        if rel in WRITE_CLIENT_ALLOWED:
            continue
        hits = find_violations(path.read_text(encoding="utf-8"), {WRITE_CLIENT})
        if hits:
            offenders[rel] = hits
    assert offenders == {}
    for rel in WRITE_CLIENT_ALLOWED:
        assert (SRC / rel).exists(), rel


def test_import_contracts(capsys: pytest.CaptureFixture[str]) -> None:
    status = lint_imports(config_filename=str(ROOT / ".importlinter"), no_cache=True, no_logo=True)
    out = capsys.readouterr().out
    assert status == 0, out
    # No total: parallel work adds contracts to the shared file; all must be kept.
    assert re.search(r"Contracts: \d+ kept, 0 broken\.", out), out
    flat = " ".join(out.split())
    assert "Only actions.writeback may reach connectors and write paths KEPT" in flat
    assert "Only llm.providers may import vendor SDKs KEPT" in flat
    assert "Only agents.claude_sdk may import claude_agent_sdk KEPT" in flat
    assert (
        "Lanes and tools never import an agent backend (the SDK adapter or the local loop) KEPT"
        in flat
    )


def test_agent_contracts_cover_the_agents_package() -> None:
    """The agents package is a writeback-boundary source (it never reaches connectors or
    Writeback), and lanes and tools never import an agent backend: the SDK adapter or the
    local loop (a plan Global Constraint)."""
    import configparser

    parser = configparser.ConfigParser()
    parser.read(ROOT / ".importlinter", encoding="utf-8")

    def lines(section: str, key: str) -> set[str]:
        return {v.strip() for v in parser[section][key].splitlines() if v.strip()}

    boundary = "importlinter:contract:writeback-boundary"
    assert "firstline.agents" in lines(boundary, "source_modules")
    adapter = "importlinter:contract:agent-adapter-boundary"
    assert parser[adapter]["type"] == "forbidden"
    assert lines(adapter, "source_modules") == {"firstline.lanes", "firstline.tools"}
    assert lines(adapter, "forbidden_modules") == {
        "firstline.agents.claude_sdk",
        "firstline.agents.local",
    }
    assert "allow_indirect_imports" not in parser[adapter]  # indirect imports count too


def test_import_linter_really_detects_violations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    pkg = tmp_path / "tpkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("")
    (pkg / "a.py").write_text("import tpkg.b\n")
    (pkg / "b.py").write_text("")
    cfg = tmp_path / ".importlinter"
    cfg.write_text(
        "[importlinter]\nroot_packages =\n    tpkg\n\n"
        "[importlinter:contract:c]\nname = c\ntype = forbidden\n"
        "source_modules =\n    tpkg.a\nforbidden_modules =\n    tpkg.b\n"
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(tmp_path))
    assert os.getcwd() == str(tmp_path)
    assert lint_imports(config_filename=str(cfg), no_cache=True, no_logo=True) != 0
    assert "1 broken" in capsys.readouterr().out
