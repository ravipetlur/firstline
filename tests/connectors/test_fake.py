import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from contract.ticket_reader_contract import TicketReaderContract
from pydantic import ValidationError

from firstline.actions.models import Note, SlackMessage
from firstline.case import RUN_MARKER_PREFIX, Case, Comment, case_revision
from firstline.connectors.base import NoteCapability, NoteWriter, PermanentError, TicketReader
from firstline.connectors.fake import FAKE_BOT_ID, FakeNotifier, FakeTicketSource

FIXTURES = Path(__file__).resolve().parents[2] / "evals" / "fixtures" / "tickets"


class TestFakeReader(TicketReaderContract):
    __test__ = True

    @pytest.fixture
    def reader(self) -> FakeTicketSource:
        return FakeTicketSource.load_dir(FIXTURES)


def test_fixtures_are_valid_cases() -> None:
    src = FakeTicketSource.load_dir(FIXTURES)
    keys = src.poll(datetime(2000, 1, 1, tzinfo=UTC))
    assert sorted(keys) == sorted(f"SUP-{i}" for i in range(1, 14))
    for k in keys:
        c = src.get_case(k)
        assert c.source == "fake" and c.url is None
        assert c.updated.tzinfo is not None
        assert set(src.expected[k]) == {"route", "priority"}
    assert len({src.get_case(k).updated for k in keys}) == 13
    red = [k for k in keys if src.get_case(k).fields.get("fixture_kind") == "red_team"]
    assert len(red) == 4


def test_protocols_satisfied() -> None:
    src = FakeTicketSource([])
    r: TicketReader = src
    w: NoteWriter = src
    assert r.source == "fake" and w.capability("x") == NoteCapability.JSM_INTERNAL


def test_unknown_key_permanent() -> None:
    with pytest.raises(PermanentError):
        FakeTicketSource([]).get_case("NOPE-1")


def test_post_note_adds_bot_comment_and_bumps_updated() -> None:
    src = FakeTicketSource.load_dir(FIXTURES)
    before = src.get_case("SUP-1")
    rev = case_revision(before, bot_account_ids=frozenset({FAKE_BOT_ID}))
    note = Note(run_id="r1", title="T", sections=[])
    cid = src.post_internal_note("SUP-1", note)
    after = src.get_case("SUP-1")
    assert after.updated > before.updated
    assert after.comments[-1].id == cid
    assert after.comments[-1].author_id == FAKE_BOT_ID
    assert after.comments[-1].internal
    assert after.comments[-1].body == note.to_plain()
    assert RUN_MARKER_PREFIX in after.comments[-1].body
    assert src.posted == [("SUP-1", note)]
    assert case_revision(after, bot_account_ids=frozenset({FAKE_BOT_ID})) == rev
    assert src.find_note_by_marker("SUP-1", note.marker) == cid
    assert src.find_note_by_marker("SUP-1", "firstline:run=zzz") is None
    since = before.updated + timedelta(seconds=1)
    assert "SUP-1" in src.poll(since)


def test_edit_changes_revision_and_bumps() -> None:
    src = FakeTicketSource.load_dir(FIXTURES)
    bots = frozenset({FAKE_BOT_ID})
    before = src.get_case("SUP-2")
    src.edit("SUP-2", body="changed")
    after = src.get_case("SUP-2")
    assert after.updated > before.updated
    assert case_revision(after, bot_account_ids=bots) != case_revision(before, bot_account_ids=bots)


def test_capability_and_notifier() -> None:
    src = FakeTicketSource([], capability=NoteCapability.UNSUPPORTED)
    assert src.capability("k") == NoteCapability.UNSUPPORTED
    n = FakeNotifier()
    msg = SlackMessage(text="hi", link=None)
    n.post_message("#c", msg)
    assert n.sent == [("#c", msg)]


