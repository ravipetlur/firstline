"""build_app wiring: intake lookback and backfill."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest

from firstline.app import build_app, resolve_paths
from firstline.case import Case
from firstline.clock import utcnow
from firstline.config import load_config
from firstline.connectors.fake import FakeTicketSource
from firstline.llm.fake import FakeProvider

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "firstline.example.yaml"


def _app(tmp_path: Path, *, backfill: bool = False):  # type: ignore[no-untyped-def]
    cfg = resolve_paths(load_config(EXAMPLE), EXAMPLE.parent)
    cfg = cfg.model_copy(update={"store_path": tmp_path / "f.db", "notify": []})
    now = utcnow()
    source = FakeTicketSource(
        [
            Case(
                source="fake",
                key="OLD-1",
                title="t",
                body="b",
                status="open",
                updated=now - timedelta(days=3),
            ),
            Case(
                source="fake",
                key="NEW-1",
                title="t",
                body="b",
                status="open",
                updated=now - timedelta(hours=1),
            ),
        ]
    )
    return build_app(
        cfg,
        provider=FakeProvider({}),
        sources={"fake": (source, source)},
        redaction_secret=b"k",
        backfill=backfill,
    )


def test_first_poll_uses_configured_lookback(tmp_path: Path) -> None:
    app = _app(tmp_path)
    try:
        assert sum(i.poll_once() for i in app.intake) == 1
        keys = [r["key"] for r in app.conn.execute("SELECT key FROM jobs")]
        assert keys == ["NEW-1"]
    finally:
        app.close()


def test_backfill_polls_all_history(tmp_path: Path) -> None:
    app = _app(tmp_path, backfill=True)
    try:
        assert sum(i.poll_once() for i in app.intake) == 2
    finally:
        app.close()


def test_unparsable_model_text_never_reaches_db_or_logs(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    import logging

    leak = "jane.doe@acme.example"
    for name in ("firstline", "firstline.engine.worker", "firstline.actions.writeback"):
        monkeypatch.setattr(logging.getLogger(name), "disabled", False)
    script = tmp_path / "script.yaml"
    script.write_text(
        "- prompt: triage\n  case: SUP-9\n  response:\n"
        "    parsed: {route: support, priority: p3, labels: [sso], confidence: 0.9,"
        " rationale: ok}\n"
        "- prompt: assist\n  case: SUP-9\n  response:\n"
        f'    text: "Sure! Write to {leak}, cc {leak}."\n'
    )
    cfg = resolve_paths(load_config(EXAMPLE), EXAMPLE.parent)
    cfg = cfg.model_copy(update={"store_path": tmp_path / "f.db", "notify": []})
    source = FakeTicketSource(
        [
            Case(
                source="fake",
                key="SUP-9",
                title="SSO",
                body="SAML login fails",
                status="open",
                updated=utcnow(),
            )
        ]
    )
    app = build_app(
        cfg,
        provider=FakeProvider.from_yaml(script),
        sources={"fake": (source, source)},
        redaction_secret=b"k",
    )
    try:
        with caplog.at_level(logging.DEBUG):
            app.run_until_idle()
        tables = [
            r["name"] for r in app.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        ]
        assert {"runs", "jobs", "outbox", "audit", "ledger"} <= set(tables)
        dump = "\n".join(
            str(tuple(row))
            for t in tables
            for row in app.conn.execute(f"SELECT * FROM {t}")  # noqa: S608
        )
        lanes = [r["lane"] for r in app.conn.execute("SELECT lane FROM runs")]
    finally:
        app.close()
    assert "assist" in lanes  # the invalid output really went through the assist lane
    assert leak not in dump
    assert "Sure!" not in dump
    for record in caplog.records:
        assert leak not in record.getMessage()
        assert record.exc_info is None


def _investigate_cfg(  # type: ignore[no-untyped-def]
    tmp_path: Path, *, enabled: bool, repo_url: str | None = None, backend: str | None = None
):
    import shutil

    from firstline.config import CodeAgentConfig

    pack = tmp_path / "pack"
    shutil.copytree(ROOT / "context-packs" / "example-saas", pack)
    if repo_url is not None:
        (pack / "repos.yaml").write_text(
            f"repos:\n  - name: acme-api\n    url: {repo_url}\n    match: {{keywords: [webhook]}}\n"
        )
    cfg = resolve_paths(load_config(EXAMPLE), EXAMPLE.parent)
    inv = cfg.lanes.investigate.model_copy(update={"enabled": enabled})
    agent = CodeAgentConfig.model_validate({"backend": backend}) if backend else cfg.code_agent
    return cfg.model_copy(
        update={
            "store_path": tmp_path / "f.db",
            "notify": [],
            "context_pack": pack,
            "lanes": cfg.lanes.model_copy(update={"investigate": inv}),
            "code_agent": agent,
        }
    )


def test_app_builds_investigate_only_when_enabled(tmp_path: Path) -> None:
    from firstline.agents.fake import FakeCodeAgent

    src = tmp_path / "repo"
    src.mkdir()
    (tmp_path / "off").mkdir()
    (tmp_path / "on").mkdir()
    off = build_app(
        _investigate_cfg(tmp_path / "off", enabled=False),
        provider=FakeProvider({}),
        sources={},
        redaction_secret=b"k",
    )
    try:
        assert off.investigate is None
    finally:
        off.close()
    on = build_app(
        _investigate_cfg(tmp_path / "on", enabled=True, repo_url=src.as_uri()),
        provider=FakeProvider({}),
        sources={},
        redaction_secret=b"k",
        code_agent=FakeCodeAgent({}),
    )
    try:
        assert on.investigate is not None
    finally:
        on.close()


@pytest.mark.parametrize("config_switch", [True, False])
def test_app_investigate_honours_the_config_kill_switch(
    tmp_path: Path, config_switch: bool
) -> None:
    from firstline.agents.fake import FakeCodeAgent

    cfg = _investigate_cfg(tmp_path, enabled=True)
    cfg = cfg.model_copy(
        update={"safety": cfg.safety.model_copy(update={"kill_switch": config_switch})}
    )
    app = build_app(
        cfg,
        provider=FakeProvider({}),
        sources={},
        redaction_secret=b"k",
        code_agent=FakeCodeAgent({}),
    )
    try:
        assert app.investigate is not None
        assert app.investigate.kill_switch_on() is config_switch
        app.settings.set_kill_switch(True, actor="test")
        assert app.investigate.kill_switch_on() is True  # either switch stops it
    finally:
        app.close()


@pytest.mark.parametrize("notify", [True, False])
def test_app_investigate_knows_whether_slack_can_carry_a_finding(
    tmp_path: Path, notify: bool
) -> None:
    from firstline.agents.fake import FakeCodeAgent
    from firstline.config import SecretRef, SlackConfig
    from firstline.connectors.fake import FakeNotifier

    cfg = _investigate_cfg(tmp_path, enabled=True)
    if notify:
        slack = SlackConfig(token=SecretRef("env:SLACK_TOKEN"), channel="#eng")
        cfg = cfg.model_copy(update={"notify": [slack]})
    app = build_app(
        cfg,
        provider=FakeProvider({}),
        sources={},
        notifier=FakeNotifier(),
        redaction_secret=b"k",
        code_agent=FakeCodeAgent({}),
    )
    try:
        assert app.investigate is not None
        assert app.investigate.has_visible_output("github") is notify
        assert app.investigate.has_visible_output("jira") is True
    finally:
        app.close()


def test_app_investigate_remote_repo_needs_no_mirror_to_build(tmp_path: Path) -> None:
    """The code reader reads local mirrors: a remote URL is fine, and an unsynced mirror only
    shows up as a per-repo skip when a run selects the repo."""
    from firstline.agents.fake import FakeCodeAgent

    app = build_app(
        _investigate_cfg(tmp_path, enabled=True),  # example pack: a fictional https remote
        provider=FakeProvider({}),
        sources={},
        redaction_secret=b"k",
        code_agent=FakeCodeAgent({}),
    )
    try:
        assert app.investigate is not None
    finally:
        app.close()


def test_app_investigate_invalid_catalog_is_a_config_error(tmp_path: Path) -> None:
    from firstline.agents.fake import FakeCodeAgent
    from firstline.config import ConfigError

    with pytest.raises(ConfigError, match="invalid repo catalog"):
        build_app(
            _investigate_cfg(tmp_path, enabled=True, repo_url="../repos/acme-api"),
            provider=FakeProvider({}),
            sources={},
            redaction_secret=b"k",
            code_agent=FakeCodeAgent({}),
        )
    assert not (tmp_path / "f.db").exists()  # checked before any database opens


def test_app_investigate_needs_a_key_when_no_agent_injected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from firstline.config import ConfigError

    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    src = tmp_path / "repo"
    src.mkdir()
    with pytest.raises(ConfigError, match="ANTHROPIC_API_KEY"):
        build_app(
            _investigate_cfg(tmp_path, enabled=True, repo_url=src.as_uri(), backend="claude_sdk"),
            provider=FakeProvider({}),
            sources={},
            redaction_secret=b"k",
        )


@pytest.mark.parametrize(
    ("provider", "llm_key", "inv_key", "expected"),
    [
        ("anthropic", None, None, "env:ANTHROPIC_API_KEY"),
        ("anthropic", "env:MAIN_KEY", None, "env:MAIN_KEY"),
        ("openai", None, None, "env:ANTHROPIC_API_KEY"),
        ("anthropic", "env:MAIN_KEY", "env:INVESTIGATE_KEY", "env:INVESTIGATE_KEY"),
        ("openai", None, "env:INVESTIGATE_KEY", "env:INVESTIGATE_KEY"),
    ],
)
def test_sdk_key_ref_prefers_the_investigate_lane_key(
    provider: str, llm_key: str | None, inv_key: str | None, expected: str
) -> None:
    from firstline.app import sdk_key_ref
    from firstline.config import FirstlineConfig

    raw: dict[str, object] = {
        "llm": {"provider": provider, **({"api_key": llm_key} if llm_key else {})},
        "sources": [],
        "context_pack": "pack",
        "lanes": {"investigate": {"api_key": inv_key} if inv_key else {}},
        "code_agent": {"backend": "claude_sdk"},
    }
    assert sdk_key_ref(FirstlineConfig.model_validate(raw), "investigate") == expected
