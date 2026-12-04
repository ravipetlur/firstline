"""`build_code_agent` and the app's per-lane agents: the local loop by default, one instance for
every agent lane; the Claude SDK backend keeps each lane's own Anthropic key."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

import pytest

from firstline.agents.claude_sdk import ClaudeSdkAgent
from firstline.agents.fake import FakeCodeAgent
from firstline.agents.local.agent import LocalAgent
from firstline.app import App, build_app, build_code_agent, sdk_key_ref
from firstline.config import ConfigError, FirstlineConfig
from firstline.connectors.container_fake import FakeTestRunner
from firstline.llm import registry
from firstline.llm.fake import FakeProvider
from firstline.llm.pricing import Pricing

ROOT = Path(__file__).resolve().parents[1]
BASE_URL = "https://llm.example.com/v1"
COMPAT_URL = "https://compat.example.com/v1"
REPOS_YAML = """repos:
  - name: acme-api
    url: {url}
    match: {{keywords: [webhook]}}
    fix:
      github: acme/acme-api
      fork: firstline-bot/acme-api
      image: registry.example.com/acme-api-test:1
      test_command: [pytest, -q]
"""


def _cfg(
    tmp_path: Path,
    *,
    code_agent: dict[str, Any] | None = None,
    llm: dict[str, Any] | None = None,
    investigate: dict[str, Any] | None = None,
    fix: dict[str, Any] | None = None,
) -> FirstlineConfig:
    pack = tmp_path / "pack"
    shutil.copytree(ROOT / "context-packs" / "example-saas", pack)
    repo = tmp_path / "repo"
    repo.mkdir()
    (pack / "repos.yaml").write_text(REPOS_YAML.format(url=repo.as_uri()))
    raw: dict[str, Any] = {
        "llm": llm or {"provider": "anthropic", "model": "claude-opus-5-5"},
        "sources": [],
        "context_pack": str(pack),
        "store_path": str(tmp_path / "f.db"),
        "lanes": {
            "investigate": {"enabled": True, **(investigate or {})},
            "fix": {
                "enabled": True,
                "approvers": ["maya"],
                "github": {"fork_token": "env:FL_TEST_FORK_TOKEN"},
                **(fix or {}),
            },
        },
        "ui": {"users": {"maya": "env:FL_TEST_UI_MAYA"}},
        **({"code_agent": code_agent} if code_agent is not None else {}),
    }
    return FirstlineConfig.model_validate(raw)


def _fake_registry(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, str | None]]:
    """`build_tool_provider` records its arguments and returns a FakeProvider."""
    calls: list[tuple[str, str, str | None]] = []

    def build(name: str, api_key: str, base_url: str | None) -> FakeProvider:
        calls.append((name, api_key, base_url))
        return FakeProvider({})

    monkeypatch.setattr(registry, "build_tool_provider", build)
    return calls


def _build(cfg: FirstlineConfig, **kwargs: Any) -> App:
    return build_app(
        cfg,
        provider=FakeProvider({}),
        sources={},
        redaction_secret=b"k",
        test_runner=FakeTestRunner({}),
        **kwargs,
    )


def _agents(app: App) -> tuple[Any, Any, Any]:
    assert app.investigate is not None
    assert app.fix_spec is not None and app.fix_build is not None
    return app.investigate._agent, app.fix_spec._agent, app.fix_build._agent


def test_build_code_agent_local_and_sdk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _fake_registry(monkeypatch)
    pricing = Pricing.load()

    # local: the provider the code_agent settings resolve to, built by the registry, with the
    # llm block's key and base URL together (the same provider, nothing set in code_agent).
    monkeypatch.setenv("FL_TEST_OAI_KEY", "oai-key")
    openai_llm = {"provider": "openai", "model": "gpt-5.4", "api_key": "env:FL_TEST_OAI_KEY"}
    cfg = _cfg(
        tmp_path / "local",
        llm={**openai_llm, "base_url": BASE_URL},
        investigate={"model": "gpt-5.4"},
        fix={"model": "gpt-5.4"},
    )
    agent = build_code_agent(cfg, pricing, lane="investigate")
    assert isinstance(agent, LocalAgent)
    assert agent.backend == "local" and agent.provider == "fake"
    assert calls == [("openai", "oai-key", BASE_URL)]

    # code_agent's own key and base URL travel together to the registry.
    monkeypatch.setenv("FL_TEST_COMPAT_KEY", "compat-key")
    own = {"api_key": "env:FL_TEST_COMPAT_KEY", "base_url": COMPAT_URL}
    cfg = _cfg(
        tmp_path / "local-own",
        llm={**openai_llm, "base_url": BASE_URL},
        code_agent=own,
        investigate={"model": "gpt-5.4"},
        fix={"model": "gpt-5.4"},
    )
    build_code_agent(cfg, pricing, lane="fix")
    assert calls[-1] == ("openai", "compat-key", COMPAT_URL)
    calls.clear()

    # claude_sdk: the lane's own Anthropic key.
    monkeypatch.setenv("FL_TEST_FIX_KEY", "fix-key")
    sdk_cfg = _cfg(
        tmp_path / "sdk",
        code_agent={"backend": "claude_sdk"},
        fix={"api_key": "env:FL_TEST_FIX_KEY"},
    )
    sdk = build_code_agent(sdk_cfg, pricing, lane="fix")
    assert isinstance(sdk, ClaudeSdkAgent)
    assert sdk._api_key == "fix-key"
    assert sdk_key_ref(sdk_cfg, "fix") == "env:FL_TEST_FIX_KEY"
    assert calls == []  # the SDK backend never builds a tool provider

    # The app: with local, one instance shared by the investigate and fix stages.
    calls.clear()
    monkeypatch.setenv("ANTHROPIC_API_KEY", "main-key")
    app = _build(_cfg(tmp_path / "app-local"))
    try:
        inv, spec, build = _agents(app)
        assert isinstance(inv, LocalAgent)
        assert inv is spec is build
        assert calls == [("anthropic", "main-key", None)]
    finally:
        app.close()
    calls.clear()

    # claude_sdk with equal lane keys: one instance.
    app = _build(_cfg(tmp_path / "app-sdk-one", code_agent={"backend": "claude_sdk"}))
    try:
        inv, spec, build = _agents(app)
        assert isinstance(inv, ClaudeSdkAgent)
        assert inv is spec is build
        assert inv._api_key == "main-key"
    finally:
        app.close()

    # claude_sdk with different lane keys: two instances, each holding its lane's key.
    monkeypatch.setenv("FL_TEST_INV_KEY", "inv-key")
    app = _build(
        _cfg(
            tmp_path / "app-sdk-two",
            code_agent={"backend": "claude_sdk"},
            investigate={"api_key": "env:FL_TEST_INV_KEY"},
            fix={"api_key": "env:FL_TEST_FIX_KEY"},
        )
    )
    try:
        inv, spec, build = _agents(app)
        assert isinstance(inv, ClaudeSdkAgent) and isinstance(spec, ClaudeSdkAgent)
        assert inv is not spec and spec is build
        assert inv._api_key == "inv-key"
        assert spec._api_key == "fix-key"
    finally:
        app.close()
    assert calls == []  # the SDK backend never builds a tool provider


def test_injected_agent_serves_every_lane(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _fake_registry(monkeypatch)
    agent = FakeCodeAgent({})
    app = _build(_cfg(tmp_path), code_agent=agent)
    try:
        inv, spec, build = _agents(app)
        assert inv is agent and spec is agent and build is agent
    finally:
        app.close()
    assert calls == []  # nothing built, no key read


def test_injected_agent_under_the_sdk_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under claude_sdk the injected agent stands in for the investigate lane's, so it serves
    every lane on the same key; a fix lane on its own key still builds its own agent."""
    calls = _fake_registry(monkeypatch)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "main-key")
    agent = FakeCodeAgent({})
    app = _build(_cfg(tmp_path / "equal", code_agent={"backend": "claude_sdk"}), code_agent=agent)
    try:
        inv, spec, build = _agents(app)
        assert inv is agent and spec is agent and build is agent
    finally:
        app.close()

    monkeypatch.setenv("FL_TEST_FIX_KEY", "fix-key")
    cfg = _cfg(
        tmp_path / "own",
        code_agent={"backend": "claude_sdk"},
        fix={"api_key": "env:FL_TEST_FIX_KEY"},
    )
    app = _build(cfg, code_agent=agent)
    try:
        inv, spec, build = _agents(app)
        assert inv is agent
        assert isinstance(spec, ClaudeSdkAgent) and spec is build
        assert spec._api_key == "fix-key"
    finally:
        app.close()
    assert calls == []  # the SDK backend never builds a tool provider


