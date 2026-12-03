"""The Autonomy screen: the ladder, the evidence gate, and audited mode changes."""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable, Mapping
from pathlib import Path

import pytest
from httpx import Response
from starlette.testclient import TestClient

from firstline.autonomy import MODE_CAPS, ActionKind, Mode
from firstline.config import DEFAULT_BARS, FirstlineConfig
from firstline.eval.agreement import Evidence
from firstline.store.settings import SettingsStore, autonomy_key
from firstline.ui import commands
from firstline.ui.db import connect
from firstline.ui.queries.autonomy import autonomy_rows

from .conftest import MakeClient, approver_config

AddReviews = Callable[..., list[int]]
Csrf = Callable[[TestClient], str]


def _post(client: TestClient, csrf: Csrf, kind: str, mode: str) -> Response:
    return client.post(
        f"/autonomy/{kind}", data={"mode": mode, "csrf": csrf(client)}, follow_redirects=False
    )


def _setting(db: Path, kind: ActionKind) -> str | None:
    conn = connect(db)
    try:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (autonomy_key(kind),))
        found = row.fetchone()
        return None if found is None else str(found["value"])
    finally:
        conn.close()


def _audit(db: Path, event: str) -> list[tuple[str, dict[str, object]]]:
    conn = connect(db)
    try:
        rows = conn.execute("SELECT actor, detail_json FROM audit WHERE event = ?", (event,))
        return [(str(r["actor"]), json.loads(r["detail_json"])) for r in rows]
    finally:
        conn.close()


def test_rows_on_replay_db(db: Path, cfg: FirstlineConfig, make_client: MakeClient) -> None:
    conn = connect(db)
    rows = autonomy_rows(conn, cfg)
    conn.close()
    assert [r.kind for r in rows] == list(ActionKind)
    labels = {r.kind: r.label for r in rows}
    assert labels[ActionKind.INTERNAL_NOTE] == "Internal note"
    assert labels[ActionKind.FIELD_SUGGESTION] == "Field suggestion"
    assert labels[ActionKind.SLACK_MESSAGE] == "Slack message"
    assert labels[ActionKind.DRAFT_PR] == "Draft PR"
    for row in rows:
        assert row.configured == Mode.SHADOW
        assert row.source == "config"
        assert row.evidence.reviews == 0
        assert not row.below_bar_while_auto
        assert row.blockers[Mode.AUTO] is not None
    note_auto = rows[0].blockers[Mode.AUTO]
    assert note_auto is not None and "No reviews yet" in note_auto
    assert rows[0].blockers[Mode.SUGGEST] is None
    pr = next(r for r in rows if r.kind == ActionKind.DRAFT_PR)
    assert pr.cap is None
    assert pr.blockers[Mode.SUGGEST] is None
    pr_auto = pr.blockers[Mode.AUTO]
    assert pr_auto is not None and "No reviews yet" in pr_auto
    field = next(r for r in rows if r.kind == ActionKind.FIELD_SUGGESTION)
    assert field.cap == Mode.SUGGEST
    field_auto = field.blockers[Mode.AUTO]
    assert field_auto is not None and "Capped at suggest" in field_auto

    page = make_client(db).get("/autonomy")
    assert page.status_code == 200
    assert "bar 80%" in page.text
    assert "no reviews yet" in page.text
    assert "from firstline.yaml" in page.text
    assert "Promote to auto" in page.text
    assert "A private note on the ticket for the support agent." in page.text


def test_promote_to_suggest_writes_settings_and_audit(
    db: Path, make_client: MakeClient, csrf: Csrf
) -> None:
    client = make_client(db)
    res = _post(client, csrf, "internal_note", "suggest")
    assert res.status_code == 303
    assert res.headers["location"] == "/autonomy"
    assert _setting(db, ActionKind.INTERNAL_NOTE) == "suggest"
    sets = _audit(db, "autonomy.set")
    assert len(sets) == 1
    actor, detail = sets[0]
    assert actor == "ui:sam"
    assert detail["kind"] == "internal_note" and detail["to"] == "suggest"
    assert "set by sam" in client.get("/autonomy").text


