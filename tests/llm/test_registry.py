"""`build_tool_provider`: the local agent loop's provider, loaded lazily like `build_provider`."""

from __future__ import annotations

import pytest

from firstline.config import ConfigError
from firstline.llm import registry

VENDOR = {"anthropic": "anthropic", "openai": "openai", "gemini": "google"}


@pytest.mark.parametrize("name", ["anthropic", "openai", "gemini"])
@pytest.mark.parametrize("missing", ["vendor", "module"])
def test_missing_provider_extra_is_config_error(
    monkeypatch: pytest.MonkeyPatch, name: str, missing: str
) -> None:
    gone = VENDOR[name] if missing == "vendor" else f"firstline.llm.providers.{name}"

    def boom(module: str) -> None:
        raise ImportError(module, name=gone)

    monkeypatch.setattr(registry.importlib, "import_module", boom)
    with pytest.raises(
        ConfigError, match=rf"provider '{name}' needs: uv add 'firstline\[{name}\]'"
    ):
        registry.build_tool_provider(name, "test-key", None)


def test_unrelated_import_error_reraises(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(module: str) -> None:
        raise ImportError("broken", name="some_other_dep")

    monkeypatch.setattr(registry.importlib, "import_module", boom)
    with pytest.raises(ImportError) as found:
        registry.build_tool_provider("openai", "test-key", None)
    assert not isinstance(found.value, ConfigError)


@pytest.mark.parametrize("name", ["anthropic", "openai", "gemini"])
def test_builds_each_tool_provider(name: str) -> None:
    provider = registry.build_tool_provider(name, "test-key", None)
    assert provider.name == name
    assert callable(provider.converse) and callable(provider.model_available)


def test_base_url_reaches_openai_only() -> None:
    from firstline.llm.providers.openai import OpenAIProvider

    provider = registry.build_tool_provider("openai", "test-key", "https://llm.example.com/v1")
    assert isinstance(provider, OpenAIProvider)
    assert provider._compat is True  # an OpenAI-compatible server
    with pytest.raises(ConfigError, match="base_url"):
        registry.build_tool_provider("gemini", "test-key", "https://llm.example.com/v1")


def test_unknown_tool_provider_is_config_error() -> None:
    with pytest.raises(ConfigError, match="unknown code_agent provider 'mistral'"):
        registry.build_tool_provider("mistral", "test-key", None)
