import ast
from pathlib import Path

import pytest
from contract.github_api import make_cfg

from firstline.connectors.base import SOURCES_WITHOUT_INTERNAL_NOTES
from firstline.connectors.github.issues import GitHubIssuesReader, github_client
from firstline.connectors.http import WriteAttemptError

GITHUB_SRC = (
    Path(__file__).resolve().parents[3]
    / "packages"
    / "firstline"
    / "src"
    / "firstline"
    / "connectors"
    / "github"
)
WRITE_NAMES = {"write_client", "post_internal_note", "find_note_by_marker", "post_message"}
HTTP_VERBS = {"post", "put", "patch", "delete"}
CLIENT_CLASSES = {"Client", "AsyncClient"}


def find_violations(source: str, names: frozenset[str] | set[str]) -> list[str]:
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


def find_http_write_verbs(source: str) -> list[str]:
    found: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Attribute) and node.attr.lower() in HTTP_VERBS:
            found.append(f"attribute {node.attr}")
        elif isinstance(node, ast.Name) and node.id.lower() in HTTP_VERBS:
            found.append(f"name {node.id}")
        elif isinstance(node, ast.alias) and node.name.split(".")[-1].lower() in HTTP_VERBS:
            found.append(f"import {node.name}")
        elif (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and node.value.lower() in HTTP_VERBS
        ):
            found.append(f"string {node.value}")
        elif isinstance(node, ast.Call) and _callee_name(node.func) in CLIENT_CLASSES:
            found.append(f"direct client construction {_callee_name(node.func)}")
    return found


def _callee_name(func: ast.expr) -> str:
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return ""


def _sources() -> list[Path]:
    files = sorted(GITHUB_SRC.rglob("*.py"))
    assert len(files) >= 2
    return files


# The fix lane's code host is a writer by design (WRITE_CLIENT_ALLOWED in
# test_write_path_enforcement.py): it alone may use `write_client` and send POST requests.
CODE_HOST = GITHUB_SRC / "code.py"
CODE_HOST_VERB_HITS = {"string POST"}


def test_detectors_catch_violations() -> None:
    assert find_violations("c.post_internal_note(k, n)", WRITE_NAMES)
    assert find_violations("from x import write_client", WRITE_NAMES)
    assert find_http_write_verbs("client.post('/x')")
    assert find_http_write_verbs("client.request('DELETE', u)")
    assert not find_http_write_verbs("client.get('/x')")
    assert find_http_write_verbs("from httpx import post")
    assert find_http_write_verbs("post(u)")
    assert find_http_write_verbs("httpx.Client()")
    assert find_http_write_verbs("AsyncClient(base_url=u)")
    assert not find_http_write_verbs("def f() -> httpx.Client: ...")


def test_no_write_methods_or_write_client() -> None:
    offenders = {
        p.name: hits
        for p in _sources()
        if (
            hits := find_violations(
                p.read_text(encoding="utf-8"),
                WRITE_NAMES - {"write_client"} if p == CODE_HOST else WRITE_NAMES,
            )
        )
    }
    assert offenders == {}


def test_no_http_write_verbs() -> None:
    offenders = {
        p.name: hits
        for p in _sources()
        if (
            hits := [
                h
                for h in find_http_write_verbs(p.read_text(encoding="utf-8"))
                if not (p == CODE_HOST and h in CODE_HOST_VERB_HITS)
            ]
        )
    }
    assert offenders == {}


def test_client_allows_no_post_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "synthetic-token")
    with github_client(make_cfg()) as client, pytest.raises(WriteAttemptError):
        client.post("/anything")


def test_github_is_a_noteless_source() -> None:
    assert GitHubIssuesReader.source in SOURCES_WITHOUT_INTERNAL_NOTES
