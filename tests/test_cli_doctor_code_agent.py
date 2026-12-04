"""`doctor`'s code agent section: the local backend's checks, `--live`, and the SDK backend's
unchanged ones."""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

import firstline.cli as cli
from firstline.cli import app
from firstline.config import ConfigError
from firstline.llm.converse import (
    AssistantTurn,
    ConverseRequest,
    ConverseResponse,
    ModelUsage,
    ToolCall,
)
from firstline.llm.fake import FakeProvider
from firstline.llm.types import LLMRejected, Usage

ENV: dict[str, str | None] = {
    "ANTHROPIC_API_KEY": "sk-test",
    "JIRA_TOKEN": "t",
    "SLACK_TOKEN": "t",
}


class _Provider(FakeProvider):
    def __init__(self, available: bool | None = True) -> None:
        super().__init__({})
        self.available = available
        self.looked_up: list[str] = []
        self.probes = 0
        self.probe_requests: list[ConverseRequest] = []

    def model_available(self, model: str) -> bool | None:
        self.looked_up.append(model)
        return self.available

    def converse(self, req: ConverseRequest) -> ConverseResponse:
        self.probes += 1
        self.probe_requests.append(req)
        return ConverseResponse(
            turn=AssistantTurn("", self.calls()),
            usage=(ModelUsage(req.model, Usage(1000, 100)),),
            stop="tool_use",
        )

    def calls(self) -> tuple[ToolCall, ...]:
        return (ToolCall("c1", "ping", {"text": "ok"}),)


class _NoPing(_Provider):
    def calls(self) -> tuple[ToolCall, ...]:
        return ()


def _config(tmp_path: Path, extra: str = "") -> Path:
    assert CliRunner().invoke(app, ["init", str(tmp_path)]).exit_code == 0
    cfg = tmp_path / "firstline.yaml"
    text = cfg.read_text().replace(
        "  # investigate:", "  investigate:\n    enabled: true\n  # investigate:", 1
    )
    cfg.write_text(text + extra)
    return cfg


def _agent(out: str) -> str:
    """The code agent section's lines (an online doctor also checks sources and repos, which
    cannot reach the network here)."""
    return "\n".join(line for line in out.splitlines() if "code agent:" in line)


def _run(
    monkeypatch: pytest.MonkeyPatch, cfg: Path, *args: str, provider: _Provider | None = None
) -> tuple[int, str, _Provider]:
    p = provider or _Provider()
    monkeypatch.setattr(cli, "build_tool_provider", lambda name, key, url: p)
    result = CliRunner().invoke(app, ["doctor", "--config", str(cfg), *args], env=ENV)
    return result.exit_code, result.output, p


