"""The local loop's spend meter: exact spend so far, the soft stop and the hard ceiling.

- **Spend so far** is `Pricing.cost` over each call's reported usage, per serving model, plus
  `estimated` entries for calls charged at their worst case (a call abandoned, or failed in a
  way that may have been billed, or answered without a usage report).
- **The soft stop** works as the SDK's budget stop does: before each call after the first,
  stop when spend so far plus the last call's cost would pass `soft_cap` (the next call is
  assumed to cost about what the last one did). Only a call with a usage report (`record`)
  sets the last call's cost; an estimated charge counts in the spend but is not a "last
  call", since it is a worst case rather than what a call cost.
- **The hard ceiling** is a guarantee: no call may start whose worst case could take spend
  past `hard_cap`. The worst case is the call's worst-case input tokens at the dearest input
  rate (a cache miss rewrites the whole prefix at the cache-write rate) plus its `max_tokens`
  at the output rate. `max_tokens_for` gives the most output that fits.
- **Worst-case input tokens** are UTF-8 bytes, which no byte-level tokenizer exceeds: the
  base (the first call's system prompt, tool schemas and first message; for a later call the
  last call's reported input of every kind plus its output) plus the bytes added since.
- **An estimated entry** records its input tokens under whichever input kind is priced
  highest, so the job, pricing the entry with `Pricing.cost`, charges exactly what the hard
  check allowed for. The hard check already counted that worst case, so estimated charges
  cannot pass the ceiling either.

The dearest input rate is the highest of input, cache write and cache read. Every real price
table has cache reads cheapest, which makes it the spec's "higher of input and cache write";
cache read is included so the ceiling holds whatever an operator's pricing override says.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from decimal import Decimal
from typing import Literal

from firstline.llm.converse import ModelUsage
from firstline.llm.pricing import Pricing
from firstline.llm.types import UnknownModelError, Usage
from firstline.ports.agent import ModelSpend

__all__ = [
    "MIN_OUTPUT_TOKENS",
    "TURN_MAX_TOKENS",
    "SpendMeter",
    "worst_case_input",
]

TURN_MAX_TOKENS = 16_000
MIN_OUTPUT_TOKENS = 2_000

_MTOK = Decimal(1_000_000)
_InputKind = Literal["input", "cache_write", "cache_read"]


def worst_case_input(base_tokens: int, added: Iterable[str]) -> int:
    """`base_tokens` plus the UTF-8 bytes of every string in `added`."""
    return base_tokens + sum(len(text.encode("utf-8", "surrogatepass")) for text in added)


class SpendMeter:
    """Spend for one run of `model` (the lane model). Built for an unpriced model, it raises
    `UnknownModelError`."""

    def __init__(
        self, pricing: Pricing, model: str, *, soft_cap: Decimal, hard_cap: Decimal
    ) -> None:
        rates = pricing.rates(model)  # UnknownModelError: the lane model has no price
        self._pricing = pricing
        self._model = model
        self._soft_cap = soft_cap
        self._hard_cap = hard_cap
        kinds: tuple[tuple[_InputKind, Decimal], ...] = (
            ("input", rates.input),
            ("cache_write", rates.cache_write),
            ("cache_read", rates.cache_read),
        )
        # The first of the dearest kinds: input on a tie.
        self._input_kind, self._input_rate = max(kinds, key=lambda kind: kind[1])
        self._output_rate = rates.output
        self._spent = Decimal(0)
        self._last: Decimal | None = None
        # (model, estimated) -> [input, output, cache_read, cache_write], in first-seen order.
        self._totals: dict[tuple[str, bool], list[int]] = {}

    @property
    def spent(self) -> Decimal:
        """Priced spend so far, estimated charges included."""
        return self._spent

    def record(self, usage: Sequence[ModelUsage]) -> None:
        """Add one call's reported usage (one entry per serving model). A serving model with
        no price raises `UnknownModelError` once every entry is recorded: the priced ones
        count in the spend, and the unpriced one's usage is kept in `spend()`."""
        cost = Decimal(0)
        unpriced = False
        for entry in usage:
            self._add(entry.model, entry.usage, estimated=False)
            try:
                cost += self._pricing.cost(entry.model, entry.usage)
            except UnknownModelError:
                unpriced = True
        self._spent += cost
        self._last = cost
        if unpriced:
            raise UnknownModelError("a model that served the call has no price")

    def charge_estimate(self, input_tokens: int, max_tokens: int) -> None:
        """Charge a call at its worst case, as an `estimated` entry of the lane model: its
        input under the dearest input kind, and `max_tokens` of output."""
        usage = Usage(
            input_tokens=input_tokens if self._input_kind == "input" else 0,
            output_tokens=max_tokens,
            cache_read_tokens=input_tokens if self._input_kind == "cache_read" else 0,
            cache_write_tokens=input_tokens if self._input_kind == "cache_write" else 0,
        )
        self._add(self._model, usage, estimated=True)
        self._spent += self._pricing.cost(self._model, usage)

    def soft_stop(self) -> bool:
        """Spend so far plus the last call's cost passes the soft cap. Always False before
        the first call with a usage report."""
        return self._last is not None and self._spent + self._last > self._soft_cap

    def max_tokens_for(self, input_tokens: int) -> int:
        """The most output tokens a call with `input_tokens` of worst-case input may ask for
        without its worst case passing the hard cap, at most TURN_MAX_TOKENS; 0 when that is
        under MIN_OUTPUT_TOKENS."""
        # In millionths of a dollar times a million, so the comparison is exact.
        room = (self._hard_cap - self._spent) * _MTOK - self._input_rate * input_tokens
        if room < 0:
            return 0
        if self._output_rate <= 0:
            out = TURN_MAX_TOKENS
        else:
            out = min(TURN_MAX_TOKENS, int(room // self._output_rate))
        return out if out >= MIN_OUTPUT_TOKENS else 0

    def spend(self) -> list[ModelSpend]:
        """One entry per model with a usage report, plus one estimated entry per model
        charged at its worst case."""
        return [
            ModelSpend(
                model=model,
                input_tokens=inp,
                output_tokens=out,
                cache_read_tokens=cache_read,
                cache_write_tokens=cache_write,
                estimated=estimated,
            )
            for (model, estimated), (inp, out, cache_read, cache_write) in self._totals.items()
        ]

    def _add(self, model: str, usage: Usage, *, estimated: bool) -> None:
        totals = self._totals.setdefault((model, estimated), [0, 0, 0, 0])
        totals[0] += usage.input_tokens
        totals[1] += usage.output_tokens
        totals[2] += usage.cache_read_tokens
        totals[3] += usage.cache_write_tokens
