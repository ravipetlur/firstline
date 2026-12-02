"""Autonomy ladder: off < shadow < suggest < auto, with per-kind caps and the kill switch."""

from __future__ import annotations

from enum import StrEnum
from typing import Any


class Mode(StrEnum):
    OFF = "off"
    SHADOW = "shadow"
    SUGGEST = "suggest"
    AUTO = "auto"

    @property
    def rank(self) -> int:
        return _ORDER.index(self)

    def __lt__(self, other: Any) -> bool:
        if not isinstance(other, Mode):
            return NotImplemented
        return self.rank < other.rank

    def __le__(self, other: Any) -> bool:
        if not isinstance(other, Mode):
            return NotImplemented
        return self.rank <= other.rank

    def __gt__(self, other: Any) -> bool:
        if not isinstance(other, Mode):
            return NotImplemented
        return self.rank > other.rank

    def __ge__(self, other: Any) -> bool:
        if not isinstance(other, Mode):
            return NotImplemented
        return self.rank >= other.rank


_ORDER: tuple[Mode, ...] = (Mode.OFF, Mode.SHADOW, Mode.SUGGEST, Mode.AUTO)


class ActionKind(StrEnum):
    INTERNAL_NOTE = "internal_note"
    INVESTIGATION_NOTE = "investigation_note"
    FIELD_SUGGESTION = "field_suggestion"
    SLACK_MESSAGE = "slack_message"
    DRAFT_PR = "draft_pr"


MODE_CAPS: dict[ActionKind, Mode] = {
    ActionKind.FIELD_SUGGESTION: Mode.SUGGEST,
    ActionKind.DRAFT_PR: Mode.SHADOW,
}


def effective_mode(kind: ActionKind, configured: Mode, *, kill_switch: bool) -> Mode:
    """Clamp the configured mode to the kind's cap; the kill switch caps everything at shadow."""
    cap = MODE_CAPS.get(kind)
    mode = min(configured, cap) if cap is not None else configured
    if kill_switch and mode > Mode.SHADOW:
        return Mode.SHADOW
    return mode