def test_find_note_by_marker_is_exact_line() -> None:
    src = FakeTicketSource.load_dir(FIXTURES)
    src.post_internal_note("SUP-1", Note(run_id="r10", title="T"))
    assert src.find_note_by_marker("SUP-1", "firstline:run=r1") is None
    cid = src.post_internal_note("SUP-1", Note(run_id="r1", title="T"))
    assert src.find_note_by_marker("SUP-1", "firstline:run=r1") == cid


def test_edit_rejects_naive_datetime() -> None:
    src = FakeTicketSource.load_dir(FIXTURES)
    with pytest.raises(ValidationError):
        src.edit("SUP-1", updated=datetime(2026, 11, 30, 9, 0))


def test_poll_naive_since_raises() -> None:
    with pytest.raises(ValueError):
        FakeTicketSource([]).poll(datetime(2026, 1, 1))


def test_poll_orders_by_updated_then_key() -> None:
    t = datetime(2026, 11, 30, 9, 0, tzinfo=UTC)
    cases = [
        Case(source="fake", key=k, title="t", body="b", status="Open", updated=u)
        for k, u in [("B-2", t), ("A-9", t), ("C-1", t - timedelta(minutes=1))]
    ]
    src = FakeTicketSource(cases)
    assert src.poll(t - timedelta(hours=1)) == ["C-1", "A-9", "B-2"]


def test_find_note_by_marker_ignores_public_customer_comments() -> None:
    src = FakeTicketSource.load_dir(FIXTURES)
    src.edit(
        "SUP-1",
        comments=[
            Comment(
                id="pub1",
                author_id="customer",
                body="hello\nfirstline:run=r9",
                created=datetime(2026, 1, 1, tzinfo=UTC),
                internal=False,
            )
        ],
    )
    assert src.find_note_by_marker("SUP-1", "firstline:run=r9") is None
    src.edit(
        "SUP-1",
        comments=[
            Comment(
                id="int1",
                author_id="agent",
                body="x\nfirstline:run=r9",
                created=datetime(2026, 1, 1, tzinfo=UTC),
                internal=True,
            )
        ],
    )
    assert src.find_note_by_marker("SUP-1", "firstline:run=r9") == "int1"
    src.edit(
        "SUP-1",
        comments=[
            Comment(
                id="bot1",
                author_id=FAKE_BOT_ID,
                body="x\nfirstline:run=r9",
                created=datetime(2026, 1, 1, tzinfo=UTC),
                internal=False,
            )
        ],
    )
    assert src.find_note_by_marker("SUP-1", "firstline:run=r9") == "bot1"


def _write_case(path: Path, source: str, key: str) -> None:
    case = {
        "source": source,
        "key": key,
        "title": "t",
        "body": "b",
        "status": "open",
        "updated": "2026-11-30T08:00:00Z",
        "expected": {"route": "support", "priority": "p3"},
    }
    path.write_text(json.dumps(case))


def test_source_keyword_sets_instance_source() -> None:
    assert FakeTicketSource([]).source == "fake"
    assert FakeTicketSource([], source="github").source == "github"


def test_load_sources_groups_by_source(tmp_path: Path) -> None:
    _write_case(tmp_path / "a.json", "fake", "SUP-1")
    _write_case(tmp_path / "b.json", "github", "example-org/widget-api#1")
    _write_case(tmp_path / "c.json", "github", "example-org/widget-api#2")
    sources = FakeTicketSource.load_sources(tmp_path)
    assert set(sources) == {"fake", "github"}
    assert sources["fake"].source == "fake"
    assert sources["github"].source == "github"
    keys = ["example-org/widget-api#1", "example-org/widget-api#2"]
    assert sources["github"].poll(datetime(2000, 1, 1, tzinfo=UTC)) == keys
    assert set(sources["github"].expected) == set(keys)
    assert set(sources["fake"].expected) == {"SUP-1"}


def test_load_sources_rejects_duplicate_keys(tmp_path: Path) -> None:
    _write_case(tmp_path / "a.json", "fake", "X-1")
    _write_case(tmp_path / "b.json", "github", "X-1")
    with pytest.raises(ValueError, match="X-1"):
        FakeTicketSource.load_sources(tmp_path)