def test_auto_refused_below_bar(
    db: Path, make_client: MakeClient, csrf: Csrf, add_reviews: AddReviews
) -> None:
    add_reviews(db, ActionKind.INTERNAL_NOTE, 10, 0)
    res = _post(make_client(db), csrf, "internal_note", "auto")
    assert res.status_code == 409
    assert "Lower bound 72.2% is below the bar of 80%" in res.text
    assert _setting(db, ActionKind.INTERNAL_NOTE) is None


def test_auto_allowed_when_bar_cleared(
    db: Path, make_client: MakeClient, csrf: Csrf, add_reviews: AddReviews
) -> None:
    add_reviews(db, ActionKind.INTERNAL_NOTE, 40, 1)
    res = _post(make_client(db), csrf, "internal_note", "auto")
    assert res.status_code == 303
    assert _setting(db, ActionKind.INTERNAL_NOTE) == "auto"
    ((_, detail),) = _audit(db, "autonomy.set")
    evidence = detail["evidence"]
    assert isinstance(evidence, dict) and evidence["reviews"] == 41


INVESTIGATION_DESCRIPTION = (
    "A private note on the ticket from an investigation: likely cause, evidence and what to check."
)


def test_investigation_note_row_and_gate(
    db: Path, cfg: FirstlineConfig, make_client: MakeClient, csrf: Csrf
) -> None:
    # Ruling: investigation_note has no MODE_CAPS entry, like internal_note; the promotion gate
    # is the only brake on auto. The example config names its bar: the strictest one, as the
    # fallback for an unset bar would be (test_kinds covers that fallback).
    kind = ActionKind.INVESTIGATION_NOTE
    assert kind not in MODE_CAPS
    assert cfg.promotion.bars[kind] == max(DEFAULT_BARS.values())
    conn = connect(db)
    try:
        [row] = [r for r in autonomy_rows(conn, cfg) if r.kind == kind]
    finally:
        conn.close()
    assert (row.label, row.description) == ("Investigation note", INVESTIGATION_DESCRIPTION)
    assert row.cap is None
    assert row.evidence.reviews == 0
    assert row.evidence.bar == max(DEFAULT_BARS.values())
    blocker = row.blockers[Mode.AUTO]
    assert blocker is not None and blocker.startswith("No reviews yet.")

    client = make_client(db)
    page = client.get("/autonomy").text
    assert "Investigation note" in page and INVESTIGATION_DESCRIPTION in page
    res = _post(client, csrf, "investigation_note", "auto")
    assert res.status_code == 409
    assert "No reviews yet." in res.text
    assert _setting(db, kind) is None
    assert _post(client, csrf, "investigation_note", "suggest").status_code == 303
    assert _setting(db, kind) == "suggest"


def test_caps_refused_server_side(
    db: Path, make_client: MakeClient, csrf: Csrf, cfg: FirstlineConfig
) -> None:
    client = make_client(db)
    # A local session names no user: draft_pr is approver-only.
    pr = client.post(
        "/autonomy/draft_pr",
        data={"mode": "auto", "csrf": csrf(client)},
        headers={"Accept": "application/json"},
    )
    assert pr.status_code == 409
    assert pr.json()["error"] == "Only a named fix approver can do this."
    # An approver passes that check and meets the evidence gate instead.
    approver = make_client(
        db,
        token="shared-ui-token",
        users={"maya": "maya-ui-token-0001"},
        cfg=approver_config(cfg, "maya"),
    )
    res = approver.post(
        "/autonomy/draft_pr",
        data={"mode": "auto"},
        headers={"Accept": "application/json", "Authorization": "Bearer maya-ui-token-0001"},
    )
    assert res.status_code == 409
    assert res.json()["error"].startswith("No reviews yet.")
    fields = _post(client, csrf, "field_suggestion", "auto")
    assert fields.status_code == 409
    assert "Capped at suggest" in fields.text
    assert _setting(db, ActionKind.DRAFT_PR) is None
    assert _setting(db, ActionKind.FIELD_SUGGESTION) is None


def test_unknown_kind_or_mode(db: Path, make_client: MakeClient, csrf: Csrf) -> None:
    client = make_client(db)
    assert _post(client, csrf, "nope", "shadow").status_code == 404
    assert _post(client, csrf, "internal_note", "turbo").status_code == 400
    assert _post(client, csrf, "internal_note", "").status_code == 400


