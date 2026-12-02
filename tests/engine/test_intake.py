from datetime import UTC, datetime, timedelta

from firstline.actions.models import Note, NoteSection
from firstline.case import Case, case_revision
from firstline.connectors.base import PermanentError
from firstline.connectors.fake import FAKE_BOT_ID, FakeTicketSource
from firstline.engine.intake import Intake
from firstline.store import JobQueue, SettingsStore, open_db

BOTS = frozenset({FAKE_BOT_ID})
T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


def _case(key: str, updated: datetime) -> Case:
    return Case(source="fake", key=key, title=f"t {key}", body="b", status="open", updated=updated)


def _setup(cases: list[Case]):  # type: ignore[no-untyped-def]
    conn = open_db(":memory:")
    queue = JobQueue(conn)
    settings = SettingsStore(conn)
    source = FakeTicketSource(cases)
    intake = Intake(
        source, queue, settings, bot_account_ids=BOTS, clock=lambda: T0 + timedelta(days=1)
    )
    return conn, queue, settings, source, intake


def _jobs(conn) -> list[tuple[str, str]]:  # type: ignore[no-untyped-def]
    return [(r["key"], r["revision"]) for r in conn.execute("SELECT key, revision FROM jobs")]


def test_poll_enqueues_each_revision_once() -> None:
    conn, _, settings, _, intake = _setup([_case("A-1", T0), _case("A-2", T0)])
    assert intake.poll_once() == 2
    assert intake.poll_once() == 0
    assert len(_jobs(conn)) == 2
    assert settings.get("intake.cursor.fake") is not None


NOW = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)


def _spy(source: FakeTicketSource) -> list[datetime]:
    seen: list[datetime] = []
    orig = source.poll

    def spy(since: datetime) -> list[str]:
        seen.append(since)
        return orig(since)

    source.poll = spy  # type: ignore[method-assign]
    return seen


def test_first_poll_backfill_none_uses_epoch() -> None:
    source = FakeTicketSource([_case("A-1", datetime(2001, 1, 1, tzinfo=UTC))])
    seen = _spy(source)
    conn = open_db(":memory:")
    intake = Intake(
        source, JobQueue(conn), SettingsStore(conn), bot_account_ids=BOTS, initial_lookback=None
    )
    assert intake.poll_once() == 1
    assert seen == [datetime(1970, 1, 1, tzinfo=UTC)]


def test_first_poll_defaults_to_24h_lookback_not_all_history() -> None:
    source = FakeTicketSource(
        [
            _case("OLD", NOW - timedelta(hours=25)),
            _case("ANCIENT", datetime(2001, 1, 1, tzinfo=UTC)),
            _case("NEW", NOW - timedelta(hours=1)),
        ]
    )
    seen = _spy(source)
    conn = open_db(":memory:")
    intake = Intake(
        source, JobQueue(conn), SettingsStore(conn), bot_account_ids=BOTS, clock=lambda: NOW
    )
    assert intake.poll_once() == 1
    assert seen == [NOW - timedelta(hours=24)]
    assert [k for k, _ in _jobs(conn)] == ["NEW"]


def test_first_poll_lookback_zero_polls_from_now() -> None:
    source = FakeTicketSource([_case("RECENT", NOW - timedelta(minutes=1))])
    seen = _spy(source)
    conn = open_db(":memory:")
    intake = Intake(
        source,
        JobQueue(conn),
        SettingsStore(conn),
        bot_account_ids=BOTS,
        initial_lookback=timedelta(0),
        clock=lambda: NOW,
    )
    assert intake.poll_once() == 0
    assert seen == [NOW]
    assert _jobs(conn) == []


def test_existing_cursor_ignores_initial_lookback() -> None:
    source = FakeTicketSource([_case("A-1", NOW - timedelta(days=10))])
    seen = _spy(source)
    conn = open_db(":memory:")
    settings = SettingsStore(conn)
    cursor = NOW - timedelta(days=10, minutes=1)
    settings.set("intake.cursor.fake", cursor.isoformat(), actor="test")
    intake = Intake(
        source,
        JobQueue(conn),
        settings,
        bot_account_ids=BOTS,
        initial_lookback=timedelta(0),
        clock=lambda: NOW,
    )
    assert intake.poll_once() == 1
    assert seen == [cursor - timedelta(minutes=5)]


def test_edit_enqueues_new_revision() -> None:
    conn, _, _, source, intake = _setup([_case("A-1", T0)])
    intake.poll_once()
    source.edit("A-1", body="changed")
    assert intake.poll_once() == 1
    assert len(_jobs(conn)) == 2


def test_own_note_does_not_enqueue() -> None:
    conn, _, _, source, intake = _setup([_case("A-1", T0)])
    intake.poll_once()
    source.post_internal_note(
        "A-1", Note(run_id="r1", title="Triage", sections=[NoteSection(heading="h", lines=["x"])])
    )
    assert source.get_case("A-1").updated > T0
    assert intake.poll_once() == 0
    assert len(_jobs(conn)) == 1


def test_overlap_window_catches_late_update() -> None:
    conn, _, settings, _, intake = _setup(
        [_case("OLD", T0 - timedelta(minutes=10)), _case("LATE", T0 - timedelta(minutes=2))]
    )
    settings.set("intake.cursor.fake", T0.isoformat(), actor="test")
    assert intake.poll_once() == 1
    assert [k for k, _ in _jobs(conn)] == ["LATE"]


def test_cursor_advances_to_max_updated() -> None:
    _, _, settings, _, intake = _setup([_case("A-1", T0), _case("A-2", T0 + timedelta(hours=1))])
    intake.poll_once()
    cursor = datetime.fromisoformat(settings.get("intake.cursor.fake") or "")
    assert cursor == T0 + timedelta(hours=1)


def test_revision_is_computed_on_raw_case() -> None:
    conn, _, _, source, intake = _setup([_case("A-1", T0)])
    intake.poll_once()
    expected = case_revision(source.get_case("A-1"), bot_account_ids=BOTS)
    assert _jobs(conn) == [("A-1", expected)]


def test_permanent_error_ticket_skipped_and_others_enqueued() -> None:
    conn, _, _, source, intake = _setup([_case("A-1", T0), _case("A-2", T0)])
    orig = source.get_case

    def flaky(key: str) -> Case:
        if key == "A-1":
            raise PermanentError("gone")
        return orig(key)

    source.get_case = flaky  # type: ignore[method-assign]
    assert intake.poll_once() == 1
    assert [k for k, _ in _jobs(conn)] == ["A-2"]


def test_equal_updated_both_enqueued() -> None:
    conn, _, _, _, intake = _setup([_case("A-1", T0), _case("A-2", T0)])
    assert intake.poll_once() == 2
    assert sorted(k for k, _ in _jobs(conn)) == ["A-1", "A-2"]


def test_cursor_never_moves_backwards() -> None:
    _, _, settings, _, intake = _setup([_case("A-1", T0 - timedelta(minutes=1))])
    settings.set("intake.cursor.fake", T0.isoformat(), actor="test")
    intake.poll_once()
    assert datetime.fromisoformat(settings.get("intake.cursor.fake") or "") == T0
