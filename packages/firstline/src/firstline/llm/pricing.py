"""Model price table: packaged defaults plus config overrides. Unknown model fails closed."""

from __future__ import annotations

import tomllib
from decimal import Decimal
from importlib import resources

from firstline.config import ModelPrice
from firstline.llm.types import UnknownModelError, Usage

Rates = ModelPrice
_MTOK = Decimal(1_000_000)


class Pricing:
    def __init__(self, table: dict[str, ModelPrice]) -> None:
        self._table = table

    @classmethod
    def load(cls, overrides: dict[str, ModelPrice] | None = None) -> Pricing:
        text = resources.files("firstline.llm").joinpath("pricing.toml").read_text("utf-8")
        data = tomllib.loads(text)
        table = {
            model: ModelPrice(**{k: Decimal(v) for k, v in rates.items()})
            for model, rates in data["models"].items()
        }
        table.update(overrides or {})
        return cls(table)

    def rates(self, model: str) -> Rates:
        try:
            return self._table[model]
        except KeyError:
            raise UnknownModelError(
                f"no price for model {model!r}; add it under llm.pricing in the config"
            ) from None

    def cost(self, model: str, usage: Usage) -> Decimal:
        r = self.rates(model)
        total = (
            r.input * usage.input_tokens
            + r.output * usage.output_tokens
            + r.cache_read * usage.cache_read_tokens
            + r.cache_write * usage.cache_write_tokens
        )
        return total / _MTOK
