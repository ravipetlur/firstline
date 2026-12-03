"""Review agreement per action kind and the gate for promoting a kind to `auto`."""

from __future__ import annotations

import math
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass

from firstline.autonomy import MODE_CAPS, ActionKind, Mode
from firstline.config import DEFAULT_BARS
from firstline.eval.wilson import wilson_lower_bound
from firstline.store.reviews import ReviewStore


@dataclass(frozen=True)
class Evidence:
    kind: ActionKind
    useful: int
    wrong: int
    bar: float

    @property
    def reviews(self) -> int:
        return self.useful + self.wrong

    @property
    def agreement(self) -> float | None:
        return self.useful / self.reviews if self.reviews else None

    @property
    def lower_bound(self) -> float:
        return wilson_lower_bound(self.useful, self.reviews)

    @property
    def clears_bar(self) -> bool:
        return self.reviews > 0 and self.lower_bound >= self.bar

    def to_audit(self) -> dict[str, object]:
        agreement = self.agreement
        return {
            "useful": self.useful,
            "wrong": self.wrong,
            "reviews": self.reviews,
            "agreement": None if agreement is None else round(agreement, 4),
            "lower_bound": round(self.lower_bound, 4),
            "bar": round(self.bar, 4),
        }


def bar_for(bars: Mapping[ActionKind, float], kind: ActionKind) -> float:
    """The bar for `kind`. A kind with no configured bar gets the strictest one known, never a
    looser one (a kind added elsewhere must not become easier to promote)."""
    if kind in bars:
        return bars[kind]
    return max([*bars.values(), *DEFAULT_BARS.values()])


def gather_evidence(
    conn: sqlite3.Connection, bars: Mapping[ActionKind, float]
) -> dict[ActionKind, Evidence]:
    counts = ReviewStore(conn).counts_by_kind()
    result: dict[ActionKind, Evidence] = {}
    for kind in ActionKind:
        c = counts.get(kind.value)
        result[kind] = Evidence(
            kind, c.useful if c else 0, c.wrong if c else 0, bar_for(bars, kind)
        )
    return result


def bar_mode(kind: ActionKind, mode: Mode, ev: Evidence) -> Mode:
    """The mode `kind` acts in, given its evidence now. `draft_pr` acts at `auto` only while
    its agreement bar clears (however `auto` was set: the config or the Autonomy screen);
    below the bar it acts as `suggest`. Every other kind is returned as is (the Autonomy
    screen's promotion gate covers them)."""
    if kind is ActionKind.DRAFT_PR and mode is Mode.AUTO and not ev.clears_bar:
        return Mode.SUGGEST
    return mode


def _floor(x: float, scale: int) -> int:
    # round() first so float artifacts (0.94 * 100 = 93.99999...) don't floor one unit low.
    return math.floor(round(x * scale, 6))


def pct(x: float) -> str:
    return f"{_floor(x, 100)}%"


def pct1_floor(x: float) -> str:
    return f"{_floor(x, 1000) / 10:.1f}%"


def promotion_blocker(kind: ActionKind, target: Mode, ev: Evidence) -> str | None:
    cap = MODE_CAPS.get(kind)
    if cap is not None and target > cap:
        return f"Capped at {cap.value}: {kind.value} never goes above {cap.value}."
    if target != Mode.AUTO:
        return None
    agreement = ev.agreement
    if agreement is None:
        return "No reviews yet. Mark this action's proposals in the Review Inbox to build evidence."
    if not ev.clears_bar:
        return (
            f"Lower bound {pct1_floor(ev.lower_bound)} is below the bar of {pct(ev.bar)} "
            f"({ev.reviews} reviews, {pct(agreement)} agreement). More useful reviews raise it."
        )
    return None
