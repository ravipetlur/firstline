import pytest

from firstline.autonomy import ActionKind, Mode, effective_mode


def test_mode_ordering() -> None:
    assert Mode.OFF < Mode.SHADOW < Mode.SUGGEST < Mode.AUTO


@pytest.mark.parametrize(
    ("kind", "configured", "kill", "expected"),
    [
        (ActionKind.FIELD_SUGGESTION, Mode.AUTO, False, Mode.SUGGEST),
        (ActionKind.INTERNAL_NOTE, Mode.AUTO, True, Mode.SHADOW),
        (ActionKind.INTERNAL_NOTE, Mode.OFF, True, Mode.OFF),
        (ActionKind.INTERNAL_NOTE, Mode.SUGGEST, True, Mode.SHADOW),
        (ActionKind.DRAFT_PR, Mode.AUTO, False, Mode.AUTO),
        (ActionKind.DRAFT_PR, Mode.AUTO, True, Mode.SHADOW),
        (ActionKind.SLACK_MESSAGE, Mode.AUTO, False, Mode.AUTO),
    ],
)
def test_effective_mode(kind: ActionKind, configured: Mode, kill: bool, expected: Mode) -> None:
    assert effective_mode(kind, configured, kill_switch=kill) == expected
