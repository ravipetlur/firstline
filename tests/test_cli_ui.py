"""CLI: `firstline ui` and `replay --db`."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from firstline.cli import app

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "firstline.example.yaml"


def make_config(tmp_path: Path, ui: dict[str, Any] | None = None) -> Path:
    raw = yaml.safe_load(EXAMPLE.read_text())
    raw["context_pack"] = str(ROOT / "context-packs" / "example-saas")
    if ui is not None:
        raw["ui"] = ui
    path = tmp_path / "firstline.yaml"
    path.write_text(yaml.safe_dump(raw))
    return path


class Calls:
    def __init__(self) -> None:
        self.app_kwargs: dict[str, Any] = {}
        self.serve_kwargs: dict[str, Any] | None = None


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> Calls:
    pytest.importorskip("starlette")
    import firstline.ui.server as server

    rec = Calls()

    def fake_create_app(cfg: object, **kwargs: Any) -> object:
        rec.app_kwargs = kwargs
        return object()

    def fake_serve(application: object, **kwargs: Any) -> None:
        rec.serve_kwargs = kwargs

    monkeypatch.setattr(server, "create_app", fake_create_app)
    monkeypatch.setattr(server, "serve", fake_serve)
    return rec


def test_ui_serves_localhost_by_default(tmp_path: Path, calls: Calls) -> None:
    cfg = make_config(tmp_path)
    result = CliRunner().invoke(app, ["ui", "--config", str(cfg)])
    assert result.exit_code == 0, result.output
    assert calls.serve_kwargs == {"host": "127.0.0.1", "port": 8765}
    assert "http://127.0.0.1:8765" in result.output
    assert str(tmp_path / "firstline.db") in result.output
    assert calls.app_kwargs["token"] is None


def test_ui_refuses_remote_bind_without_token(tmp_path: Path, calls: Calls) -> None:
    cfg = make_config(tmp_path)
    result = CliRunner().invoke(app, ["ui", "--config", str(cfg), "--host", "0.0.0.0"])
    assert result.exit_code == 2
    assert "binding 0.0.0.0 needs ui.auth_token: env:NAME in the config" in result.output
    assert calls.serve_kwargs is None


def test_ui_remote_bind_with_token(
    tmp_path: Path, calls: Calls, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = make_config(tmp_path, ui={"auth_token": "env:FL_UI_TOKEN"})
    monkeypatch.delenv("FL_UI_TOKEN", raising=False)
    result = CliRunner().invoke(app, ["ui", "--config", str(cfg), "--host", "0.0.0.0"])
    assert result.exit_code == 1
    assert "missing env var FL_UI_TOKEN" in result.output
    assert calls.serve_kwargs is None

    monkeypatch.setenv("FL_UI_TOKEN", "  s3cret-token \n")
    result = CliRunner().invoke(app, ["ui", "--config", str(cfg), "--host", "0.0.0.0"])
    assert result.exit_code == 0, result.output
    assert calls.app_kwargs["token"] == "s3cret-token"
    assert "s3cret-token" not in result.output
    assert calls.serve_kwargs == {"host": "0.0.0.0", "port": 8765}


def test_ui_blank_token_is_refused(
    tmp_path: Path, calls: Calls, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = make_config(tmp_path, ui={"auth_token": "env:FL_UI_TOKEN"})
    monkeypatch.setenv("FL_UI_TOKEN", "  \n")
    result = CliRunner().invoke(app, ["ui", "--config", str(cfg)])
    assert result.exit_code == 1
    assert "error: ui.auth_token resolves to an empty value" in result.output
    assert calls.serve_kwargs is None


def test_ui_db_override(tmp_path: Path, calls: Calls) -> None:
    cfg = make_config(tmp_path)
    other = tmp_path / "other.db"
    other.touch()
    result = CliRunner().invoke(
        app, ["ui", "--config", str(cfg), "--db", str(other), "--reviewer", "maya"]
    )
    assert result.exit_code == 0, result.output
    assert calls.app_kwargs["db_path"] == other
    assert calls.app_kwargs["default_reviewer"] == "maya"
    assert str(other) in result.output


def test_ui_refuses_an_explicit_db_that_does_not_exist(tmp_path: Path, calls: Calls) -> None:
    cfg = make_config(tmp_path)
    missing = tmp_path / "nope.db"
    result = CliRunner().invoke(app, ["ui", "--config", str(cfg), "--db", str(missing)])
    assert result.exit_code == 2
    assert (
        f"error: no database at {missing} (create one with firstline replay --db {missing}"
        " or run the engine first)"
    ) in result.output.replace("\n", "")
    assert calls.serve_kwargs is None
    assert not missing.exists()


def test_ui_missing_extra(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import builtins

    real_import = builtins.__import__

    def fake_import(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "firstline.ui.server":
            raise ImportError("no starlette")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    result = CliRunner().invoke(app, ["ui", "--config", str(make_config(tmp_path))])
    assert result.exit_code == 1
    assert "error: the admin UI needs the ui extra: pip install 'firstline[ui]'" in result.output


def test_replay_keeps_db(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    db = tmp_path / "demo.db"
    args = [
        "replay",
        str(ROOT / "evals" / "fixtures" / "tickets"),
        "--config",
        str(cfg),
        "--script",
        str(ROOT / "evals" / "fixtures" / "fake_responses.yaml"),
        "--db",
        str(db),
    ]
    env = {"FIRSTLINE_REDACTION_KEY": "cli-test-key"}
    result = CliRunner().invoke(app, args, env=env)
    assert result.exit_code == 0, result.output
    conn = sqlite3.connect(db)
    try:
        (n,) = conn.execute("SELECT COUNT(*) FROM outbox").fetchone()
    finally:
        conn.close()
    assert n > 0

    again = CliRunner().invoke(app, args, env=env)
    assert again.exit_code == 1
    assert f"error: {db} exists" in again.output


def _users_ui() -> dict[str, Any]:
    return {
        "auth_token": "env:FL_UI_TOKEN",
        "users": {"maya": "env:FL_UI_MAYA", "sam": "env:FL_UI_SAM"},
    }


def test_ui_passes_resolved_user_tokens(
    tmp_path: Path, calls: Calls, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FL_UI_TOKEN", "shared-token-value")
    monkeypatch.setenv("FL_UI_MAYA", " maya-token-value\n")
    monkeypatch.setenv("FL_UI_SAM", "sam-token-value")
    cfg = make_config(tmp_path, ui=_users_ui())
    result = CliRunner().invoke(app, ["ui", "--config", str(cfg)])
    assert result.exit_code == 0, result.output
    assert calls.app_kwargs["users"] == {"maya": "maya-token-value", "sam": "sam-token-value"}
    assert "maya-token-value" not in result.output


@pytest.mark.parametrize(
    ("maya", "sam", "needle"),
    [
        ("dup-token-value", "dup-token-value", "maya and sam"),
        ("shared-token-value", "sam-token-value", "ui.auth_token"),
        ("   ", "sam-token-value", "empty"),
    ],
)
def test_ui_refuses_clashing_user_tokens(
    tmp_path: Path,
    calls: Calls,
    monkeypatch: pytest.MonkeyPatch,
    maya: str,
    sam: str,
    needle: str,
) -> None:
    monkeypatch.setenv("FL_UI_TOKEN", "shared-token-value")
    monkeypatch.setenv("FL_UI_MAYA", maya)
    monkeypatch.setenv("FL_UI_SAM", sam)
    cfg = make_config(tmp_path, ui=_users_ui())
    result = CliRunner().invoke(app, ["ui", "--config", str(cfg)])
    assert result.exit_code == 1
    assert needle in result.output
    assert "token-value" not in result.output
    assert calls.serve_kwargs is None


def test_ui_missing_user_token_env(
    tmp_path: Path, calls: Calls, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FL_UI_TOKEN", "shared-token-value")
    monkeypatch.setenv("FL_UI_MAYA", "maya-token-value")
    monkeypatch.delenv("FL_UI_SAM", raising=False)
    cfg = make_config(tmp_path, ui=_users_ui())
    result = CliRunner().invoke(app, ["ui", "--config", str(cfg)])
    assert result.exit_code == 1
    assert "FL_UI_SAM" in result.output
