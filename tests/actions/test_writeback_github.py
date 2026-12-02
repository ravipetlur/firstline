import sqlite3
from datetime import UTC, datetime

import pytest

from firstline.actions.models import ActionProposal, Note, NoteSection, SlackMessage
from firstline.actions.writeback import Writeback, WriteOutcome
from firstline.autonomy import ActionKind, Mode
from firstline.case import Case, case_revision
from firstline.connectors.base import TicketReader
from firstline.connectors.fake import FAKE_BOT_ID, FakeNotifier, FakeTicketSource
from firstline.store import Job, JobQueue, SettingsStore, open_db

BOTS = frozenset({FAKE_BOT_ID})
KEY = "example-org/widget-api#7"


class NoReads:
    """A reader that fails the test if Writeback reads anything from it."""

    source = "github"

    def poll(self, since: datetime) -> list[str]:
        raise AssertionError("poll must not be called")

    def get_case(self, key: str) -> Case:
        raise AssertionError("get_case must not be called")


class Env:
    def __init__(
        self,
        mode: Mode,
        *,
        source_name: str = "github",
        reader: TicketReader | None = None,
        note_writers: bool = False,
    ) -> None:
        self.conn: sqlite3.Connection = open_db(":memory:")
        self.settings = SettingsStore(self.conn)
        self.queue = JobQueue(self.conn)
        self.source_name = source_name
        self.source = FakeTicketSource(
            [
                Case(
                    source=source_name,
                    key=KEY,
                    title="Crash on start",
                    body="It crashes",
                    status="open",
                    updated=datetime(2026, 1, 1, tzinfo=UTC),
                )
            ]
        )
        self.notifier = FakeNotifier()
        self.revision = case_revision(self.source.get_case(KEY), bot_account_ids=BOTS)
        self.queue.enqueue(source_name, KEY, self.revision)
        job = self.queue.claim("w1")
        assert job is not None
        self.job: Job = job
        self.wb = Writeback(
            self.conn,
            settings=self.settings,
            queue=self.queue,
            autonomy={k: mode for k in ActionKind},
            readers={source_name: reader if reader is not None else self.source},
            note_writers={source_name: self.source} if note_writers else {},
            notifier=self.notifier,
            slack_channel="#support",
            bot_account_ids=BOTS,
            originals=lambda _run: frozenset(),
            allowed_hosts=frozenset({"example.com"}),
        )

    def note(self, line: str = "Looks like a startup race") -> ActionProposal:
        return ActionProposal(
            kind=ActionKind.INTERNAL_NOTE,
            run_id="r1",
            source=self.source_name,
            key=KEY,
            revision=self.revision,
            note=Note(
                run_id="r1", title="Triage", sections=[NoteSection(heading="H", lines=[line])]
            ),
        )

    def slack(self) -> ActionProposal:
        return ActionProposal(
            kind=ActionKind.SLACK_MESSAGE,
            run_id="r1",
            source=self.source_name,
            key=KEY,
            revision=self.revision,
            slack=SlackMessage(text="New GitHub issue needs a look"),
        )

    def outbox(self) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM outbox ORDER BY id").fetchall()


@pytest.mark.parametrize("mode", [Mode.SHADOW, Mode.SUGGEST, Mode.AUTO])
def test_internal_note_refused_in_every_mode_but_off(mode: Mode) -> None:
    env = Env(mode)
    assert env.wb.submit(env.note(), job=env.job) == WriteOutcome.REFUSED_UNSUPPORTED
    rows = env.outbox()
    assert [r["outcome"] for r in rows] == [WriteOutcome.REFUSED_UNSUPPORTED.value]
    assert env.source.posted == []


def test_off_stays_off() -> None:
    env = Env(Mode.OFF)
    assert env.wb.submit(env.note(), job=env.job) == WriteOutcome.OFF


def test_refusal_reads_nothing() -> None:
    env = Env(Mode.AUTO, reader=NoReads())
    assert env.wb.submit(env.note(), job=env.job) == WriteOutcome.REFUSED_UNSUPPORTED


