from decimal import Decimal

import pytest

from firstline.config import ConfigError, LLMConfig, ModelPrice
from firstline.llm import registry
from firstline.llm.pricing import Pricing
from firstline.llm.types import UnknownModelError, Usage


def test_default_model_priced() -> None:
    rates = Pricing.load().rates("claude-opus-5-5")
    assert rates.input == Decimal("4.00") and rates.output == Decimal("20.00")
    assert rates.cache_read == Decimal("0.20") and rates.cache_write == Decimal("5.00")
    assert Pricing.load().rates("gpt-5.4").output == Decimal("15.00")


def test_unknown_model_fails_closed() -> None:
    with pytest.raises(UnknownModelError):
        Pricing.load().cost("mystery-1", Usage(1, 1))
    with pytest.raises(UnknownModelError):
        Pricing.load().rates("gemini-9")


def test_config_override_prices_unknown_model() -> None:
    p = Pricing.load({"gemini-x": ModelPrice(input=Decimal("1"), output=Decimal("2"))})
    assert p.cost("gemini-x", Usage(1_000_000, 500_000)) == Decimal("2")


def test_config_override_wins_over_file() -> None:
    p = Pricing.load({"claude-opus-5-5": ModelPrice(input=Decimal("1"), output=Decimal("1"))})
    assert p.rates("claude-opus-5-5").input == Decimal("1")


def test_cost_math() -> None:
    p = Pricing.load()
    assert p.cost("claude-opus-5-5", Usage(1_000_000, 1_000_000)) == Decimal("24.00")
    u = Usage(0, 0, cache_read_tokens=1_000_000, cache_write_tokens=1_000_000)
    assert p.cost("claude-opus-5-5", u) == Decimal("5.20")


def test_registry_missing_extra_message(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(name: str) -> None:
        raise ImportError(name, name="openai")

    monkeypatch.setattr(registry.importlib, "import_module", boom)
    with pytest.raises(ConfigError, match=r"provider 'openai' needs: uv add 'firstline\[openai\]'"):
        registry.build_provider(LLMConfig(provider="openai"))


def test_registry_unrelated_import_error_reraises(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(name: str) -> None:
        raise ImportError("broken", name="some_other_dep")

    monkeypatch.setattr(registry.importlib, "import_module", boom)
    with pytest.raises(ImportError) as ei:
        registry.build_provider(LLMConfig(provider="openai"))
    assert not isinstance(ei.value, ConfigError)


def test_registry_missing_api_key_is_config_error() -> None:
    cfg = LLMConfig(provider="openai")
    cfg.api_key = None
    with pytest.raises(ConfigError):
        registry.build_provider(cfg)


def test_negative_price_rejected() -> None:
    with pytest.raises(ValueError):
        ModelPrice(input=Decimal("-1"), output=Decimal("1"))