def test_below_bar_while_auto_flagged(
    db: Path, make_client: MakeClient, csrf: Csrf, add_reviews: AddReviews
) -> None:
    add_reviews(db, ActionKind.INTERNAL_NOTE, 40, 1)
    client = make_client(db)
    assert _post(client, csrf, "internal_note", "auto").status_code == 303
    assert "At auto but below the bar now" not in client.get("/autonomy").text
    add_reviews(db, ActionKind.INTERNAL_NOTE, 0, 30)
    assert "At auto but below the bar now. Consider demoting." in client.get("/autonomy").text


def test_kill_note_on_page(db: Path, make_client: MakeClient) -> None:
    client = make_client(db)
    assert "Kill switch on: every action runs as shadow." not in client.get("/autonomy").text
    conn = connect(db)
    SettingsStore(conn).set_kill_switch(True, actor="cli")
    conn.close()
    assert "Kill switch on: every action runs as shadow." in client.get("/autonomy").text


def test_invalid_setting_reads_as_shadow(db: Path, make_client: MakeClient) -> None:
    conn = connect(db)
    SettingsStore(conn).set(autonomy_key(ActionKind.INTERNAL_NOTE), "turbo", actor="t")
    conn.close()
    assert "invalid setting, reads as shadow" in make_client(db).get("/autonomy").text


def test_empty_db(empty_db: Path, make_client: MakeClient) -> None:
    res = make_client(empty_db).get("/autonomy")
    assert res.status_code == 200
    assert "no reviews yet" in res.text


def _row_html(html: str, kind: str) -> str:
    found = re.search(rf'<li class="auto-row" data-kind="{kind}">(.*?)</li>', html, re.S)
    assert found, kind
    return found.group(1)


