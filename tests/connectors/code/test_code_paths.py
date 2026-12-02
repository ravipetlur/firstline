from __future__ import annotations

import time

import pytest

from firstline.connectors.code.paths import (
    glob_match,
    is_denied,
    is_included,
    normalize_path,
    validate_glob,
)
from firstline.ports.code import InvalidRequestError, PathNotAllowedError


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("src/a.py", "src/a.py"),
        ("./src//a.py", "src/a.py"),
        ("src/dir/", "src/dir"),
        ("dir with space/ü.py", "dir with space/ü.py"),
    ],
)
def test_normalize_accepts(raw: str, expected: str) -> None:
    assert normalize_path(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "/etc/passwd",
        "../x",
        "src/../.env",
        "src/..",
        "C:/x",
        "\\\\host\\x",
        "src\\a.py",
        "a\x00b",
        "a\nb",
        "a\x85b",
        "a" * 1025,
    ],
)
def test_normalize_rejects(raw: str) -> None:
    with pytest.raises(PathNotAllowedError):
        normalize_path(raw)


@pytest.mark.parametrize(
    ("glob", "path", "expected"),
    [
        ("*.py", "src/a.py", True),
        ("*.py", "src/a.pyc", False),
        ("src/**", "src/a/b.py", True),
        ("src/**/*.py", "src/a.py", True),
        ("src/**/*.py", "src/x/y/a.py", True),
        ("**/test_*.py", "tests/unit/test_a.py", True),
        ("src/*.py", "src/x/a.py", False),
        ("**", "any/thing", True),
        ("docs/[ab].md", "docs/a.md", True),
    ],
)
def test_glob_match(glob: str, path: str, expected: bool) -> None:
    assert glob_match(glob, path) is expected


def test_glob_no_catastrophic_backtracking() -> None:
    start = time.perf_counter()
    assert glob_match("*a*a*a*a*a*a*a*a*b", "a" * 250) is False
    assert time.perf_counter() - start < 0.5


@pytest.mark.parametrize("glob", ["", "../**", "a/../b", "a\\b", "x" * 257])
def test_validate_glob_rejects(glob: str) -> None:
    with pytest.raises(InvalidRequestError):
        validate_glob(glob)


@pytest.mark.parametrize("glob", ["a\x00b", "a\nb"])
def test_validate_glob_rejects_control(glob: str) -> None:
    with pytest.raises(InvalidRequestError):
        validate_glob(glob)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("/src/**", "src/**"),
        ("./src/**", "src/**"),
        ("src//*.py", "src/*.py"),
        ("src/", "src"),
    ],
)
def test_validate_glob_normalises(raw: str, expected: str) -> None:
    assert validate_glob(raw) == expected


@pytest.mark.parametrize(
    "path",
    [
        ".env",
        ".env.production",
        "config/.ENV",
        "deploy/server.pem",
        "tls/site.key",
        "home/.ssh/id_rsa",
        "keys/id_ed25519.pub",
        "secrets/api.txt",
        "app/secrets/x.yaml",
        "gcp/service-account-prod.json",
        "config/credentials.json",
        "infra/prod.tfstate",
        ".npmrc",
        ".aws/config",
        "config/prod.env",
        "infra/prod.tfvars.json",
        "home/.kube/config",
        "deploy/kubeconfig-prod",
        ".pgpass",
        ".boto",
        "keys/server.ppk",
        "deploy/registry.dockerconfigjson",
        "infra/.terraform/x",
        ".git/config",
    ],
)
def test_is_denied(path: str) -> None:
    assert is_denied(path)


@pytest.mark.parametrize(
    "path",
    [
        "src/secret_santa.py",
        "src/keyboard.py",
        "docs/env.md",
        "src/environment.py",
        "src/credentials/manager.py",
    ],
)
def test_is_not_denied(path: str) -> None:
    assert not is_denied(path)


def test_is_included() -> None:
    assert is_included("src/a.py", ["**"], ["vendor/**"])
    assert not is_included("vendor/x.js", ["**"], ["vendor/**"])
    assert not is_included("README.md", ["src/**"], [])
