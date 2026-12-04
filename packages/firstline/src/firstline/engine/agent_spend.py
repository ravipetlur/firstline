"""Ledger settlement for one agent run, shared by the investigate and fix stages.

One rule for every terminal. A run that reports its exact spend (`spend_complete`) settles at
pricing.toml applied to that spend, zero included. A model without a price, in any run,
settles at the full reservation, or at the SDK's own cost when it reported a higher one.
Otherwise: pricing.toml applied to the SDK's per-model usage when it reported
any; else the SDK's own total cost when it reported one; else (no usage report at all, or the
agent raised) the full reservation. Spend over the reservation is recorded as is (never
capped), audited as `budget.overrun` and raised as a run-scope `budget.alert`.

Also shared by the agent stages: what a job does when its provider was unavailable and nothing
was billed (`provider_unavailable`): defer, with a warning, and for investigate and fix_spec
only up to PROVIDER_DEFERRAL_LIMIT times in a row.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from firstline.clock import utcnow
from firstline.connectors.base import RetryableError
from firstline.llm.ledger import Ledger
from firstline.llm.pricing import Pricing
from firstline.llm.types import UnknownModelError, Usage
from firstline.ports.agent import AgentRunInfo, ModelSpend
from firstline.store import Job, RunStore, audit

__all__ = [
    "ACTOR",
    "NOT_STARTED_RETRY",
    "PROVIDER_DEFERRAL_LIMIT",
    "PROVIDER_DEFERRED",
    "PROVIDER_UNAVAILABLE",
    "SDK_BUDGET_SHARE",
    "provider_unavailable",
    "release_quietly",
    "settle_agent_run",
]

log = logging.getLogger(__name__)

ACTOR = "engine"
# The SDK's own budget stop sits below the reservation, so the ledger ceiling is rarely reached.
SDK_BUDGET_SHARE = Decimal("0.8")
# How long a run that did not start (provider unavailable) waits before the job is tried
# again: the job is deferred, never spun, and no attempt is used.
NOT_STARTED_RETRY = timedelta(minutes=5)
# How many times in a row an investigate or fix_spec job is deferred for an unavailable
# provider before it stops waiting and uses its attempts (12 x 5 minutes: about an hour).
PROVIDER_DEFERRAL_LIMIT = 12
# The stored reason of a run that ended because the agent provider was unavailable, and of
# one deferred for it.
PROVIDER_UNAVAILABLE = "agent_provider_unavailable"
PROVIDER_DEFERRED = f"deferred: {PROVIDER_UNAVAILABLE}"


def provider_unavailable(
    runs: RunStore,
    job: Job,
    run_id: str,
    lane: str,
    now: datetime,
    *,
    stop_after: int | None = PROVIDER_DEFERRAL_LIMIT,
) -> RetryableError:
    """The error a job raises when its agent provider was unavailable (nothing billed), with
    one warning logged (fixed text: the stage and the case key, never the provider's).

    It defers the job NOT_STARTED_RETRY from `now` without using an attempt. With `stop_after`
    (investigate, fix_spec), once the job's runs before this one hold that many such
    deferrals in a row (`RunStore.deferral_streak`, from the stored runs), it names no
    `retry_at`: the job uses its attempts and is dead-lettered when they are gone. fix_build
    passes None: an outage never uses up an approved build's attempts."""
    if stop_after is not None:
        streak = runs.deferral_streak(
            job, lane, run_id, reason=PROVIDER_DEFERRED, gave_up=PROVIDER_UNAVAILABLE
        )
        if streak >= stop_after:
            log.warning(
                "%s job for case %s: agent provider unavailable after %d deferrals in a row;"
                " not deferred again",
                lane,
                job.key,
                streak,
            )
            return RetryableError("agent provider unavailable; not deferred again")
    log.warning(
        "%s job for case %s: agent provider unavailable; deferred %d minutes",
        lane,
        job.key,
        NOT_STARTED_RETRY // timedelta(minutes=1),
    )
    return RetryableError(
        "agent provider unavailable; retrying later", retry_at=now + NOT_STARTED_RETRY
    )


def _usage(spend: list[ModelSpend]) -> Usage:
    return Usage(
        sum(max(s.input_tokens, 0) for s in spend),
        sum(max(s.output_tokens, 0) for s in spend),
        sum(max(s.cache_read_tokens, 0) for s in spend),
        sum(max(s.cache_write_tokens, 0) for s in spend),
    )


def _cost_or_none(value: Decimal | None) -> Decimal | None:
    if value is None or not value.is_finite() or value < 0:
        return None
    return value


def settle_agent_run(
    *,
    ledger: Ledger,
    pricing: Pricing,
    conn: sqlite3.Connection,
    rid: int,
    run_id: str,
    lane: str,
    reserved: Decimal,
    result: AgentRunInfo | None,
    default_model: str,
    prompt_tag: str,
    prompt_sha: str,
    out: dict[str, Any],
    clock: Callable[[], datetime] = utcnow,
) -> None:
    """Settle reservation `rid` for the agent run `run_id` of `lane` (`result` None: the agent
    raised) and record the basis in `out`. `conn` takes the overrun audit rows."""
    spend = result.spend if result is not None else []
    sdk_cost = _cost_or_none(result.sdk_cost_usd) if result is not None else None
    if spend or (result is not None and result.spend_complete):
        complete = result is not None and result.spend_complete
        try:
            actual = sum(
                (
                    pricing.cost(
                        s.model,
                        Usage(
                            max(s.input_tokens, 0),
                            max(s.output_tokens, 0),
                            max(s.cache_read_tokens, 0),
                            max(s.cache_write_tokens, 0),
                        ),
                    )
                    for s in spend
                ),
                Decimal(0),
            )
            basis = "complete" if complete else "priced"
        except UnknownModelError:
            # A model without a price: never settle below what may have been spent (the full
            # reservation, or the SDK's own cost when it reported a higher one).
            actual = max(reserved, sdk_cost or Decimal(0))
            basis = "unpriced"
    elif sdk_cost is not None:
        actual, basis = sdk_cost, "sdk_cost"
    else:
        # No usage report at all (whatever the terminal, or the agent raised): never
        # settle below what may have been spent.
        actual, basis = reserved, "full_reservation"
    models = sorted({s.model for s in spend})
    ledger.settle(
        rid,
        actual,
        model="+".join(models) or default_model,
        prompt_tag=prompt_tag,
        prompt_sha=prompt_sha,
        usage=_usage(spend),
    )
    out.update(
        settled_usd=str(actual),
        settled_basis=basis,
        sdk_cost_usd=None if sdk_cost is None else str(sdk_cost),
        spend=[s.model_dump(mode="json") for s in spend],
    )
    if actual > reserved:
        audit(
            conn,
            actor=ACTOR,
            event="budget.overrun",
            detail={
                "run_id": run_id,
                "lane": lane,
                "reserved_usd": str(reserved),
                "settled_usd": str(actual),
            },
            clock=clock,
        )
        # The alert in the ledger's own shape, so budget alerting sees overruns too.
        audit(
            conn,
            actor=ACTOR,
            event="budget.alert",
            detail={
                "scope": "run",
                "cap": str(reserved),
                "would_spend": str(actual),
                "run_id": run_id,
                "essential": False,
                "lane": lane,
            },
            clock=clock,
        )


def release_quietly(ledger: Ledger, rid: int, lane: str) -> None:
    """Best effort; never masks the original error (release_stale is the backstop)."""
    try:
        ledger.release(rid)
    except Exception:
        log.warning("could not release %s reservation %s", lane, rid)
