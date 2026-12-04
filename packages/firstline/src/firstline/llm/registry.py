"""Provider lookup. Vendor modules load lazily so a missing extra is a clear ConfigError."""

from __future__ import annotations

import importlib
from importlib import metadata
from types import ModuleType
from typing import Any

from firstline.config import ConfigError, LLMConfig
from firstline.llm.converse import ToolProvider
from firstline.llm.types import Provider

ENTRY_POINT_GROUP = "firstline.llm_providers"

_VENDOR_SDKS = {"anthropic", "openai", "google"}

_BUILTIN = {
    "anthropic": "AnthropicProvider",
    "openai": "OpenAIProvider",
    "gemini": "GeminiProvider",
}


def build_provider(cfg: LLMConfig) -> Provider:
    name = cfg.provider
    if name not in _BUILTIN:
        return _from_entry_point(name, cfg)
    if cfg.api_key is None:
        raise ConfigError("llm.api_key is not set")
    cls = getattr(_builtin_module(name), _BUILTIN[name])
    kwargs: dict[str, Any] = {"api_key": cfg.api_key.resolve(f"llm provider {name}")}
    if name == "openai" and cfg.base_url is not None:
        kwargs["base_url"] = str(cfg.base_url)
    return cls(**kwargs)


def build_tool_provider(name: str, api_key: str, base_url: str | None) -> ToolProvider:
    """The local agent loop's provider (a built-in one: the loop needs `converse`).

    `api_key` is the resolved key; `base_url` (an OpenAI-compatible server) is for openai only.
    """
    if name not in _BUILTIN:
        raise ConfigError(f"unknown code_agent provider '{name}'")
    if base_url is not None and name != "openai":
        raise ConfigError("base_url is only supported for provider 'openai'")
    cls = getattr(_builtin_module(name), _BUILTIN[name])
    kwargs: dict[str, Any] = {"api_key": api_key}
    if base_url is not None:
        kwargs["base_url"] = base_url
    return cls(**kwargs)


def _builtin_module(name: str) -> ModuleType:
    """The built-in adapter's module; a missing vendor SDK names the extra to install."""
    module_name = f"firstline.llm.providers.{name}"
    try:
        return importlib.import_module(module_name)
    except ImportError as exc:
        missing = exc.name or ""
        if missing == module_name or missing.split(".")[0] in _VENDOR_SDKS:
            raise ConfigError(f"provider '{name}' needs: uv add 'firstline[{name}]'") from exc
        raise


def _from_entry_point(name: str, cfg: LLMConfig) -> Provider:
    for ep in metadata.entry_points(group=ENTRY_POINT_GROUP):
        if ep.name == name:
            if cfg.api_key is None:
                raise ConfigError("llm.api_key is not set")
            return ep.load()(api_key=cfg.api_key.resolve(f"llm provider {name}"))
    raise ConfigError(f"unknown llm provider '{name}'")
