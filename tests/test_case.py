import json
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from firstline.actions.models import ActionProposal, Note, NoteSection
from firstline.autonomy import ActionKind
from firstline.case import RUN_MARKER_PREFIX, Case, Comment, case_revision

T0 = datetime(2026, 11, 30, 9, 0, tzinfo=UTC)
BOTS = frozenset({"firstline-bot"})


def make_case(**kw: object) -> Case:
    base: dict[str, object] = {
        "source": "fake",
        "key": "SUP-1",
        "title": "Login fails",
        "body": "Cannot log in.",
        "status": "Open",
        "reporter_org": "acme.example",
        "fields": {"priority": "high"},
        "comments": [],
        "updated": T0,
        "url": None,
    }
    base.update(kw)
    return Case.model_validate(base)


def test_revision_stable_across_updated() -> None:
    a = make_case()
    b = make_case(updated=T0 + timedelta(hours=3))
    assert case_revision(a, bot_account_ids=BOTS) == case_revision(b, bot_account_ids=BOTS)


def test_revision_changes_on_body_edit() -> None:
    a = make_case()
    b = make_case(body="Cannot log in, still.")
    assert case_revision(a, bot_account_ids=BOTS) != case_revision(b, bot_account_ids=BOTS)


def test_revision_ignores_bot_and_marked_comments() -> None:
    base = make_case()
    rev = case_revision(base, bot_account_ids=BOTS)
    bot = Comment(id="c1", author_id="firstline-bot", body="hi", created=T0)
    marked = Comment(
        id="c2", author_id="u1", body=f"x\n{RUN_MARKER_PREFIX}abc\n", created=T0, internal=True
    )
    assert case_revision(make_case(comments=[bot]), bot_account_ids=BOTS) == rev
    assert case_revision(make_case(comments=[marked]), bot_account_ids=BOTS) == rev
    human = Comment(id="c3", author_id="u1", body="me too", created=T0)
    assert case_revision(make_case(comments=[human]), bot_account_ids=BOTS) != rev


def test_empty_body_and_unicode() -> None:
    for body in ["", "Crash \U0001f4a5 on שלום مرحبا"]:
        c = make_case(body=body)
        assert len(case_revision(c, bot_account_ids=BOTS)) == 64
        again = Case.model_validate(json.loads(c.model_dump_json()))
        assert again == c


def test_naive_datetime_rejected() -> None:
    with pytest.raises(ValidationError):
        make_case(updated=datetime(2026, 11, 30, 9, 0))
    with pytest.raises(ValidationError):
        Comment(id="c", author_id="u", body="b", created=datetime(2026, 1, 1))


def test_note_plain_ends_with_marker() -> None:
    note = Note(
        run_id="r1", title="Triage", sections=[NoteSection(heading="Why", lines=["a", "b"])]
    )
    assert note.marker == f"{RUN_MARKER_PREFIX}r1"
    plain = note.to_plain()
    assert plain.splitlines()[0] == "Triage"
    assert "Why" in plain
    assert plain.splitlines()[-1] == note.marker


def test_action_proposal_defaults() -> None:
    p = ActionProposal(
        kind=ActionKind.INTERNAL_NOTE, run_id="r1", source="fake", key="SUP-1", revision="abc"
    )
    assert p.note is None and p.slack is None and p.payload == {}


def test_public_comment_with_marker_changes_revision() -> None:
    rev = case_revision(make_case(), bot_account_ids=BOTS)
    sneaky = Comment(
        id="c9", author_id="customer", body=f"hello\n{RUN_MARKER_PREFIX}abc", created=T0
    )
    assert case_revision(make_case(comments=[sneaky]), bot_account_ids=BOTS) != rev


def test_internal_comment_with_marker_mid_text_changes_revision() -> None:
    rev = case_revision(make_case(), bot_account_ids=BOTS)
    mid = Comment(
        id="c8",
        author_id="u1",
        body=f"{RUN_MARKER_PREFIX}abc\nmore text after",
        created=T0,
        internal=True,
    )
    assert case_revision(make_case(comments=[mid]), bot_account_ids=BOTS) != rev
