"""The `code_agent` block: one backend for every agent lane, `local` by default, and where the
local backend's provider, key and base URL come from."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from firstline.config import (
    CodeAgentConfig,
    ConfigError,
    FirstlineConfig,
    code_agent_base_url,
    code_agent_key_ref,
    code_agent_provider,
    load_config,
)

EXAMPLE = Path(__file__).resolve().parents[1] / "firstline.example.yaml"
BASE_URL = "https://llm.example.com/v1"
COMPAT_URL = "https://compat.example.com/v1"


def _raw(**over: Any) -> dict[str, Any]:
    return {"sources": [], "context_pack": "pack", **over}


def _cfg(**over: Any) -> FirstlineConfig:
    return FirstlineConfig.model_validate(_raw(**over))


def _load(tmp_path: Path, **over: Any) -> FirstlineConfig:
    """Through `load_config`, so a failure is the ConfigError an operator sees."""
    import yaml

    path = tmp_path / "c.yaml"
    path.write_text(yaml.safe_dump(_raw(**over)))
    return load_config(path)


def _fix_on(**fix: Any) -> dict[str, Any]:
    """`lanes` and `ui` with investigate and fix both enabled (fix's prerequisites met)."""
    return {
        "lanes": {
            "investigate": {"enabled": True, "model": "gpt-5.4"},
            "fix": {
                "enabled": True,
                "approvers": ["maya"],
                "github": {"fork_token": "env:FL_TEST_FORK"},
                **fix,
            },
        },
        "ui": {"users": {"maya": "env:FL_TEST_MAYA"}},
    }


def test_code_agent_defaults_local() -> None:
    cfg = _cfg()
    assert cfg.code_agent == CodeAgentConfig()
    assert cfg.code_agent.backend == "local"
    assert cfg.code_agent.provider is None
    assert cfg.code_agent.api_key is None
    assert cfg.code_agent.base_url is None
    # The example config sets no backend: it runs the local loop.
    assert load_config(EXAMPLE).code_agent.backend == "local"
    assert _cfg(code_agent={"backend": "claude_sdk"}).code_agent.backend == "claude_sdk"


def test_example_code_agent_block_loads(tmp_path: Path) -> None:
    """Uncommenting the example's `code_agent:` block gives a valid local backend."""
    lines = EXAMPLE.read_text(encoding="utf-8").splitlines()
    start = lines.index("# code_agent:")
    block: list[str] = []
    for line in lines[start:]:
        if not line.startswith("#"):
            break
        block.append(line[2:])
    assert block[1].strip().startswith("backend: local")
    path = tmp_path / "firstline.yaml"
    path.write_text("\n".join([*lines[:start], *block, *lines[start + len(block) :]]) + "\n")
    cfg = load_config(path)
    assert "code_agent" in cfg.model_fields_set
    assert cfg.code_agent == CodeAgentConfig(backend="local")


def test_code_agent_backend_is_one_of_two(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="code_agent.backend"):
        _load(tmp_path, code_agent={"backend": "openai"})
    with pytest.raises(ConfigError, match="code_agent.provider"):
        _load(tmp_path, code_agent={"provider": "mistral"})


@pytest.mark.parametrize(
    ("field", "value"),
    [("provider", "openai"), ("api_key", "env:FL_TEST_AGENT_KEY"), ("base_url", BASE_URL)],
)
def test_claude_sdk_refuses_local_fields(tmp_path: Path, field: str, value: str) -> None:
    with pytest.raises(ConfigError, match=rf"code_agent\.{field} .*code_agent\.backend local"):
        _load(tmp_path, code_agent={"backend": "claude_sdk", field: value})
    # The same field is fine on the local backend (openai, with the key and base URL together).
    local = {"provider": "openai", "api_key": "env:FL_TEST_AGENT_KEY", "base_url": BASE_URL}
    _load(tmp_path, code_agent={"backend": "local", **local})


def test_claude_sdk_keeps_the_lane_keys(tmp_path: Path) -> None:
    cfg = _load(
        tmp_path,
        code_agent={"backend": "claude_sdk"},
        **_fix_on(api_key="env:FL_TEST_FIX_KEY"),
    )
    assert cfg.lanes.fix.api_key == "env:FL_TEST_FIX_KEY"


@pytest.mark.parametrize("lane", ["investigate", "fix"])
def test_local_refuses_lane_api_keys_with_move_hint(tmp_path: Path, lane: str) -> None:
    # Refused whether or not the lane is enabled: the key would silently go unused.
    with pytest.raises(ConfigError) as err:
        _load(tmp_path, lanes={lane: {"api_key": "env:FL_TEST_LANE_KEY"}})
    message = str(err.value)
    assert f"lanes.{lane}.api_key" in message
    assert "move it to code_agent.api_key" in message
    assert "code_agent.backend: claude_sdk" in message
    assert "FL_TEST_LANE_KEY" not in message  # the setting is named, not its value
    assert "code_agent.provider: anthropic" not in message  # already anthropic


@pytest.mark.parametrize("lane", ["investigate", "fix"])
def test_move_hint_keeps_an_anthropic_key_on_anthropic(tmp_path: Path, lane: str) -> None:
    """With another provider, moving the lane's Anthropic key to code_agent.api_key alone would
    send it to that vendor: the hint names code_agent.provider: anthropic with it."""
    openai_llm = {"provider": "openai", "model": "gpt-5.4", "base_url": BASE_URL}
    with pytest.raises(ConfigError) as err:
        _load(tmp_path, llm=openai_llm, lanes={lane: {"api_key": "env:FL_TEST_LANE_KEY"}})
    message = str(err.value)
    assert (
        f"lanes.{lane}.api_key is the claude_sdk backend's Anthropic key: move it to"
        " code_agent.api_key with code_agent.provider: anthropic, or set"
        " code_agent.backend: claude_sdk"
    ) in message
    assert "FL_TEST_LANE_KEY" not in message
    # Following the hint: the key goes to Anthropic's own API, never to llm.base_url.
    cfg = _load(
        tmp_path,
        llm=openai_llm,
        code_agent={"provider": "anthropic", "api_key": "env:FL_TEST_LANE_KEY"},
        lanes={lane: {"enabled": lane == "investigate"}},
    )
    assert code_agent_provider(cfg) == "anthropic"
    assert code_agent_key_ref(cfg) == "env:FL_TEST_LANE_KEY"
    assert code_agent_base_url(cfg) is None


def test_non_anthropic_needs_explicit_lane_models(tmp_path: Path) -> None:
    openai_llm = {"provider": "openai", "model": "gpt-5.4"}
    # An enabled investigate lane on the default (Claude) model: refused, and the message
    # names the way to keep Claude.
    with pytest.raises(ConfigError) as err:
        _load(tmp_path, llm=openai_llm, lanes={"investigate": {"enabled": True}})
    assert (
        "lanes.investigate.model must be set for code_agent provider openai (the default is a"
        " Claude model; to keep Claude, set code_agent.provider: anthropic)"
    ) in str(err.value)
    # Explicit is what counts, even when it names the default.
    for model in ("gpt-5.4", "claude-opus-5-5"):
        _load(tmp_path, llm=openai_llm, lanes={"investigate": {"enabled": True, "model": model}})
    # A disabled lane needs nothing.
    _load(tmp_path, llm=openai_llm, lanes={"investigate": {"enabled": False}})
    # The fix lane, enabled, is held to the same rule.
    lanes = _fix_on()
    with pytest.raises(ConfigError, match=r"lanes\.fix\.model must be set"):
        _load(tmp_path, llm=openai_llm, **lanes)
    _load(tmp_path, llm=openai_llm, **_fix_on(model="gpt-5.4"))
    # It is the code agent's provider that counts, not the llm block's.
    with pytest.raises(ConfigError, match=r"lanes\.investigate\.model must be set"):
        _load(
            tmp_path,
            code_agent={"provider": "gemini"},
            lanes={"investigate": {"enabled": True}},
        )
    _load(
        tmp_path,
        llm=openai_llm,
        code_agent={"provider": "anthropic"},
        lanes={"investigate": {"enabled": True}},
    )
    # Anthropic needs no explicit model, and neither does the SDK backend.
    _load(tmp_path, lanes={"investigate": {"enabled": True}})
    _load(
        tmp_path,
        llm=openai_llm,
        code_agent={"backend": "claude_sdk"},
        lanes={"investigate": {"enabled": True}},
    )


def test_base_url_needs_openai(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match=r"code_agent\.base_url .*openai"):
        _load(tmp_path, code_agent={"base_url": BASE_URL})  # llm.provider anthropic
    with pytest.raises(ConfigError, match=r"code_agent\.base_url .*openai"):
        _load(tmp_path, code_agent={"provider": "gemini", "base_url": BASE_URL})
    both = {"api_key": "env:FL_TEST_AGENT_KEY", "base_url": BASE_URL}
    _load(tmp_path, code_agent={"provider": "openai", **both})
    _load(tmp_path, llm={"provider": "openai", "model": "gpt-5.4"}, code_agent=both)


@pytest.mark.parametrize(
    ("llm", "code_agent", "provider", "key", "base_url"),
    [
        ({}, {}, "anthropic", "env:ANTHROPIC_API_KEY", None),
        ({"api_key": "env:MAIN"}, {}, "anthropic", "env:MAIN", None),
        ({"api_key": "env:MAIN"}, {"api_key": "env:AGENT"}, "anthropic", "env:AGENT", None),
        # Another provider than the llm block's: its own default env var, never llm.api_key.
        ({"api_key": "env:MAIN"}, {"provider": "openai"}, "openai", "env:OPENAI_API_KEY", None),
        ({}, {"provider": "gemini", "api_key": "env:G"}, "gemini", "env:G", None),
        ({"provider": "gemini"}, {}, "gemini", "env:GEMINI_API_KEY", None),
        # The llm block's base_url follows its key to the same provider.
        (
            {"provider": "openai", "api_key": "env:OAI", "base_url": BASE_URL},
            {},
            "openai",
            "env:OAI",
            BASE_URL,
        ),
        (
            {"provider": "openai", "api_key": "env:OAI", "base_url": BASE_URL},
            {"provider": "openai"},
            "openai",
            "env:OAI",
            BASE_URL,
        ),
        # code_agent sets both: its own pair.
        (
            {"provider": "openai", "api_key": "env:OAI", "base_url": BASE_URL},
            {"api_key": "env:COMPAT", "base_url": COMPAT_URL},
            "openai",
            "env:COMPAT",
            COMPAT_URL,
        ),
        (
            {},
            {"provider": "openai", "api_key": "env:K", "base_url": COMPAT_URL},
            "openai",
            "env:K",
            COMPAT_URL,
        ),
        # Only base_url, the llm block's own server for the same provider: its key with it.
        (
            {"provider": "openai", "api_key": "env:OAI", "base_url": BASE_URL},
            {"base_url": BASE_URL},
            "openai",
            "env:OAI",
            BASE_URL,
        ),
        # Only api_key: the vendor's own API when the llm block sets no base URL for it.
        (
            {"provider": "openai", "api_key": "env:OAI"},
            {"api_key": "env:AGENT"},
            "openai",
            "env:AGENT",
            None,
        ),
        (
            {"provider": "openai", "api_key": "env:OAI", "base_url": BASE_URL},
            {"provider": "anthropic", "api_key": "env:ANTH"},
            "anthropic",
            "env:ANTH",
            None,
        ),
        (
            {"provider": "openai", "api_key": "env:OAI", "base_url": BASE_URL},
            {"provider": "anthropic"},
            "anthropic",
            "env:ANTHROPIC_API_KEY",
            None,
        ),
    ],
)
def test_key_and_base_url_resolution(
    llm: dict[str, Any],
    code_agent: dict[str, Any],
    provider: str,
    key: str,
    base_url: str | None,
) -> None:
    cfg = _cfg(llm={"model": "m", **llm}, code_agent=code_agent)
    assert code_agent_provider(cfg) == provider
    assert code_agent_key_ref(cfg) == key
    assert code_agent_base_url(cfg) == base_url


@pytest.mark.parametrize(
    ("llm", "code_agent", "needle"),
    [
        # Only base_url, with the llm key set for another server: that key must not go there.
        (
            {"provider": "openai", "api_key": "env:FL_TEST_COMPAT_X_KEY", "base_url": BASE_URL},
            {"base_url": COMPAT_URL},
            "code_agent.base_url needs code_agent.api_key too",
        ),
        # Only base_url, with no llm base URL: neither llm.api_key nor the env-var default
        # (both for OpenAI itself) goes to another server.
        ({"provider": "openai"}, {"base_url": COMPAT_URL}, "needs code_agent.api_key too"),
        (
            {"api_key": "env:FL_TEST_MAIN"},
            {"provider": "openai", "base_url": COMPAT_URL},
            "needs code_agent.api_key too",
        ),
        # Only api_key, with llm.base_url set for the same provider: which endpoint is it for?
        (
            {"provider": "openai", "api_key": "env:FL_TEST_COMPAT_X_KEY", "base_url": BASE_URL},
            {"api_key": "env:FL_TEST_REAL_OPENAI"},
            "code_agent.api_key needs code_agent.base_url too",
        ),
    ],
)
def test_key_and_base_url_travel_together(
    tmp_path: Path, llm: dict[str, Any], code_agent: dict[str, Any], needle: str
) -> None:
    with pytest.raises(ConfigError) as err:
        _load(tmp_path, llm={"model": "gpt-5.4", **llm}, code_agent=code_agent)
    message = str(err.value)
    assert needle in message
    assert "FL_TEST_" not in message  # settings are named, never a key's reference
    assert COMPAT_URL not in message and BASE_URL not in message
