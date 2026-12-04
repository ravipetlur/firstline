"""CLI: init, doctor, and the wiring helpers in firstline.app."""

from __future__ import annotations

import re
import sys
from importlib import resources
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from firstline.app import load_redaction_secret, resolve_paths
from firstline.autonomy import ActionKind
from firstline.cli import app
from firstline.config import load_config
from firstline.store import open_db

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "firstline.example.yaml"
PACK = ROOT / "context-packs" / "example-saas"
NO_SECRETS = {"ANTHROPIC_API_KEY": None, "JIRA_TOKEN": None, "SLACK_TOKEN": None}


def invoke(*args: str) -> tuple[int, str]:
    result = CliRunner().invoke(app, list(args), env=NO_SECRETS)
    return result.exit_code, result.output


def init_dir(tmp_path: Path) -> Path:
    code, out = invoke("init", str(tmp_path))
    assert code == 0, out
    return tmp_path / "firstline.yaml"


def test_init_creates_files_and_is_idempotent(tmp_path: Path) -> None:
    cfg = init_dir(tmp_path)
    assert cfg.read_text() == EXAMPLE.read_text()
    pack = tmp_path / "context-packs" / "example-saas"
    for rel in ("routing.yaml", "glossary.md", "teams.yaml", "README.md", "kb/sso-setup.md"):
        assert (pack / rel).is_file(), rel
    cfg.write_text(cfg.read_text() + "\n# edited\n")
    code, out = invoke("init", str(tmp_path))
    assert code == 0, out
    assert cfg.read_text().endswith("# edited\n")
    assert "exists" in out
    # the copied config loads and points at the copied pack
    loaded = resolve_paths(load_config(cfg), cfg.parent)
    assert loaded.context_pack == pack.resolve()