def test_local_backend_needs_its_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_registry(monkeypatch)
    monkeypatch.delenv("FL_TEST_AGENT_KEY", raising=False)
    cfg = _cfg(tmp_path, code_agent={"api_key": "env:FL_TEST_AGENT_KEY"})
    with pytest.raises(ConfigError, match="FL_TEST_AGENT_KEY"):
        _build(cfg)
    assert not (tmp_path / "f.db").exists()  # checked before any database opens


def test_local_backend_missing_extra_is_config_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = registry.import_module

    def without_google(name: str, package: str | None = None) -> Any:
        if name == "firstline.llm.providers.gemini":
            raise ImportError("No module named 'google'", name="google")
        return real(name, package)

    monkeypatch.setenv("GEMINI_API_KEY", "gem-key")
    monkeypatch.setattr(registry, "import_module", without_google)
    cfg = _cfg(
        tmp_path,
        llm={
            "provider": "anthropic",
            "model": "claude-opus-5-5",
            "pricing": {"gemini-test-pro": {"input": 1, "output": 2}},
        },
        code_agent={"provider": "gemini"},
        investigate={"model": "gemini-test-pro"},
        fix={"model": "gemini-test-pro"},
    )
    with pytest.raises(ConfigError, match=r"firstline\[gemini\]"):
        _build(cfg)
    assert not (tmp_path / "f.db").exists()