def test_doctor_local_prints_backend_and_models(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    code, out, _ = _run(monkeypatch, _config(tmp_path), "--offline")
    assert "code agent: backend=local provider=anthropic models: investigate=" in out, out
    assert "code agent: self-test passed" in out
    assert "claude-agent-sdk" not in out and "canary" not in out
    assert code == 0, out


def test_doctor_local_offline_skips_lookup_runs_self_test(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _config(tmp_path)
    code, out, offline = _run(monkeypatch, cfg, "--offline")
    assert code == 0, out
    assert offline.looked_up == [] and "self-test passed" in out
    _, out, online = _run(monkeypatch, cfg)
    assert online.looked_up and "model lookup" in out


@pytest.mark.parametrize(
    ("available", "line", "code"),
    [(False, "error: code agent: model", 1), (None, "warning: code agent: model", 0)],
)
def test_doctor_model_lookup_false_error_none_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, available: bool | None, line: str, code: int
) -> None:
    _, out, _ = _run(monkeypatch, _config(tmp_path), provider=_Provider(available))
    assert line in out, out
    assert ("error: code agent:" in out) == (code == 1), out


@pytest.mark.parametrize("status", [401, 403])
def test_doctor_rejected_key_is_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    class Rejecting(_Provider):
        def model_available(self, model: str) -> bool | None:
            self.looked_up.append(model)
            raise LLMRejected(status, "vendor detail jane.doe@acme.example")

    _, out, p = _run(monkeypatch, _config(tmp_path), provider=Rejecting())
    assert p.looked_up
    for model in p.looked_up:
        assert f"error: code agent: the provider rejected the key for {model}" in out, out
    assert "could not be confirmed" not in out and "could not look up" not in out, out
    assert "acme.example" not in out, out


def test_doctor_local_key_and_pricing_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _config(tmp_path)
    cfg.write_text(
        cfg.read_text().replace("    enabled: true\n", "    enabled: true\n    model: nope\n", 1)
    )
    result = CliRunner().invoke(
        app, ["doctor", "--config", str(cfg), "--offline"], env={**ENV, "ANTHROPIC_API_KEY": None}
    )
    assert result.exit_code == 1
    assert "error: code agent: key not set (ANTHROPIC_API_KEY)" in result.output
    assert "error: code agent: pricing:" in result.output and "nope" in result.output


def test_doctor_missing_extra_is_an_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def missing(name: str, key: str, url: str | None) -> _Provider:
        raise ConfigError("provider 'anthropic' needs: uv add 'firstline[anthropic]'")

    monkeypatch.setattr(cli, "build_tool_provider", missing)
    result = CliRunner().invoke(
        app, ["doctor", "--config", str(_config(tmp_path)), "--offline"], env=ENV
    )
    assert result.exit_code == 1
    assert "error: code agent: provider 'anthropic' needs" in result.output
    assert "self-test passed" in result.output


def test_doctor_says_what_it_skipped_without_a_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def missing(name: str, key: str, url: str | None) -> _Provider:
        raise ConfigError("provider 'anthropic' needs: uv add 'firstline[anthropic]'")

    monkeypatch.setattr(cli, "build_tool_provider", missing)
    result = CliRunner().invoke(
        app, ["doctor", "--config", str(_config(tmp_path)), "--live"], env=ENV
    )
    assert result.exit_code == 1
    assert "code agent: model lookup skipped (no provider to ask)" in result.output
    assert "code agent: live probe skipped (no provider to call)" in result.output


def test_doctor_live_skips_a_model_that_is_not_available(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, out, provider = _run(monkeypatch, _config(tmp_path), "--live", provider=_Provider(False))
    assert provider.probes == 0  # no paid call that cannot succeed
    assert "code agent: live probe claude-opus-5-5 skipped (the model is not available)" in out


def test_doctor_live_without_usage_is_a_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class NoUsage(_Provider):
        def converse(self, req: ConverseRequest) -> ConverseResponse:
            resp = super().converse(req)
            return ConverseResponse(turn=resp.turn, usage=(), stop="tool_use", usage_missing=True)

    code, out, _ = _run(monkeypatch, _config(tmp_path), "--live", provider=NoUsage())
    assert (
        "warning: code agent: live probe claude-opus-5-5: valid tool call; the provider reported"
        " no usage, so the loop will charge each call at its worst case"
    ) in out
    assert "error: code agent: live probe" not in out


def test_doctor_live_prints_cost(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, out, provider = _run(monkeypatch, _config(tmp_path), "--live")
    assert provider.probes == 1  # one lane, one distinct model
    section = _agent(out)
    assert "live probe claude-opus-5-5: valid tool call" in section, out
    assert "1000 input, 100 output tokens, $0.0060" in section
    assert "not in the spend ledger" in section


def test_doctor_live_probes_at_the_lane_effort(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _config(tmp_path)
    text = cfg.read_text().replace(
        "    enabled: true\n", "    enabled: true\n    effort: medium\n", 1
    )
    cfg.write_text(text)
    _, out, provider = _run(monkeypatch, cfg, "--live")
    [req] = provider.probe_requests
    assert req.effort == "medium", out


def test_doctor_live_failure_says_what_the_probe_cost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    code, out, _ = _run(monkeypatch, _config(tmp_path), "--live", provider=_NoPing())
    assert code == 1
    assert (
        "code agent: live probe claude-opus-5-5 failed: no valid ping call came back"
        " (stop: tool_use); paid 1000 input, 100 output tokens, $0.0060"
    ) in out


def test_live_with_offline_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    code, out, provider = _run(monkeypatch, _config(tmp_path), "--live", "--offline")
    assert code == 2, out
    assert provider.probes == 0


def test_doctor_without_live_never_calls_converse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, _, provider = _run(monkeypatch, _config(tmp_path))
    assert provider.probes == 0


def test_doctor_sdk_backend_unchanged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import firstline.agents.claude_sdk as sdk

    monkeypatch.setattr(sdk, "self_test_output_rewrite", lambda: True, raising=False)
    monkeypatch.setattr(sdk, "canary_self_test", lambda: True, raising=False)
    monkeypatch.setattr(sdk, "managed_settings_sources", lambda: [], raising=False)
    cfg = _config(tmp_path, "\ncode_agent:\n  backend: claude_sdk\n")
    code, out, provider = _run(monkeypatch, cfg, "--offline")
    assert code == 0, out
    assert "code agent: backend=claude_sdk" in out
    assert "investigate: Anthropic key set (ANTHROPIC_API_KEY)" in out
    assert "investigate: canary self-test skipped (--offline)" in out
    assert "self-test passed" not in out and provider.looked_up == []
