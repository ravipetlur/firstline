"""The single door for model calls: reserve budget, call, settle (or release)."""

from __future__ import annotations

from decimal import Decimal

from firstline.llm.ledger import Ledger
from firstline.llm.pricing import Pricing
from firstline.llm.types import (
    LLMOutputInvalid,
    LLMRefusal,
    LLMRequest,
    LLMResponse,
    Provider,
    Usage,
)

_MTOK = Decimal(1_000_000)


class LLMGateway:
    def __init__(self, provider: Provider, ledger: Ledger, pricing: Pricing) -> None:
        self._provider = provider
        self._ledger = ledger
        self._pricing = pricing

    def estimate(self, req: LLMRequest) -> Decimal:
        rates = self._pricing.rates(req.model)  # raises UnknownModelError before any spend
        tokens_in = self._provider.count_tokens(req)
        return (rates.input * tokens_in + rates.output * req.max_tokens) / _MTOK

    def complete(self, req: LLMRequest, *, run_id: str, essential: bool) -> LLMResponse:
        try:
            return self._attempt(req, run_id, essential)
        except LLMOutputInvalid:
            return self._attempt(req, run_id, essential)  # one retry, own reservation

    def _attempt(self, req: LLMRequest, run_id: str, essential: bool) -> LLMResponse:
        est = self.estimate(req)
        rid = self._ledger.reserve(run_id, est, essential=essential)
        try:
            resp = self._provider.complete(req)
        except (LLMOutputInvalid, LLMRefusal) as exc:
            try:
                if exc.usage is not None:
                    self._settle(rid, req, exc.usage)
                else:
                    self._ledger.release(rid)
            except BaseException:
                self._release_quietly(rid)
                raise
            raise
        except BaseException:
            self._release_quietly(rid)
            raise
        try:
            # No usage reported: charge the reservation's estimate rather than $0.
            self._settle(rid, req, resp.usage, actual=est if resp.usage_missing else None)
        except BaseException:
            self._release_quietly(rid)
            raise
        return resp

    def _release_quietly(self, rid: int) -> None:
        """Best-effort release; never masks the original error (release_stale is the backstop)."""
        try:
            self._ledger.release(rid)
        except Exception:
            pass

    def _settle(
        self, rid: int, req: LLMRequest, usage: Usage, *, actual: Decimal | None = None
    ) -> None:
        self._ledger.settle(
            rid,
            self._pricing.cost(req.model, usage) if actual is None else actual,
            model=req.model,
            prompt_tag=req.prompt_tag,
            prompt_sha=req.prompt_sha,
            usage=usage,
        )