def _text(markup: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", markup)).strip()


def test_head_and_legend(db: Path, make_client: MakeClient) -> None:
    html = make_client(db).get("/autonomy").text
    assert '<h1 class="view-title">Autonomy</h1>' in html
    assert (
        "Each action moves off, shadow, suggest, auto. Auto unlocks only when reviewers agree"
        " with the agent often enough. You flip the switch; Firstline never promotes itself."
    ) in html
    legend = re.search(r'<ul class="auto-legend"[^>]*>(.*?)</ul>', html, re.S)
    assert legend is not None
    assert _text(legend.group(1)) == ("off shadow · not written suggest · needs you auto · written")
    for look in ("rung-shadow", "rung-suggest", "rung-auto"):
        assert look in legend.group(1)
    head = re.search(r'<div class="auto-row auto-row-head"[^>]*>(.*?)</div>', html, re.S)
    assert head is not None and _text(head.group(1)) == "Action Ladder Evidence Mode"


def test_mode_group_one_pressed_one_reason(db: Path, make_client: MakeClient) -> None:
    html = make_client(db).get("/autonomy").text
    for kind in ActionKind:
        row = _row_html(html, kind.value)
        assert row.count('aria-pressed="true"') == 1, kind
        assert re.search(r'aria-pressed="true"[^>]*>Shadow</button>', row), kind
        assert row.count('<form method="post" action="/autonomy/') == 4
        assert row.count('<input type="hidden" name="csrf" value="') == 4
        assert row.count('<p class="auto-why') <= 1
    # field_suggestion is capped at suggest: the reason shows once (not once per blocked
    # button), and the disabled button still carries it as its title.
    row = _row_html(html, "field_suggestion")
    reason = "Capped at suggest: field_suggestion never goes above suggest."
    assert _text(row).count(reason) == 1
    assert row.count(f'title="{reason}"') == 1


def _why(row: str) -> str:
    found = re.search(r'<p class="auto-why[^"]*"[^>]*>(.*?)</p>', row, re.S)
    assert found, "no reason line"
    return _text(found.group(1))


def test_reason_says_why_auto_is_blocked(
    db: Path, make_client: MakeClient, add_reviews: AddReviews
) -> None:
    """The next step up is open, but auto is not: the line says why auto is blocked."""
    add_reviews(db, ActionKind.SLACK_MESSAGE, 25, 5)
    html = make_client(db).get("/autonomy").text
    # The evidence gate, visible as text (not only in the disabled button's title).
    slack = _why(_row_html(html, "slack_message"))
    assert slack.startswith("Lower bound ") and "is below the bar of 85%" in slack
    assert "(30 reviews, 83% agreement)" in slack
    # The cap.
    fields = _why(_row_html(html, "field_suggestion"))
    assert fields == "Capped at suggest: field_suggestion never goes above suggest."
    # No reviews yet.
    note = _why(_row_html(html, "internal_note"))
    assert note.startswith("No reviews yet.")


def test_no_reason_when_nothing_is_blocked(
    db: Path, make_client: MakeClient, add_reviews: AddReviews
) -> None:
    add_reviews(db, ActionKind.INTERNAL_NOTE, 40, 1)
    html = make_client(db).get("/autonomy").text
    assert '<p class="auto-why' not in _row_html(html, "internal_note")


def test_reason_is_next_step_blocker(
    db: Path, make_client: MakeClient, csrf: Csrf, add_reviews: AddReviews
) -> None:
    client = make_client(db)
    add_reviews(db, ActionKind.INTERNAL_NOTE, 10, 0)
    assert _post(client, csrf, "internal_note", "suggest").status_code == 303
    row = _row_html(client.get("/autonomy").text, "internal_note")
    assert re.search(r'aria-pressed="true"[^>]*>Suggest</button>', row)
    why = re.search(r'<p class="auto-why[^"]*"[^>]*>(.*?)</p>', row, re.S)
    assert why is not None
    assert _text(why.group(1)).startswith("Lower bound 72.2% is below the bar of 80%")


def test_evidence_bar(db: Path, make_client: MakeClient, add_reviews: AddReviews) -> None:
    add_reviews(db, ActionKind.INTERNAL_NOTE, 40, 1)
    add_reviews(db, ActionKind.SLACK_MESSAGE, 3, 3)
    html = make_client(db).get("/autonomy").text
    note = _row_html(html, "internal_note")
    assert '<span class="ev-bar clears" style="--fill: 0.976; --bar: 0.800"' in note
    slack = _row_html(html, "slack_message")
    assert '<span class="ev-bar" style="--fill: 0.500; --bar: 0.850"' in slack
    assert "ev-bar" not in _row_html(html, "draft_pr")  # no reviews, no bar


def test_ladder_draws_the_current_stage(db: Path, make_client: MakeClient) -> None:
    conn = connect(db)
    SettingsStore(conn).set_autonomy(ActionKind.INTERNAL_NOTE, Mode.SUGGEST, actor="t")
    conn.close()
    html = make_client(db).get("/autonomy").text
    rungs = re.findall(r'<span class="(rung[^"]*)"', _row_html(html, "internal_note"))
    assert rungs == ["rung rung-suggest", "rung rung-suggest", "rung rung-suggest", "rung"]
    rungs = re.findall(r'<span class="(rung[^"]*)"', _row_html(html, "field_suggestion"))
    assert rungs == ["rung rung-shadow", "rung rung-shadow", "rung", "rung capped"]


def test_evidence_paragraph_has_no_stray_whitespace(db: Path, make_client: MakeClient) -> None:
    html = make_client(db).get("/autonomy").text
    paragraphs = re.findall(r'<p class="auto-evidence mono">(.*?)</p>', html, re.S)
    assert len(paragraphs) == len(ActionKind)
    for text in paragraphs:
        assert text == text.strip()
        assert text.startswith(("no reviews yet · bar ", "agreement "))


def test_change_mode_reads_evidence_and_writes_in_one_transaction(
    db: Path, cfg: FirstlineConfig, add_reviews: AddReviews, monkeypatch: pytest.MonkeyPatch
) -> None:
    add_reviews(db, ActionKind.INTERNAL_NOTE, 40, 0)
    seen: list[bool] = []
    real = commands.gather_evidence

    def spy(
        conn: sqlite3.Connection, bars: Mapping[ActionKind, float]
    ) -> dict[ActionKind, Evidence]:
        seen.append(conn.in_transaction)  # the evidence is read inside the writing transaction
        return real(conn, bars)

    monkeypatch.setattr(commands, "gather_evidence", spy)
    conn = connect(db)
    try:
        commands.change_mode(
            conn, cfg, kind=ActionKind.INTERNAL_NOTE, target=Mode.AUTO, reviewer="sam"
        )
        assert not conn.in_transaction
    finally:
        conn.close()
    assert seen == [True]
    assert _setting(db, ActionKind.INTERNAL_NOTE) == "auto"
    assert [a for a, _ in _audit(db, "autonomy.set")][-1] == "ui:sam"
