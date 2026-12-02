"""Display text for action kinds: the one place the UI names them.

A kind with no entry here (a member added to `ActionKind` on another branch, or a stray string in
an old row) still gets text derived from its value, so no view fails on it."""

from __future__ import annotations

from firstline.autonomy import ActionKind

# value -> (label, description, short)
_TEXT: dict[str, tuple[str, str, str]] = {
    ActionKind.INTERNAL_NOTE.value: (
        "Internal note",
        "A private note on the ticket for the support agent.",
        "note",
    ),
    ActionKind.INVESTIGATION_NOTE.value: (
        "Investigation note",
        "A private note on the ticket from an investigation: likely cause, evidence and what"
        " to check.",
        "investigation",
    ),
    ActionKind.FIELD_SUGGESTION.value: (
        "Field suggestion",
        "Route, priority and labels on the ticket.",
        "fields",
    ),
    ActionKind.SLACK_MESSAGE.value: (
        "Slack message",
        "A message to the support-engineering channel.",
        "slack",
    ),
    ActionKind.DRAFT_PR.value: (
        "Draft PR",
        "A draft pull request. Firstline never merges.",
        "pr",
    ),
}


def _words(kind: ActionKind | str) -> list[str]:
    return [w for w in str(kind).replace("-", "_").split("_") if w]


def kind_label(kind: ActionKind | str) -> str:
    entry = _TEXT.get(str(kind))
    if entry is not None:
        return entry[0]
    words = _words(kind)
    return " ".join(words).capitalize() if words else "Unknown"


def kind_description(kind: ActionKind | str) -> str:
    entry = _TEXT.get(str(kind))
    if entry is not None:
        return entry[1]
    return f"A proposed {kind_label(kind).lower()}."


def kind_short(kind: ActionKind | str) -> str:
    entry = _TEXT.get(str(kind))
    if entry is not None:
        return entry[2]
    words = _words(kind)
    return words[0].lower() if words else "?"
