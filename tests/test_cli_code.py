"""`firstline code sync`, the doctor code check, the example catalog and wiring."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml
from contract.code_repo import build_git_repo
from typer.testing import CliRunner

from firstline.app import resolve_paths
from firstline.cli import app
from firstline.config import FirstlineConfig, load_config
from firstline.connectors.code import RepoCatalog, admin, open_code_reader
from firstline.connectors.code.admin import doctor_report
from firstline.connectors.code.git import SYNC_FILE, GitError, GitNotFoundError

ROOT = Path(__file__).resolve().parents[1]
PACK = ROOT / "context-packs" / "example-saas"
NO_SECRETS = {"ANTHROPIC_API_KEY": None, "JIRA_TOKEN": None, "SLACK_TOKEN": None}
SECRET = b"k" * 32


def invoke(*args: str) -> tuple[int, str]:
    result = CliRunner().invoke(app, list(args), env=NO_SECRETS)
    return result.exit_code, result.output


def init_dir(tmp_path: Path) -> Path:
    code, out = invoke("init", str(tmp_path))
    assert code == 0, out
    return tmp_path / "firstline.yaml"


def pack_of(tmp_path: Path) -> Path:
    return tmp_path / "context-packs" / "example-saas"


def file_catalog(tmp_path: Path, url: str) -> None:
    (pack_of(tmp_path) / "repos.yaml").write_text(
        yaml.safe_dump({"repos": [{"name": "web-app", "url": url, "default_branch": "main"}]})
    )


def local_repo_catalog(tmp_path: Path) -> None:
    repo = build_git_repo(tmp_path / "upstream")
    file_catalog(tmp_path, f"file://{repo}")


def test_example_pack_has_valid_catalog() -> None:
    assert RepoCatalog.load(PACK / "repos.yaml").names() == ["web-app"]


def test_code_reading_belongs_to_the_investigate_lane() -> None:
    code, out = invoke("code", "--help")
    assert code == 0 and "investigate lane" in out and "assist lane" not in out
    assert "the investigate lane may read" in (PACK / "repos.yaml").read_text().split("\n")[0]
    rows = (PACK / "README.md").read_text().splitlines()
    [row] = [r for r in rows if r.startswith("| `repos.yaml`")]
    assert "| investigate lane (code reading) |" in row
    assert "code-mirrors/" in (ROOT / ".gitignore").read_text().splitlines()


def test_doctor_offline_reports_unsynced_repo_as_warning(tmp_path: Path) -> None:
    cfg = init_dir(tmp_path)
    code, out = invoke("doctor", "--config", str(cfg), "--offline")
    assert code == 0, out
    assert "code: 1 repo(s)" in out
    assert "warning: code repo web-app: not synced yet" in out


def test_code_sync_and_doctor_after_sync(tmp_path: Path) -> None:
    cfg = init_dir(tmp_path)
    local_repo_catalog(tmp_path)
    code, out = invoke("code", "sync", "--config", str(cfg))
    assert code == 0, out
    assert "web-app: synced" in out
    assert "code sync: 1 ok, 0 failed" in out
    assert (tmp_path / "code-mirrors" / "web-app.git").is_dir()
    code, out = invoke("doctor", "--config", str(cfg), "--offline")
    assert code == 0, out
    assert "mirror at" in out


def test_code_sync_failure_exits_1(tmp_path: Path) -> None:
    cfg = init_dir(tmp_path)
    file_catalog(tmp_path, f"file://{tmp_path / 'missing'}")
    code, out = invoke("code", "sync", "--config", str(cfg))
    assert code == 1
    assert "web-app: error:" in out
    assert "1 failed" in out


def test_code_sync_unknown_repo_exits_1(tmp_path: Path) -> None:
    cfg = init_dir(tmp_path)
    local_repo_catalog(tmp_path)
    code, out = invoke("code", "sync", "--config", str(cfg), "--repo", "nope")
    assert code == 1
    assert "unknown repo" in out


def test_code_sync_without_catalog_exits_0(tmp_path: Path) -> None:
    cfg = init_dir(tmp_path)
    (pack_of(tmp_path) / "repos.yaml").unlink()
    code, out = invoke("code", "sync", "--config", str(cfg))
    assert code == 0, out
    assert "nothing to sync" in out


def synced_config(tmp_path: Path, branch: str = "main") -> FirstlineConfig:
    """An initialised dir whose catalog points at a local repo, synced once."""
    cfg_path = init_dir(tmp_path)
    repo = build_git_repo(tmp_path / "upstream")
    (pack_of(tmp_path) / "repos.yaml").write_text(
        yaml.safe_dump(
            {"repos": [{"name": "web-app", "url": f"file://{repo}", "default_branch": branch}]}
        )
    )
    invoke("code", "sync", "--config", str(cfg_path))
    return resolve_paths(load_config(cfg_path), tmp_path)


def sync_file(tmp_path: Path) -> Path:
    return tmp_path / "code-mirrors" / "web-app.git" / SYNC_FILE


def test_doctor_reports_fresh_sync(tmp_path: Path) -> None:
    report = doctor_report(synced_config(tmp_path), offline=True)
    [line] = [x for x in report.lines if x.startswith("code repo web-app")]
    assert re.fullmatch(r"code repo web-app: mirror at [0-9a-f]{12}, synced 0m ago", line), line
    assert report.warnings == [] and report.errors == []


@pytest.mark.parametrize(
    ("age", "shown", "stale"),
    [
        (timedelta(hours=3, minutes=5), "3h", False),
        (timedelta(hours=47), "47h", False),
        (timedelta(hours=49), "2d", True),
        (timedelta(days=9, hours=1), "9d", True),
    ],
)
def test_doctor_reports_sync_age(tmp_path: Path, age: timedelta, shown: str, stale: bool) -> None:
    cfg = synced_config(tmp_path)
    record = json.loads(sync_file(tmp_path).read_text())
    record["synced_at"] = (datetime.now(UTC) - age).isoformat()
    sync_file(tmp_path).write_text(json.dumps(record))
    report = doctor_report(cfg, offline=True)
    assert any(x.endswith(f", synced {shown} ago") for x in report.lines), report.lines
    expected = [f"code repo web-app: last sync {shown} ago (run: firstline code sync)"]
    assert report.warnings == (expected if stale else [])


def test_doctor_sync_time_unknown(tmp_path: Path) -> None:
    cfg = synced_config(tmp_path)
    sync_file(tmp_path).unlink()  # a mirror synced before the record existed
    report = doctor_report(cfg, offline=True)
    assert any(x.endswith(", last sync time unknown") for x in report.lines), report.lines
    assert report.warnings == []


def test_doctor_reports_missing_branch(tmp_path: Path) -> None:
    cfg = synced_config(tmp_path, branch="release")
    assert (tmp_path / "code-mirrors" / "web-app.git" / "HEAD").exists()
    report = doctor_report(cfg, offline=True)
    assert report.warnings == [
        "code repo web-app: mirror present but branch 'release' missing (run: firstline code sync)"
    ]
    assert not any("not synced yet" in x for x in report.warnings)


@pytest.mark.parametrize(
    ("version", "error"),
    [
        ((2, 31), "code: git 2.31 is too old (need >= 2.32 for config isolation)"),
        (GitNotFoundError("git executable not found"), "code: git executable not found"),
        (GitError("git version failed (exit 1): boom"), "code: git version check failed"),
    ],
)
def test_doctor_checks_git_version(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    version: tuple[int, int] | Exception,
    error: str,
) -> None:
    cfg = resolve_paths(load_config(init_dir(tmp_path)), tmp_path)

    def fake_version(timeout_s: float = 30) -> tuple[int, int]:
        if isinstance(version, Exception):
            raise version
        return version

    monkeypatch.setattr(admin, "git_version", fake_version)
    report = doctor_report(cfg, offline=True)
    assert any(e.startswith(error) for e in report.errors), report.errors
    monkeypatch.setattr(admin, "git_version", lambda timeout_s=30: (2, 32))
    report = doctor_report(cfg, offline=True)
    assert "code: git 2.32" in report.lines and report.errors == []


def test_doctor_skips_git_check_without_catalog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = resolve_paths(load_config(init_dir(tmp_path)), tmp_path)
    (pack_of(tmp_path) / "repos.yaml").unlink()

    def never(timeout_s: float = 30) -> tuple[int, int]:
        raise AssertionError("git version must not be checked")

    monkeypatch.setattr(admin, "git_version", never)
    assert doctor_report(cfg, offline=True).errors == []


def test_doctor_online_checks_remote(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = init_dir(tmp_path)
    local_repo_catalog(tmp_path)
    monkeypatch.setattr("firstline.cli._capability", lambda src: "ok")
    for name in ("ANTHROPIC_API_KEY", "JIRA_TOKEN", "SLACK_TOKEN"):
        monkeypatch.setenv(name, "test-value")
    result = CliRunner().invoke(app, ["doctor", "--config", str(cfg)])
    code, out = result.exit_code, result.output
    assert code == 0, out
    assert "remote reachable" in out


def test_relative_mirror_dir_resolves_against_config_dir(tmp_path: Path) -> None:
    cfg_path = init_dir(tmp_path)
    raw = yaml.safe_load(cfg_path.read_text())
    raw["code"] = {"mirror_dir": "./mirrors"}
    cfg_path.write_text(yaml.safe_dump(raw))
    cfg = resolve_paths(load_config(cfg_path), tmp_path)
    assert cfg.code.mirror_dir == (tmp_path / "mirrors").resolve()


def test_open_code_reader(tmp_path: Path) -> None:
    cfg_path = init_dir(tmp_path)
    local_repo_catalog(tmp_path)
    code, out = invoke("code", "sync", "--config", str(cfg_path))
    assert code == 0, out
    cfg = resolve_paths(load_config(cfg_path), tmp_path)
    reader = open_code_reader(cfg, redaction_secret=SECRET)
    assert reader is not None
    assert [r.name for r in reader.repos()] == ["web-app"]
    (pack_of(tmp_path) / "repos.yaml").unlink()
    assert open_code_reader(cfg, redaction_secret=SECRET) is None


def test_open_code_reader_uses_search_timeout(tmp_path: Path) -> None:
    cfg_path = init_dir(tmp_path)
    raw = yaml.safe_load(cfg_path.read_text())
    raw["code"] = {"search_timeout_seconds": 12.5}
    cfg_path.write_text(yaml.safe_dump(raw))
    cfg = resolve_paths(load_config(cfg_path), tmp_path)
    reader = open_code_reader(cfg, redaction_secret=SECRET)
    assert reader is not None
    limits = reader._limits  # pyright: ignore[reportPrivateUsage]
    assert limits.search_timeout_s == 12.5
    assert limits.max_hits == 100  # every other limit keeps its default
