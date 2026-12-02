from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from firstline.app import repo_entries
from firstline.config import ConfigError
from firstline.connectors.code.catalog import (
    REPOS_FILE,
    RepoCatalog,
    RepoSpec,
    url_host,
    validate_remote_url,
)
from firstline.ports.code import RepoInfo, UnknownRepoError

ROOT = Path(__file__).resolve().parents[3]

VALID = """
repos:
  - name: web-app
    url: https://git.example.com/team/web-app.git
    description: Customer web app
  - name: billing
    url: git@git.example.com:team/billing.git
    default_branch: release/2026.12
"""


def _write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / REPOS_FILE
    path.write_text(text, encoding="utf-8")
    return path


def _repo(url: str = "https://git.example.com/a", **extra: str) -> str:
    lines = ["repos:", "  - name: r", f"    url: {url!r}"]
    lines += [f"    {k}: {v}" for k, v in extra.items()]
    return "\n".join(lines) + "\n"


def test_load_valid_catalog(tmp_path: Path) -> None:
    cat = RepoCatalog.load(_write(tmp_path, VALID))
    assert cat.names() == ["web-app", "billing"]
    assert cat.get("web-app").include == ("**",)
    assert cat.get("web-app").info() == RepoInfo(
        name="web-app", description="Customer web app", default_branch="main"
    )
    assert cat.get("billing").default_branch == "release/2026.12"


def test_unknown_repo(tmp_path: Path) -> None:
    cat = RepoCatalog.load(_write(tmp_path, VALID))
    with pytest.raises(UnknownRepoError, match="web-app"):
        cat.get("nope")


def test_duplicate_names_rejected(tmp_path: Path) -> None:
    text = (
        "repos:\n"
        "  - {name: a, url: 'https://h.example/a'}\n"
        "  - {name: a, url: 'https://h.example/b'}\n"
    )
    with pytest.raises(ConfigError):
        RepoCatalog.load(_write(tmp_path, text))


def test_unknown_keys_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        RepoCatalog.load(_write(tmp_path, _repo(token="x")))


# One repos.yaml, read once by the code catalog; the lane's entries are derived from it.
def test_example_pack_loads_with_both_readers() -> None:
    path = ROOT / "context-packs" / "example-saas" / REPOS_FILE
    catalog = RepoCatalog.load(path)
    entries = repo_entries(catalog)
    assert catalog.names() == [e.name for e in entries] == ["web-app"]
    spec, entry = catalog.get("web-app"), entries[0]
    assert spec.description == entry.description
    assert spec.default_branch == entry.default_branch == "main"
    assert spec.match == entry.match
    assert spec.match.routes == ["bug"]
    assert spec.match.labels and spec.match.components and spec.match.keywords
    # `match` is for repo selection only; the model-facing RepoInfo does not carry it
    assert spec.info() == RepoInfo(
        name="web-app", description=spec.description, default_branch="main"
    )
    assert "match" not in RepoInfo.model_fields


@pytest.mark.parametrize(
    "extra",
    [{"token": "x"}, {"branch": "main"}, {"match": {"route": ["bug"]}}],
    ids=["unknown-key", "old-lane-branch-key", "unknown-match-key"],
)
def test_repo_spec_forbids_unknown_keys(extra: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        RepoSpec.model_validate({"name": "r", "url": "https://git.example.com/a", **extra})


def test_unreadable_and_non_mapping(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        RepoCatalog.load(tmp_path / "missing.yaml")
    with pytest.raises(ConfigError):
        RepoCatalog.load(_write(tmp_path, "- a\n- b\n"))
    with pytest.raises(ConfigError):
        RepoCatalog.load(_write(tmp_path, "repos: [unclosed\n"))


@pytest.mark.parametrize(
    "url",
    [
        "https://git.example.com/team/app.git",
        "https://git.example.com:8443/app",
        "ssh://git@git.example.com/team/app.git",
        "git@git.example.com:team/app.git",
        "file:///srv/git/app.git",
    ],
)
def test_url_accepted(url: str) -> None:
    assert validate_remote_url(url) == url


@pytest.mark.parametrize(
    "url",
    [
        "http://git.example.com/a",
        "git://git.example.com/a",
        "https://user:pw@git.example.com/a",
        "https://tok@git.example.com/a",
        "https://git.example.com/a?x=1",
        "ext::sh -c x",
        "-uhttps://x",
        "/srv/git/app.git",
        "https://git.example.com/a b",
        "",
        "ssh://-oFoo@git.example.com/a",
        "-x@git.example.com:a",
        "HTTPS://git.example.com/a",
        "SSH://git@git.example.com/a",
        "File:///srv/git/app.git",
        "https://git.example.com:/a",
        "file:///",
        "https://[::1]/a",
    ],
)
def test_url_rejected(url: str, tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        validate_remote_url(url)
    with pytest.raises(ConfigError):
        RepoCatalog.load(_write(tmp_path, _repo(url)))


@pytest.mark.parametrize("branch", ["main", "release/2026.12"])
def test_branch_ok(branch: str, tmp_path: Path) -> None:
    cat = RepoCatalog.load(_write(tmp_path, _repo(default_branch=branch)))
    assert cat.get("r").default_branch == branch


@pytest.mark.parametrize("branch", ["-x", "a..b", "a//b", "x.lock", "a@{1}", "x/", "x."])
def test_branch_rules(branch: str, tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        RepoCatalog.load(_write(tmp_path, _repo(default_branch=repr(branch))))


def test_bad_glob_rejected(tmp_path: Path) -> None:
    text = _repo() + '    exclude: ["../x"]\n'
    with pytest.raises(ConfigError):
        RepoCatalog.load(_write(tmp_path, text))


def test_globs_normalised(tmp_path: Path) -> None:
    text = _repo() + '    include: ["./src/"]\n'
    cat = RepoCatalog.load(_write(tmp_path, text))
    assert cat.get("r").include == ("src",)


def test_name_and_description_rules(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        RepoCatalog.load(_write(tmp_path, _repo().replace("name: r", "name: r.git")))
    with pytest.raises(ConfigError):
        RepoCatalog.load(_write(tmp_path, _repo(description='"a\\nb"')))


def test_url_host() -> None:
    assert url_host("https://Git.Example.com:8443/a") == "git.example.com"
    assert url_host("ssh://git@git.example.com/a") is None
    assert url_host("file:///srv/a") is None
