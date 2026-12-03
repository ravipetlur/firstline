from decimal import Decimal
from pathlib import Path

import pytest

from firstline.config import ConfigError, FixConfig, FixGitHubConfig, SecretRef, load_config

BASE = """
context_pack: ./cp
sources:
  - type: jira
    site: https://example-support.atlassian.net
    email: bot@example.com
    token: env:JIRA_TOKEN
    projects: [SUP]
"""

GOOD = """
lanes:
  investigate: {enabled: true}
  fix:
    enabled: true
    approvers: [maya]
    github: {fork_token: "env:FORK_TOKEN"}
ui:
  users: {maya: "env:UI_MAYA"}
"""


def load(tmp_path: Path, extra: str) -> object:
    p = tmp_path / "c.yaml"
    p.write_text(BASE + extra)
    return load_config(p)


def test_fix_defaults_match_spec() -> None:
    fix = FixConfig()
    assert fix.enabled is False
    assert fix.approvers == []
    assert fix.skip_labels == ["firstline-no-fix"]
    assert fix.model == "claude-opus-5-5"
    assert fix.effort == "high"
    assert fix.max_usd_per_spec == Decimal(1)
    assert fix.max_usd_per_build == Decimal(5)
    assert fix.max_specs_per_day == 10
    assert fix.max_builds_per_day == 5
    assert fix.max_files == 10
    assert fix.max_changed_lines == 300
    assert fix.spec_ttl_days == 7
    assert fix.test_timeout_seconds == 300
    assert fix.max_test_runs == 5
    assert fix.max_test_output_chars == 20000
    assert fix.max_wall_seconds == 3600
    assert fix.max_concurrent == 1
    assert fix.max_turns == 60
    assert fix.max_tool_calls == 150
    assert fix.closed_statuses == ["closed", "resolved", "done"]
    assert fix.api_key is None
    assert fix.github is None
    assert fix.container.runtime == "docker"
    assert fix.container.memory == "2g"
    assert fix.container.cpus == Decimal(2)
    assert fix.container.pids == 512


def test_fix_container_validation() -> None:
    from pydantic import ValidationError

    from firstline.config import FixContainerConfig

    for bad in (
        {"memory": "0g"},
        {"memory": "2"},
        {"cpus": 0},
        {"cpus": 65},
        {"pids": 15},
        {"pids": 65537},
        {"runtime": "lxc"},
    ):
        with pytest.raises(ValidationError):
            FixContainerConfig.model_validate(bad)


def test_fix_github_pr_token_fallback() -> None:
    gh = FixGitHubConfig(fork_token=SecretRef("env:A"))
    assert gh.pr_token_ref() == "env:A"
    assert str(gh.api_url) == "https://api.github.com/"
    gh2 = FixGitHubConfig(fork_token=SecretRef("env:A"), pr_token=SecretRef("env:B"))
    assert gh2.pr_token_ref() == "env:B"


def test_fix_disabled_loads_unchanged(tmp_path: Path) -> None:
    load(tmp_path, "")


def test_fix_enabled_valid(tmp_path: Path) -> None:
    load(tmp_path, GOOD)


@pytest.mark.parametrize(
    ("extra", "needle"),
    [
        (
            GOOD.replace("investigate: {enabled: true}", "investigate: {enabled: false}"),
            "investigate",
        ),
        (GOOD.replace('    github: {fork_token: "env:FORK_TOKEN"}\n', ""), "github"),
        (GOOD.replace("approvers: [maya]", "approvers: []"), "approvers"),
        (GOOD.replace("approvers: [maya]", "approvers: [maya, sam]"), "sam"),
    ],
)
def test_fix_enabled_requires_investigate_github_and_named_approvers(
    tmp_path: Path, extra: str, needle: str
) -> None:
    with pytest.raises(ConfigError, match=needle):
        load(tmp_path, extra)


def test_ui_users_names_validated(tmp_path: Path) -> None:
    load(tmp_path, 'ui:\n  users: {maya: "env:UI_MAYA"}\n')
    with pytest.raises(ConfigError, match="users"):
        load(tmp_path, 'ui:\n  users: {"a b": "env:UI_MAYA"}\n')
