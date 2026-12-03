from pathlib import Path

import pytest

from firstline.autonomy import ActionKind, Mode
from firstline.config import ConfigError, SecretRef, load_config

EXAMPLE = Path(__file__).parent.parent / "firstline.example.yaml"

MINIMAL = """
context_pack: ./cp
sources:
  - type: jira
    site: https://example-support.atlassian.net
    email: bot@example.com
    token: env:JIRA_TOKEN
    projects: [SUP]
"""


def write(tmp_path: Path, extra: str = "") -> Path:
    p = tmp_path / "c.yaml"
    p.write_text(MINIMAL + extra)
    return p


def test_defaults_all_shadow(tmp_path: Path) -> None:
    cfg = load_config(write(tmp_path))
    assert set(cfg.autonomy) == set(ActionKind)
    assert all(m == Mode.SHADOW for m in cfg.autonomy.values())


def test_partial_autonomy_fills_shadow(tmp_path: Path) -> None:
    cfg = load_config(write(tmp_path, "autonomy: {internal_note: auto}\n"))
    assert cfg.autonomy[ActionKind.INTERNAL_NOTE] == Mode.AUTO
    assert cfg.autonomy[ActionKind.SLACK_MESSAGE] == Mode.SHADOW


def test_internal_only_cannot_be_false(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="internal_only"):
        load_config(write(tmp_path, "safety: {internal_only: false}\n"))


def test_secret_ref_reads_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FL_TEST_SECRET", "s3cret")
    assert SecretRef("env:FL_TEST_SECRET").resolve() == "s3cret"


def test_secret_ref_missing_env_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FL_TEST_MISSING", raising=False)
    with pytest.raises(ConfigError, match="missing env var FL_TEST_MISSING"):
        SecretRef("env:FL_TEST_MISSING").resolve()


def test_secret_ref_rejects_literal(tmp_path: Path) -> None:
    p = tmp_path / "c.yaml"
    p.write_text(MINIMAL.replace("env:JIRA_TOKEN", "plaintext-token"))
    with pytest.raises(ConfigError, match="sources.0.token"):
        load_config(p)


def test_example_config_loads(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JIRA_TOKEN", "j")
    monkeypatch.setenv("SLACK_TOKEN", "s")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "a")
    cfg = load_config(EXAMPLE)
    assert cfg.sources[0].bot_account_ids == ["firstline-bot"]
    assert cfg.sources[0].token.resolve() == "j"
    assert cfg.notify[0].channel == "#support-eng"
    assert cfg.llm.provider == "anthropic"
    assert cfg.safety.internal_only is True


def test_provider_default_api_key_env(tmp_path: Path) -> None:
    cfg = load_config(write(tmp_path, "llm: {provider: openai, model: gpt-x}\n"))
    assert cfg.llm.api_key == "env:OPENAI_API_KEY"
    assert load_config(write(tmp_path)).llm.api_key == "env:ANTHROPIC_API_KEY"


def test_base_url_only_for_openai(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="base_url"):
        load_config(write(tmp_path, "llm: {provider: gemini, base_url: https://x.example.com}\n"))
    cfg = load_config(write(tmp_path, "llm: {provider: openai, base_url: https://x.example.com}\n"))
    assert cfg.llm.base_url is not None


def test_missing_file_is_config_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        load_config(tmp_path / "nope.yaml")


def test_secret_ref_rejects_trailing_newline(tmp_path: Path) -> None:
    p = tmp_path / "c.yaml"
    p.write_text(MINIMAL.replace("token: env:JIRA_TOKEN", 'token: "env:JIRA_TOKEN\\n"'))
    with pytest.raises(ConfigError, match="sources.0.token"):
        load_config(p)


def test_invalid_yaml_is_config_error(tmp_path: Path) -> None:
    p = tmp_path / "c.yaml"
    p.write_text("a: [unclosed\n")
    with pytest.raises(ConfigError, match="invalid YAML"):
        load_config(p)


