"""`firstline doctor` with a GitHub source."""

from __future__ import annotations

import shutil
from pathlib import Path

import httpx
import pytest
import yaml
from contract.github_api import REPO, make_router
from typer.testing import CliRunner

from firstline.cli import app

ROOT = Path(__file__).resolve().parents[1]
PACK = ROOT / "context-packs" / "example-saas"
ENV = {"SLACK_TOKEN": None}


def _config(tmp_path: Path) -> Path:
    # The example pack without repos.yaml: its code repo is fictional, so doctor's online code
    # check (git ls-remote) would fail; these tests are about the GitHub source.
    pack = tmp_path / "pack"
    shutil.copytree(PACK, pack)
    (pack / "repos.yaml").unlink()
    path = tmp_path / "firstline.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "sources": [{"type": "github", "token": "env:GITHUB_TOKEN", "repos": [REPO]}],
                "context_pack": str(pack),
                "store_path": str(tmp_path / "f.db"),
            }
        ),
        encoding="utf-8",
    )
    return path


def _doctor(tmp_path: Path, *args: str, token: str | None) -> tuple[int, str]:
    result = CliRunner().invoke(
        app,
        ["doctor", "--config", str(_config(tmp_path)), *args],
        env={**ENV, "GITHUB_TOKEN": token, "ANTHROPIC_API_KEY": "sk-synthetic" if token else None},
    )
    return result.exit_code, result.output


def test_doctor_offline_reports_no_internal_notes(tmp_path: Path) -> None:
    code, out = _doctor(tmp_path, "--offline", token=None)
    assert code == 0, out
    assert f"github {REPO}" in out
    assert "internal notes unsupported" in out
    assert "GITHUB_TOKEN" in out


def test_doctor_online_repo_readable(tmp_path: Path) -> None:
    with make_router():
        code, out = _doctor(tmp_path, token="ghp_synthetic")
    assert code == 0, out
    assert f"repo {REPO}: readable" in out
    assert "warning:" not in out


def test_doctor_online_warns_on_push_access(tmp_path: Path) -> None:
    with make_router(push=True):
        code, out = _doctor(tmp_path, token="ghp_synthetic")
    assert code == 0, out
    warning = next(line for line in out.splitlines() if line.startswith("warning:"))
    assert "can push" in warning
    assert "the account behind the github token can push to example-org/widget-api" in warning
    assert "or a read-only account" in warning


def test_doctor_online_repo_missing_is_error(tmp_path: Path) -> None:
    with make_router() as router:
        router.routes["repo"].mock(return_value=httpx.Response(404, json={"message": "Not Found"}))
        code, out = _doctor(tmp_path, token="ghp_synthetic")
    assert code == 1, out
    assert any(line.startswith("error:") and REPO in line for line in out.splitlines()), out


def _investigate_github_config(tmp_path: Path, *, notify: bool, slack_when: str) -> Path:
    path = _config(tmp_path)
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    raw["lanes"] = {"investigate": {"enabled": True, "slack_when": slack_when}}
    if notify:
        raw["notify"] = [{"type": "slack", "token": "env:SLACK_TOKEN", "channel": "#eng"}]
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    return path


@pytest.mark.parametrize(
    ("notify", "slack_when", "line"),
    [
        (True, "needs_engineering", "investigate: github issues are investigated for Slack only"),
        (False, "needs_engineering", "investigate: github issues are not investigated"),
        (True, "never", "investigate: github issues are not investigated"),
    ],
)
def test_doctor_says_whether_github_issues_are_investigated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, notify: bool, slack_when: str, line: str
) -> None:
    import firstline.agents.claude_sdk as sdk

    monkeypatch.setattr(sdk, "self_test_output_rewrite", lambda: True)
    monkeypatch.setattr(sdk, "managed_settings_sources", lambda: [])
    cfg = _investigate_github_config(tmp_path, notify=notify, slack_when=slack_when)
    result = CliRunner().invoke(
        app,
        ["doctor", "--config", str(cfg), "--offline"],
        env={"GITHUB_TOKEN": None, "SLACK_TOKEN": None, "ANTHROPIC_API_KEY": "sk-synthetic"},
    )
    assert result.exit_code == 0, result.output
    assert line in result.output
