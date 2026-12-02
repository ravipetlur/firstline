"""Every per-kind lookup in the UI tolerates a kind it has no entry for."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from firstline.autonomy import ActionKind
from firstline.clock import utcnow
from firstline.config import DEFAULT_BARS
from firstline.eval.agreement import bar_for, gather_evidence
from firstline.store import open_db
from firstline.store.db import iso
from firstline.store.reviews import ReviewStore
from firstline.ui import kinds
from firstline.ui.db import connect
from firstline.ui.kinds import kind_description, kind_label, kind_short
from firstline.ui.queries.metrics import kind_label as metrics_kind_label

from .conftest import MakeClient

FAKE = "release_note"  # not an ActionKind


def test_known_kinds_have_text() -> None:
    for kind in ActionKind:
        assert kind_label(kind) and kind_description(kind) and kind_short(kind)
        assert kind.value in kinds._TEXT, kind  # every known kind has its own text
    assert kind_label(ActionKind.DRAFT_PR) == "Draft PR"
    assert kind_short(ActionKind.FIELD_SUGGESTION) == "fields"


def test_unknown_kind_text_is_derived() -> None:
    assert kind_label(FAKE) == "Release note"
    assert kind_short(FAKE) == "release"
    assert kind_description(FAKE) == "A proposed release note."
    assert kind_label("") == "Unknown"
    assert kind_short("") == "?"
    assert metrics_kind_label("not_a_kind") == "Not a kind"


def test_missing_entry_falls_back(monkeypatch: pytest.MonkeyPatch) -> None:
    trimmed = {k: v for k, v in kinds._TEXT.items() if k != ActionKind.SLACK_MESSAGE.value}
    monkeypatch.setattr(kinds, "_TEXT", trimmed)
    assert kind_label(ActionKind.SLACK_MESSAGE) == "Slack message"  # derived, same words
    assert kind_short(ActionKind.SLACK_MESSAGE) == "slack"


def test_bar_for_unknown_kind_is_the_strictest() -> None:
    assert bar_for(DEFAULT_BARS, ActionKind.INTERNAL_NOTE) == 0.80
    partial = {ActionKind.INTERNAL_NOTE: 0.5}
    assert bar_for(partial, ActionKind.INTERNAL_NOTE) == 0.5
    assert bar_for(partial, ActionKind.DRAFT_PR) == max(DEFAULT_BARS.values())
    assert bar_for({ActionKind.INTERNAL_NOTE: 0.99}, ActionKind.DRAFT_PR) == 0.99
    assert bar_for(partial, FAKE) == max(DEFAULT_BARS.values())  # type: ignore[arg-type]


def test_gather_evidence_with_partial_bars_uses_the_strictest() -> None:
    conn = open_db(":memory:")
    ev = gather_evidence(conn, {ActionKind.INTERNAL_NOTE: 0.7})
    assert set(ev) == set(ActionKind)
    assert ev[ActionKind.INTERNAL_NOTE].bar == 0.7
    for kind in ActionKind:
        if kind is not ActionKind.INTERNAL_NOTE:
            assert ev[kind].bar == max(DEFAULT_BARS.values())


@pytest.mark.parametrize("path", ["/", "/inbox", "/autonomy", "/metrics", "/tickets"])
def test_views_render_with_kinds_missing_from_the_display_maps(
    db: Path, make_client: MakeClient, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    gone = {ActionKind.FIELD_SUGGESTION.value, ActionKind.DRAFT_PR.value}
    monkeypatch.setattr(kinds, "_TEXT", {k: v for k, v in kinds._TEXT.items() if k not in gone})
    response = make_client(db).get(path, follow_redirects=True)
    assert response.status_code == 200
    if path == "/autonomy":
        assert "Field suggestion" in response.text  # derived from the value
        assert "Draft pr" in response.text


def test_metrics_and_inbox_survive_a_kind_that_is_not_an_action_kind(
    db: Path, make_client: MakeClient, add_reviews: Callable[..., list[int]]
) -> None:
    add_reviews(db, ActionKind.INTERNAL_NOTE, 1, 0)
    conn = connect(db)
    try:
        now = iso(utcnow())
        cur = conn.execute(
            "INSERT INTO outbox (run_id, kind, source, key, mode, outcome, payload_json,"
            " created_at, updated_at) VALUES ('hist-run-x', ?, 'fake', 'HIST-777', 'shadow',"
            " 'shadowed', '{}', ?, ?)",
            (FAKE, now, now),
        )
        assert cur.lastrowid is not None
        ReviewStore(conn).add(cur.lastrowid, "wrong", reviewer="sam", reason="too vague")
    finally:
        conn.close()
    client = make_client(db)
    for path in ("/metrics", "/inbox", "/", "/autonomy"):
        assert client.get(path, follow_redirects=True).status_code == 200, path
    html = client.get("/metrics").text
    assert "Release note" in html


def test_templates_hold_no_kind_maps() -> None:
    root = Path(kinds.__file__).parent / "templates"
    for template in root.glob("*.html"):
        text = template.read_text(encoding="utf-8")
        assert "KIND_NAMES" not in text, template.name
        assert "KIND_SHORT[" not in text, template.name