def test_non_mapping_top_level_is_config_error(tmp_path: Path) -> None:
    p = tmp_path / "c.yaml"
    p.write_text("- a\n- b\n")
    with pytest.raises(ConfigError, match="mapping"):
        load_config(p)


def test_undecodable_file_is_config_error(tmp_path: Path) -> None:
    p = tmp_path / "c.yaml"
    p.write_bytes(b"\xff\xfe\x00bad")
    with pytest.raises(ConfigError, match="cannot read"):
        load_config(p)


def test_budget_must_be_positive(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="per_run_usd"):
        load_config(write(tmp_path, "llm: {budget: {per_run_usd: 0}}\n"))


def test_poll_interval_must_be_positive(tmp_path: Path) -> None:
    p = tmp_path / "c.yaml"
    p.write_text(MINIMAL + "    poll_every_seconds: 0\n")
    with pytest.raises(ConfigError, match="poll_every_seconds"):
        load_config(p)


def test_initial_lookback_hours_default_and_bounds(tmp_path: Path) -> None:
    from firstline.config import JiraSourceConfig

    base = {
        "site": "https://x.example.com",
        "email": "bot@example.com",
        "token": "env:T",
        "projects": ["SUP"],
    }
    assert JiraSourceConfig.model_validate(base).initial_lookback_hours == 24
    zero = JiraSourceConfig.model_validate({**base, "initial_lookback_hours": 0})
    assert zero.initial_lookback_hours == 0
    with pytest.raises(ValueError):
        JiraSourceConfig.model_validate({**base, "initial_lookback_hours": -1})


