from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from firstline.config import ConfigError, GitHubSourceConfig, JiraSourceConfig, load_config

ROOT = Path(__file__).resolve().parents[1]

BASE: dict[str, Any] = {"token": "env:GITHUB_TOKEN", "repos": ["example-org/widget-api"]}


def make(**over: Any) -> GitHubSourceConfig:
    return GitHubSourceConfig.model_validate({**BASE, **over})


def test_defaults() -> None:
    cfg = make()
    assert cfg.type == "github"
    assert str(cfg.api_url) == "https://api.github.com/"
    assert str(cfg.web_url) == "https://github.com/"
    assert cfg.initial_lookback_hours == 24
    assert cfg.poll_every_seconds == 300
    assert cfg.bot_account_ids == []


def test_repos_required_and_non_empty() -> None:
    with pytest.raises(ValidationError):
        GitHubSourceConfig.model_validate({"token": "env:GITHUB_TOKEN"})
    with pytest.raises(ValidationError):
        make(repos=[])


@pytest.mark.parametrize(
    "repo",
    [
        "widget-api",
        "example-org/",
        "/widget-api",
        "example-org/widget api",
        "example-org/..",
        "example-org/.",
        "example-org/a/b",
        "example-org/x?y",
        "example-org/x%2e",
        "-org/x",
    ],
)
def test_rejects_bad_repo_names(repo: str) -> None:
    with pytest.raises(ValidationError):
        make(repos=[repo])


@pytest.mark.parametrize(
    "repo", ["example-org/.github", "example-org/widget.api", "Example-Org/Widget_API"]
)
def test_accepts_dotted_repo_names(repo: str) -> None:
    assert make(repos=[repo]).repos == [repo]


def test_rejects_duplicate_repos_ignoring_case() -> None:
    with pytest.raises(ValidationError):
        make(repos=["example-org/widget-api", "Example-Org/Widget-API"])


def test_bot_ids_must_be_numeric() -> None:
    assert make(bot_account_ids=["12345"]).bot_account_ids == ["12345"]
    with pytest.raises(ValidationError, match="numeric"):
        make(bot_account_ids=["octo-bot[bot]"])


@pytest.mark.parametrize("field", ["api_url", "web_url"])
def test_urls_must_be_https(field: str) -> None:
    with pytest.raises(ValidationError):
        make(**{field: "http://example.com"})


def test_lookback_bounds() -> None:
    assert make(initial_lookback_hours=0).initial_lookback_hours == 0
    assert make(initial_lookback_hours=720).initial_lookback_hours == 720
    for bad in (-1, 721):
        with pytest.raises(ValidationError):
            make(initial_lookback_hours=bad)


def test_extra_keys_forbidden() -> None:
    with pytest.raises(ValidationError):
        make(site="https://x")


# -- source union ------------------------------------------------------------------------

JIRA: dict[str, Any] = {
    "type": "jira",
    "site": "https://example-support.atlassian.net",
    "email": "bot@example.com",
    "token": "env:JIRA_TOKEN",
    "projects": ["SUP"],
}
GH: dict[str, Any] = {"type": "github", **BASE}


def _write(tmp_path: Path, sources: list[dict[str, Any]]) -> Path:
    path = tmp_path / "firstline.yaml"
    path.write_text(
        yaml.safe_dump({"sources": sources, "context_pack": "./pack"}), encoding="utf-8"
    )
    return path


def test_union_picks_github(tmp_path: Path) -> None:
    cfg = load_config(_write(tmp_path, [JIRA, GH]))
    assert [type(s) for s in cfg.sources] == [JiraSourceConfig, GitHubSourceConfig]


def test_missing_type_is_jira(tmp_path: Path) -> None:
    jira = {k: v for k, v in JIRA.items() if k != "type"}
    cfg = load_config(_write(tmp_path, [jira]))
    assert isinstance(cfg.sources[0], JiraSourceConfig)


def test_unknown_type_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        load_config(_write(tmp_path, [{**GH, "type": "gitlab"}]))


def test_error_path_strips_union_tag(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as info:
        load_config(_write(tmp_path, [{**GH, "repos": ["bad"]}]))
    assert "sources.0.repos" in str(info.value)
    assert "sources.0.github" not in str(info.value)


def test_example_github_block_loads(tmp_path: Path) -> None:
    lines = (ROOT / "firstline.example.yaml").read_text(encoding="utf-8").splitlines()
    start = lines.index("  # - type: github")
    block: list[str] = []
    for line in lines[start:]:
        if not line.startswith("  #"):
            break
        block.append(line.replace("# ", "", 1))
    out = [*lines[:start], *block, *lines[start + len(block) :]]
    path = tmp_path / "firstline.yaml"
    path.write_text("\n".join(out) + "\n", encoding="utf-8")
    cfg = load_config(path)
    assert len(cfg.sources) == 2
    gh = cfg.sources[1]
    assert isinstance(gh, GitHubSourceConfig)
    assert gh.repos == ["example-org/widget-api"]
