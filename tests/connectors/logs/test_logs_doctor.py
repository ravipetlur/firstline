from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest
import respx
import yaml
from log_support import NOW, datadog_routes, dataset, elastic_routes, logs_config, loki_routes
from typer.testing import CliRunner

from firstline.cli import app
from firstline.config import LogsConfig
from firstline.connectors.logs.doctor import check_logs

ROOT = Path(__file__).resolve().parents[3]
EXAMPLE = ROOT / "firstline.example.yaml"
SECRETS = ("LOKI_TOKEN", "DD_API_KEY", "DD_APP_KEY", "ES_API_KEY")
BASES = {
    "loki": "https://loki.example.com",
    "datadog": "https://api.datadoghq.com",
    "elasticsearch": "https://search.example.com:9200",
}


@pytest.fixture
def secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in SECRETS:
        monkeypatch.setenv(name, "synthetic")


@pytest.fixture
def no_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in SECRETS:
        monkeypatch.delenv(name, raising=False)


def test_not_configured() -> None:
    assert check_logs(None, offline=True, now=NOW) == (["logs: not configured"], [], [])


@pytest.mark.usefixtures("no_secrets")
def test_offline_lists_config_and_warns_on_missing_secret() -> None:
    with respx.mock(assert_all_called=False) as router:
        lines, warnings, errors = check_logs(logs_config("loki"), offline=True, now=NOW)
        assert len(router.calls) == 0
    assert lines[0] == "logs: 1 backend(s), 2 named queries, max window 24h, 1 tenant mapping(s)"
    assert "logs query checkout: backend main (loki), params [service]" in lines
    assert "logs query tenant_lines: backend main (loki), params [], tenant-scoped" in lines
    assert "logs backend main (loki): check skipped (--offline)" in lines
    assert len(warnings) == 1
    assert "LOKI_TOKEN" in warnings[0]
    assert errors == []


@pytest.mark.usefixtures("secrets")
@pytest.mark.parametrize(
    ("kind", "routes"),
    [("loki", loki_routes), ("datadog", datadog_routes), ("elasticsearch", elastic_routes)],
)
def test_online_runs_one_cheap_read_per_backend(kind: str, routes: Callable[..., None]) -> None:
    with respx.mock(base_url=BASES[kind], assert_all_called=False) as router:
        routes(router, dataset())
        lines, warnings, errors = check_logs(logs_config(kind), offline=False, now=NOW)
        assert len(router.calls) == 1
        body = router.calls[0].request.content
    assert (warnings, errors) == ([], [])
    assert any(line.startswith(f"logs backend main ({kind}): OK") for line in lines), lines
    if kind == "elasticsearch":
        assert b'"size":0' in body.replace(b" ", b"")


@pytest.mark.usefixtures("secrets")
def test_online_backend_failure_is_error() -> None:
    with respx.mock(base_url=BASES["loki"], assert_all_called=False) as router:
        loki_routes(router, dataset(), fail_status=503)
        _, _, errors = check_logs(logs_config("loki"), offline=False, now=NOW)
    assert len(errors) == 1
    assert errors[0].startswith("logs backend main: LogsRetryableError")


@pytest.mark.usefixtures("no_secrets")
def test_online_missing_secret_is_error_and_skips_call() -> None:
    with respx.mock(assert_all_called=False) as router:
        lines, warnings, errors = check_logs(logs_config("loki"), offline=False, now=NOW)
        assert len(router.calls) == 0
    assert warnings == []
    assert len(errors) == 1
    assert "LOKI_TOKEN" in errors[0]
    assert not any(line.startswith("logs backend main") for line in lines)


def _example_block() -> list[str]:
    lines = EXAMPLE.read_text().splitlines()
    block: list[str] = []
    for line in lines[lines.index("# logs:") :]:
        if not line.startswith("#"):
            break
        block.append(line[2:] if line.startswith("# ") else "")
    return block


def test_cli_doctor_offline_with_logs(tmp_path: Path) -> None:
    runner = CliRunner()
    env: dict[str, str | None] = {
        "ANTHROPIC_API_KEY": None,
        "JIRA_TOKEN": None,
        "SLACK_TOKEN": None,
    }
    assert runner.invoke(app, ["init", str(tmp_path)], env=env).exit_code == 0
    cfg = tmp_path / "firstline.yaml"
    cfg.write_text(cfg.read_text() + "\n".join(_example_block()) + "\n")
    result = runner.invoke(app, ["doctor", "--config", str(cfg), "--offline"], env=env)
    assert result.exit_code == 0, result.output
    assert "logs: 1 backend(s)" in result.output


def test_example_logs_block_is_valid() -> None:
    raw = yaml.safe_load("\n".join(_example_block()))
    cfg = LogsConfig.model_validate(raw["logs"])
    assert cfg.is_tenant_scoped("checkout_errors")
    assert cfg.tenants == {"Acme Example": "acme"}