def test_load_config_reads_utf8(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = write(tmp_path, "# caf\u00e9 \u2014 note\n")
    encodings: list[object] = []
    orig = Path.read_text

    def spy(self: Path, encoding: str | None = None, errors: str | None = None) -> str:
        encodings.append(encoding)
        return orig(self, encoding=encoding, errors=errors)

    monkeypatch.setattr(Path, "read_text", spy)
    load_config(path)
    assert encodings == ["utf-8"]


def test_initial_lookback_hours_capped_at_30_days(tmp_path: Path) -> None:
    ok = MINIMAL.replace("projects: [SUP]", "projects: [SUP]\n    initial_lookback_hours: 720")
    path = tmp_path / "ok.yaml"
    path.write_text(ok)
    assert load_config(path).sources[0].initial_lookback_hours == 720
    path.write_text(ok.replace("720", "721"))
    with pytest.raises(ConfigError, match="initial_lookback_hours"):
        load_config(path)


def test_config_defaults_match_spec(tmp_path: Path) -> None:
    from decimal import Decimal

    inv = load_config(write(tmp_path)).lanes.investigate
    assert inv.enabled is False
    assert inv.on_routes == ["bug"]
    assert inv.model == "claude-opus-5-5"
    assert inv.effort == "high"
    assert inv.max_usd_per_run == Decimal("2")
    assert inv.max_turns == 40
    assert inv.max_tool_calls == 60
    assert inv.max_repos == 2
    assert inv.max_per_day == 50
    assert inv.max_concurrent == 1
    assert inv.slack_when == "needs_engineering"


def test_investigate_slack_when_rejects_unknown(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        load_config(write(tmp_path, "lanes: {investigate: {slack_when: always}}\n"))


@pytest.mark.parametrize("effort", ["low", "medium", "high", "xhigh", "max"])
def test_investigate_effort_accepts_the_sdk_levels(tmp_path: Path, effort: str) -> None:
    cfg = load_config(write(tmp_path, f"lanes: {{investigate: {{effort: {effort}}}}}\n"))
    assert cfg.lanes.investigate.effort == effort


def test_investigate_effort_rejects_a_typo(tmp_path: Path) -> None:
    # A typo used to pass config and doctor, then fail every run's setup.
    with pytest.raises(ConfigError, match="effort"):
        load_config(write(tmp_path, "lanes: {investigate: {effort: hgih}}\n"))


def test_investigate_api_key_is_optional_and_an_env_reference(tmp_path: Path) -> None:
    assert load_config(write(tmp_path)).lanes.investigate.api_key is None
    sdk = "code_agent: {backend: claude_sdk}\n"  # the lane keys are the SDK backend's
    cfg = load_config(
        write(tmp_path, sdk + "lanes: {investigate: {api_key: env:INVESTIGATE_KEY}}\n")
    )
    assert cfg.lanes.investigate.api_key == "env:INVESTIGATE_KEY"
    with pytest.raises(ConfigError, match="api_key"):
        load_config(write(tmp_path, sdk + "lanes: {investigate: {api_key: sk-literal}}\n"))


@pytest.mark.parametrize("value", ["0", "-1"])
def test_investigate_max_usd_per_run_must_be_positive(tmp_path: Path, value: str) -> None:
    with pytest.raises(ConfigError, match="max_usd_per_run"):
        load_config(write(tmp_path, f"lanes: {{investigate: {{max_usd_per_run: {value}}}}}\n"))


def test_investigate_on_routes_are_triage_routes(tmp_path: Path) -> None:
    # A typo used to disable the lane silently.
    with pytest.raises(ConfigError, match="on_routes"):
        load_config(write(tmp_path, "lanes: {investigate: {on_routes: [bgu]}}\n"))
    ok = load_config(write(tmp_path, "lanes: {investigate: {on_routes: [bug, feature]}}\n"))
    assert ok.lanes.investigate.on_routes == ["bug", "feature"]


def test_investigate_route_literals_match_triage() -> None:
    from typing import get_args

    from firstline.config import TriageRoute
    from firstline.lanes.rules import Route

    assert get_args(TriageRoute) == get_args(Route)


def test_example_config_names_the_investigation_note_bar() -> None:
    # Unconfigured, it falls back to the strictest bar without saying so; the example says it.
    raw = EXAMPLE.read_text(encoding="utf-8")
    bars = raw[raw.index("promotion:") : raw.index("ui:")]
    assert "investigation_note: 0.95" in bars


def test_promotion_and_ui_defaults(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JIRA_TOKEN", "j")
    monkeypatch.setenv("SLACK_TOKEN", "s")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "a")
    cfg = load_config(EXAMPLE)
    assert cfg.promotion.bars[ActionKind.INTERNAL_NOTE] == 0.80
    assert cfg.ui.auth_token is None

    partial = load_config(write(tmp_path, "promotion:\n  bars:\n    internal_note: 0.7\n"))
    assert partial.promotion.bars[ActionKind.INTERNAL_NOTE] == 0.7
    assert partial.promotion.bars[ActionKind.SLACK_MESSAGE] == 0.85
    assert partial.promotion.bars[ActionKind.FIELD_SUGGESTION] == 0.90
    assert partial.promotion.bars[ActionKind.DRAFT_PR] == 0.95
    assert load_config(write(tmp_path)).promotion.bars[ActionKind.DRAFT_PR] == 0.95

    for bad in ("0", "1.5", "-0.1"):
        with pytest.raises(ConfigError):
            load_config(write(tmp_path, f"promotion:\n  bars:\n    internal_note: {bad}\n"))
    full = load_config(write(tmp_path, "promotion:\n  bars:\n    internal_note: 1\n"))
    assert full.promotion.bars[ActionKind.INTERNAL_NOTE] == 1.0

    ui = load_config(write(tmp_path, "ui:\n  auth_token: env:FIRSTLINE_UI_TOKEN\n"))
    assert isinstance(ui.ui.auth_token, SecretRef)
    assert ui.ui.auth_token.env_name == "FIRSTLINE_UI_TOKEN"