def test_kill_switch_still_refuses() -> None:
    env = Env(Mode.AUTO)
    env.settings.set_kill_switch(True, actor="test")
    assert env.wb.submit(env.note(), job=env.job) == WriteOutcome.REFUSED_UNSUPPORTED


def test_scrub_runs_first() -> None:
    env = Env(Mode.AUTO)
    assert env.wb.submit(env.note("ping @everyone"), job=env.job) == WriteOutcome.REFUSED_SCRUB


def test_constructor_rejects_note_writer_for_github() -> None:
    conn = open_db(":memory:")
    source = FakeTicketSource([])
    with pytest.raises(ValueError, match="github"):
        Writeback(
            conn,
            settings=SettingsStore(conn),
            queue=JobQueue(conn),
            autonomy={},
            readers={"github": source},
            note_writers={"github": source},
            notifier=None,
            slack_channel=None,
            bot_account_ids=BOTS,
            originals=lambda _run: frozenset(),
            allowed_hosts=frozenset(),
        )


class ExplodingWriter:
    def post_internal_note(self, *args: object, **kwargs: object) -> str:
        raise AssertionError("post_internal_note must not be called")

    def find_note_by_marker(self, *args: object, **kwargs: object) -> str | None:
        raise AssertionError("find_note_by_marker must not be called")


def test_writer_injected_after_construction_is_never_called() -> None:
    env = Env(Mode.AUTO)
    env.wb._note_writers["github"] = ExplodingWriter()  # type: ignore[assignment]  # pyright: ignore[reportPrivateUsage, reportArgumentType]
    assert env.wb.submit(env.note(), job=env.job) == WriteOutcome.REFUSED_UNSUPPORTED
    assert env.source.posted == []


def test_slack_message_still_written() -> None:
    env = Env(Mode.AUTO)
    assert env.wb.submit(env.slack(), job=env.job) == WriteOutcome.WRITTEN
    assert len(env.notifier.sent) == 1


def test_jira_like_source_unchanged() -> None:
    env = Env(Mode.SHADOW, source_name="fake", note_writers=True)
    assert env.wb.submit(env.note(), job=env.job) == WriteOutcome.SHADOWED


@pytest.mark.parametrize("mode", [Mode.SHADOW, Mode.SUGGEST, Mode.AUTO])
def test_investigation_note_refused_for_github_source(mode: Mode) -> None:
    """An investigation of a GitHub issue never posts to GitHub: step (3b) refuses the
    investigation note in every mode but off, before any read, fence or writer is touched."""
    env = Env(mode, reader=NoReads())
    env.wb._note_writers["github"] = ExplodingWriter()  # type: ignore[assignment]  # pyright: ignore[reportPrivateUsage, reportArgumentType]
    assert env.queue.enqueue("github", KEY, env.revision, "investigate")
    job = env.queue.claim("w2")
    assert job is not None and job.stage == "investigate"
    proposal = env.note("Likely cause is in the config loader").model_copy(
        update={"kind": ActionKind.INVESTIGATION_NOTE, "stage": "investigate"}
    )
    assert env.wb.submit(proposal, job=job) == WriteOutcome.REFUSED_UNSUPPORTED
    rows = env.outbox()
    assert [(r["kind"], r["stage"], r["outcome"]) for r in rows] == [
        ("investigation_note", "investigate", WriteOutcome.REFUSED_UNSUPPORTED.value)
    ]
    assert env.source.posted == []
    # The investigate stage's Slack message still goes out in auto (a real write re-reads the
    # ticket, so give Writeback the real reader back).
    if mode == Mode.AUTO:
        env.wb._readers["github"] = env.source  # pyright: ignore[reportPrivateUsage]
        msg = env.slack().model_copy(update={"stage": "investigate"})
        assert env.wb.submit(msg, job=job) == WriteOutcome.WRITTEN
        assert len(env.notifier.sent) == 1