def _tree(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def test_packaged_examples_match_repo_copies() -> None:
    packaged = Path(str(resources.files("firstline").joinpath("_examples")))
    assert (packaged / "firstline.example.yaml").read_bytes() == EXAMPLE.read_bytes()
    assert _tree(packaged / "context-packs" / "example-saas") == _tree(PACK)


def test_doctor_offline_ok(tmp_path: Path) -> None:
    cfg = init_dir(tmp_path)
    code, out = invoke("doctor", "--config", str(cfg), "--offline")
    assert code == 0, out
    for kind in ActionKind:
        assert re.search(rf"{kind.value}\s+shadow\s+-\s+shadow", out), out
    assert "claude-opus-5-5" in out
    assert "https://api.anthropic.com" in out
    assert "redacted" in out
    assert "kill switch: off" in out
    assert "skipped (--offline)" in out


def test_doctor_bad_config_exits_1(tmp_path: Path) -> None:
    bad = tmp_path / "bad.yaml"
    bad.write_text("sources: nope\n")
    code, out = invoke("doctor", "--config", str(bad), "--offline")
    assert code == 1
    assert "invalid config" in out


def test_doctor_unpriced_model_exits_1(tmp_path: Path) -> None:
    cfg = init_dir(tmp_path)
    raw = yaml.safe_load(cfg.read_text())
    raw["llm"] = {"provider": "gemini", "model": "gemini-9-pro"}
    cfg.write_text(yaml.safe_dump(raw))
    code, out = invoke("doctor", "--config", str(cfg), "--offline")
    assert code == 1
    assert "no price" in out
    assert "gemini" in out


def test_doctor_flags_uncertain_and_posting_rows(tmp_path: Path) -> None:
    cfg = init_dir(tmp_path)
    conn = open_db(tmp_path / "firstline.db")
    for outcome in ("shadowed", "shadowed", "uncertain", "posting"):
        conn.execute(
            "INSERT INTO outbox (run_id, kind, source, key, outcome, created_at, updated_at)"
            " VALUES ('r', 'internal_note', 'jira', 'SUP-1', ?, '2026-01-01T00:00:00.000000Z',"
            " '2026-01-01T00:00:00.000000Z')",
            (outcome,),
        )
    conn.close()
    code, out = invoke("doctor", "--config", str(cfg), "--offline")
    assert code == 1
    assert re.search(r"shadowed\s*[=:]\s*2", out), out
    assert "uncertain" in out and "posting" in out
    assert "ATTENTION" in out


def test_doctor_shows_kill_switch_from_settings(tmp_path: Path) -> None:
    from firstline.store import SettingsStore

    cfg = init_dir(tmp_path)
    raw = yaml.safe_load(cfg.read_text())
    raw["autonomy"] = {"internal_note": "auto"}
    cfg.write_text(yaml.safe_dump(raw))
    conn = open_db(tmp_path / "firstline.db")
    SettingsStore(conn).set_kill_switch(True, actor="test")
    conn.close()
    code, out = invoke("doctor", "--config", str(cfg), "--offline")
    assert code == 0, out
    assert "kill switch: on" in out
    assert re.search(r"internal_note\s+auto\s+-\s+shadow", out), out


def test_doctor_shows_settings_override(tmp_path: Path) -> None:
    from firstline.store import SettingsStore

    cfg = init_dir(tmp_path)
    conn = open_db(tmp_path / "firstline.db")
    SettingsStore(conn).set("autonomy.internal_note", "suggest", actor="test")
    SettingsStore(conn).set("autonomy.slack_message", "turbo", actor="test")
    conn.close()
    code, out = invoke("doctor", "--config", str(cfg), "--offline")
    assert code == 0, out
    assert re.search(r"internal_note\s+shadow\s+suggest\s+suggest", out), out
    assert re.search(r"slack_message\s+shadow\s+invalid\s+shadow", out), out
    assert re.search(r"draft_pr\s+shadow\s+-\s+shadow", out), out


def test_redaction_secret_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FIRSTLINE_REDACTION_KEY", "abc")
    warnings: list[str] = []
    assert load_redaction_secret(warn=warnings.append) == b"abc"
    assert warnings == []


def test_redaction_secret_random_when_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FIRSTLINE_REDACTION_KEY", raising=False)
    warnings: list[str] = []
    a = load_redaction_secret(warn=warnings.append)
    b = load_redaction_secret(warn=warnings.append)
    assert len(a) >= 32 and a != b
    assert len(warnings) == 2 and "FIRSTLINE_REDACTION_KEY" in warnings[0]


def test_typer_hides_locals_in_tracebacks() -> None:
    assert app.pretty_exceptions_show_locals is False


def test_kill_on_off(tmp_path: Path) -> None:
    from firstline.store import SettingsStore

    cfg = init_dir(tmp_path)
    code, out = invoke("kill", "on", "--config", str(cfg))
    assert code == 0, out
    assert "kill switch: on" in out
    conn = open_db(tmp_path / "firstline.db")
    assert SettingsStore(conn).kill_switch() is True
    rows = conn.execute("SELECT actor FROM audit WHERE event='settings.set'").fetchall()
    actors = [r["actor"] for r in rows]
    assert actors == ["cli"]
    conn.close()
    code, out = invoke("kill", "off", "--config", str(cfg))
    assert code == 0, out
    assert "kill switch: off" in out
    conn = open_db(tmp_path / "firstline.db")
    assert SettingsStore(conn).kill_switch() is False
    conn.close()


def test_kill_rejects_other_values(tmp_path: Path) -> None:
    cfg = init_dir(tmp_path)
    code, _ = invoke("kill", "maybe", "--config", str(cfg))
    assert code != 0


def test_requeue_dead(tmp_path: Path) -> None:
    from firstline.store import JobQueue

    cfg = init_dir(tmp_path)
    conn = open_db(tmp_path / "firstline.db")
    q = JobQueue(conn)
    q.enqueue("jira", "SUP-1", "r1")
    q.enqueue("jira", "SUP-2", "r1")
    job = q.claim("w")
    assert job is not None
    q.fail(job, "boom", retryable=False)
    conn.close()
    code, out = invoke("requeue-dead", "--config", str(cfg))
    assert code == 0, out
    assert "requeued 1" in out
    conn = open_db(tmp_path / "firstline.db")
    states = sorted(r["state"] for r in conn.execute("SELECT state FROM jobs"))
    conn.close()
    assert states == ["queued", "queued"]


def test_run_loop_survives_drain_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import firstline.cli as cli

    cfg = init_dir(tmp_path)

    class StubApp:
        intake: list[object] = []
        closed = False
        drains = 0

        def drain(self) -> int:
            StubApp.drains += 1
            raise RuntimeError("db locked")

        def close(self) -> None:
            StubApp.closed = True

    sleeps: list[float] = []

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        if len(sleeps) >= 2:
            raise KeyboardInterrupt

    monkeypatch.setattr(cli, "build_app", lambda *a, **k: StubApp())
    monkeypatch.setattr(cli.time, "sleep", fake_sleep)
    result = CliRunner().invoke(app, ["run", "--config", str(cfg)], env=NO_SECRETS)
    assert result.exit_code == 0, result.output
    assert StubApp.drains == 2
    assert StubApp.closed
    assert "worker error: RuntimeError" in result.output
    assert "stopped" in result.output


def test_doctor_prints_lookback_and_budget_semantics(tmp_path: Path) -> None:
    cfg = init_dir(tmp_path)
    code, out = invoke("doctor", "--config", str(cfg), "--offline")
    assert code == 0, out
    assert "initial lookback 24h" in out
    assert re.search(r"budget: .*enforce", out), out
    assert "2x per_day" in out


def _enable_investigate(cfg_path: Path, extra: str = "") -> None:
    text = cfg_path.read_text()
    text = text.replace(
        "  # investigate:", "  investigate:\n    enabled: true\n" + extra + "  # investigate:", 1
    )
    cfg_path.write_text(text)


def _use_claude_sdk(cfg_path: Path) -> None:
    """The Claude SDK backend: the investigate doctor checks below are its own."""
    cfg_path.write_text(cfg_path.read_text() + "\ncode_agent:\n  backend: claude_sdk\n")


def test_doctor_investigate_off(tmp_path: Path) -> None:
    cfg = init_dir(tmp_path)
    code, out = invoke("doctor", "--config", str(cfg), "--offline")
    assert code == 0, out
    assert "investigate: off" in out


def test_doctor_investigate_missing_key_errors_with_openai_provider(tmp_path: Path) -> None:
    cfg = init_dir(tmp_path)
    text = cfg.read_text()
    assert "provider: anthropic" in text
    cfg.write_text(text.replace("provider: anthropic", "provider: openai", 1))
    _enable_investigate(cfg)
    _use_claude_sdk(cfg)
    code, out = invoke("doctor", "--config", str(cfg), "--offline")
    assert code == 1, out
    assert "error: investigate: needs an Anthropic key" in out
    assert "ANTHROPIC_API_KEY" in out


def test_doctor_investigate_key_hint_names_the_referenced_variable(tmp_path: Path) -> None:
    cfg = init_dir(tmp_path)
    _enable_investigate(cfg, "    api_key: env:FIRSTLINE_INVESTIGATE_KEY\n")
    _use_claude_sdk(cfg)
    code, out = invoke("doctor", "--config", str(cfg), "--offline")
    assert code == 1, out
    assert "error: investigate: needs an Anthropic key (set FIRSTLINE_INVESTIGATE_KEY" in out
    assert "set ANTHROPIC_API_KEY" not in out


def test_doctor_investigate_key_hint_follows_llm_api_key(tmp_path: Path) -> None:
    cfg = init_dir(tmp_path)
    text = cfg.read_text()
    cfg.write_text(
        text.replace(
            "  # api_key: env:ANTHROPIC_API_KEY   # default per provider",
            "  api_key: env:MAIN_ANTHROPIC_KEY",
            1,
        )
    )
    _enable_investigate(cfg)
    _use_claude_sdk(cfg)
    code, out = invoke("doctor", "--config", str(cfg), "--offline")
    assert code == 1, out
    assert "investigate: needs an Anthropic key (set MAIN_ANTHROPIC_KEY" in out


def _patch_sdk(
    monkeypatch: pytest.MonkeyPatch,
    *,
    rewrite: bool = True,
    canary: bool = True,
    managed: list[Path] | None = None,
) -> list[str]:
    import firstline.agents.claude_sdk as sdk

    calls: list[str] = []
    monkeypatch.setattr(sdk, "self_test_output_rewrite", lambda: rewrite, raising=False)

    def fake_canary() -> bool:
        calls.append("canary")
        return canary

    monkeypatch.setattr(sdk, "canary_self_test", fake_canary, raising=False)
    monkeypatch.setattr(sdk, "managed_settings_sources", lambda: managed or [], raising=False)
    return calls


def _invoke_with_key(*args: str) -> tuple[int, str]:
    result = CliRunner().invoke(
        app,
        list(args),
        env={**NO_SECRETS, "ANTHROPIC_API_KEY": "sk-test", "JIRA_TOKEN": "t", "SLACK_TOKEN": "t"},
    )
    return result.exit_code, result.output


def _investigate_cfg_file(tmp_path: Path) -> Path:
    cfg = init_dir(tmp_path)
    _enable_investigate(cfg)
    _use_claude_sdk(cfg)
    (tmp_path / "repo").mkdir()
    # A local file:/// remote: valid for the code catalog, so doctor's code check passes.
    (tmp_path / "context-packs" / "example-saas" / "repos.yaml").write_text(
        f"repos:\n  - name: acme-api\n    url: {(tmp_path / 'repo').as_uri()}\n"
    )
    return cfg


def test_doctor_investigate_ok_offline_skips_canary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _investigate_cfg_file(tmp_path)
    calls = _patch_sdk(monkeypatch)
    code, out = _invoke_with_key("doctor", "--config", str(cfg), "--offline")
    assert code == 0, out
    assert "investigate: on" in out
    assert "investigate: pricing present for claude-opus-5-5" in out
    assert "canary self-test skipped (--offline)" in out
    assert "canary self-test passed" not in out
    assert calls == []


def test_doctor_investigate_canary_runs_online_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _investigate_cfg_file(tmp_path)
    calls = _patch_sdk(monkeypatch)
    # sources would hit the network: drop them from this run's capability check
    import firstline.cli as cli

    monkeypatch.setattr(cli, "_capability", lambda src: "ok")
    # the local repo is a plain directory, not a git remote: skip the code check's ls-remote
    import firstline.connectors.code.admin as code_admin

    monkeypatch.setattr(code_admin, "ls_remote", lambda spec, **kw: "0" * 40)
    code, out = _invoke_with_key("doctor", "--config", str(cfg))
    assert code == 0, out
    assert "investigate: canary self-test passed" in out
    assert calls == ["canary"]


def test_doctor_investigate_canary_failure_is_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _investigate_cfg_file(tmp_path)
    _patch_sdk(monkeypatch, canary=False)
    import firstline.cli as cli

    monkeypatch.setattr(cli, "_capability", lambda src: "ok")
    code, out = _invoke_with_key("doctor", "--config", str(cfg))
    assert code == 1, out
    assert "investigate: canary self-test failed (lane disabled)" in out


def test_doctor_investigate_cannot_rewrite_is_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _investigate_cfg_file(tmp_path)
    _patch_sdk(monkeypatch, rewrite=False)
    code, out = _invoke_with_key("doctor", "--config", str(cfg), "--offline")
    assert code == 1, out
    assert "investigate: SDK cannot rewrite tool output; lane disabled" in out


_SERVER_MANAGED_WARNING = (
    "warning: investigate: the Anthropic API key's organization must not use server-managed"
    " Claude Code settings; they apply to investigate runs and are not reliably detectable"
    " (lanes.investigate.api_key can name a key from another organization)"
)


def test_doctor_investigate_warns_server_managed_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _investigate_cfg_file(tmp_path)
    _patch_sdk(monkeypatch)
    code, out = _invoke_with_key("doctor", "--config", str(cfg), "--offline")
    assert code == 0, out  # a standing warning, not an error
    assert _SERVER_MANAGED_WARNING in out
    # Doctor has no run context, so it explains the abort a run may report.
    assert 'a run that ends with "managed settings present"' in out

    off = init_dir(tmp_path / "off")
    code, out = invoke("doctor", "--config", str(off), "--offline")
    assert code == 0, out
    assert "server-managed" not in out


def test_doctor_investigate_managed_settings_is_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _investigate_cfg_file(tmp_path)
    managed = tmp_path / "managed-settings.json"
    _patch_sdk(monkeypatch, managed=[managed])
    code, out = _invoke_with_key("doctor", "--config", str(cfg), "--offline")
    assert code == 1, out
    assert (
        f"investigate: managed Claude Code settings present ({managed});"
        " the investigate lane refuses to run"
    ) in out


def test_doctor_investigate_sdk_not_installed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _investigate_cfg_file(tmp_path)
    monkeypatch.setitem(sys.modules, "firstline.agents.claude_sdk", None)
    code, out = _invoke_with_key("doctor", "--config", str(cfg), "--offline")
    assert code == 1, out
    assert "investigate: claude-agent-sdk not installed (uv sync --extra claude-sdk)" in out
    assert "--extra investigate" not in out  # the hint names the claude-sdk extra, not the alias


def test_doctor_investigate_unpriced_model_is_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = init_dir(tmp_path)
    _enable_investigate(cfg, "    model: no-such-model\n")
    _use_claude_sdk(cfg)
    _patch_sdk(monkeypatch)
    code, out = _invoke_with_key("doctor", "--config", str(cfg), "--offline")
    assert code == 1, out
    assert "investigate: pricing" in out and "no-such-model" in out


def test_doctor_investigate_counts_catalog_repos(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = init_dir(tmp_path)  # the example pack's repos.yaml names a (fictional) remote
    _enable_investigate(cfg)
    _patch_sdk(monkeypatch)
    code, out = _invoke_with_key("doctor", "--config", str(cfg), "--offline")
    assert code == 0, out
    assert "investigate: 1 repo(s) in the code catalog" in out
    assert "warning: code repo web-app: not synced yet" in out  # the code check's, not ours
    assert "investigate: named log queries: none (logs: not configured)" in out
    assert "Task 10" not in out


def test_doctor_investigate_without_repos_yaml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = init_dir(tmp_path)
    _enable_investigate(cfg)
    (tmp_path / "context-packs" / "example-saas" / "repos.yaml").unlink()
    _patch_sdk(monkeypatch)
    code, out = _invoke_with_key("doctor", "--config", str(cfg), "--offline")
    assert code == 0, out
    assert "investigate: no repos.yaml (investigations run without code)" in out


def test_doctor_investigate_invalid_catalog_reported_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = init_dir(tmp_path)
    _enable_investigate(cfg)
    (tmp_path / "context-packs" / "example-saas" / "repos.yaml").write_text(
        "repos:\n  - name: acme-api\n    url: ../repos/acme-api\n"
    )
    _patch_sdk(monkeypatch)
    code, out = _invoke_with_key("doctor", "--config", str(cfg), "--offline")
    assert code == 1, out
    assert out.count("error: repos.yaml: invalid repo catalog") == 1
    assert "investigate: repo catalog invalid (see the repos.yaml error)" in out


def test_doctor_investigate_lists_named_log_queries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _investigate_cfg_file(tmp_path)
    cfg.write_text(
        cfg.read_text() + "\nlogs:\n"
        "  backends:\n"
        "    main: {type: loki, url: 'https://logs.example.com'}\n"
        "  queries:\n"
        "    api_errors: {backend: main, description: API errors, template: '{app=\"api\"}'}\n"
        "    slow_jobs: {backend: main, description: Slow jobs, template: '{app=\"jobs\"}'}\n"
    )
    _patch_sdk(monkeypatch)
    code, out = _invoke_with_key("doctor", "--config", str(cfg), "--offline")
    assert code == 0, out
    assert "investigate: named log queries: api_errors, slow_jobs" in out
