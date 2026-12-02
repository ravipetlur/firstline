"""Writeback reads autonomy modes from settings at write time (fail closed)."""

import sqlite3
from datetime import UTC, datetime

from firstline.actions.models import ActionProposal, Note, NoteSection
from firstline.actions.writeback import Writeback, WriteOutcome
from firstline.autonomy import ActionKind, Mode
from firstline.case import Case, case_revision
from firstline.connectors.fake import FAKE_BOT_ID, FakeNotifier, FakeTicketSource
from firstline.store import Job, JobQueue, SettingsStore, open_db
from firstline.store.settings import autonomy_key

BOTS = frozenset({FAKE_BOT_ID})
KEY = "SUP-1"


class Env:
    def __init__(self, config: Mode, *, config_kill_switch: bool = False) -> None:
        self.conn: sqlite3.Connection = open_db(":memory:")
        self.settings = SettingsStore(self.conn)
        queue = JobQueue(self.conn)
        self.source = FakeTicketSource(
            [
                Case(
                    source="fake",
                    key=KEY,
                    title="Printer down",
                    body="It is broken",
                    status="open",
                    updated=datetime(2026, 1, 1, tzinfo=UTC),
                )
            ]
        )
        self.revision = case_revision(self.source.get_case(KEY), bot_account_ids=BOTS)
        queue.enqueue("fake", KEY, self.revision)
        job = queue.claim("w1")
        assert job is not None
        self.job: Job = job
        self.wb = Writeback(
            self.conn,
            settings=self.settings,
            queue=queue,
            autonomy={ActionKind.INTERNAL_NOTE: config, ActionKind.DRAFT_PR: Mode.AUTO},
            readers={"fake": self.source},
            note_writers={"fake": self.source},
            notifier=FakeNotifier(),
            slack_channel="#support",
            bot_account_ids=BOTS,
            originals=lambda _run: frozenset(),
            allowed_hosts=frozenset({"example.com"}),
            config_kill_switch=config_kill_switch,
        )

    def note(self) -> ActionProposal:
        return ActionProposal(
            kind=ActionKind.INTERNAL_NOTE,
            run_id="r1",
            source="fake",
            key=KEY,
            revision=self.revision,
            note=Note(
                run_id="r1", title="Triage", sections=[NoteSection(heading="H", lines=["Driver"])]
            ),
        )


def test_settings_override_promotes_to_auto_and_writes() -> None:
    env = Env(Mode.SHADOW)
    env.settings.set_autonomy(ActionKind.INTERNAL_NOTE, Mode.AUTO, actor="ui:maya")
    assert env.wb.submit(env.note(), job=env.job) == WriteOutcome.WRITTEN
    assert len(env.source.posted) == 1


def test_settings_override_demotes() -> None:
    env = Env(Mode.AUTO)
    env.settings.set_autonomy(ActionKind.INTERNAL_NOTE, Mode.SHADOW, actor="ui:maya")
    assert env.wb.submit(env.note(), job=env.job) == WriteOutcome.SHADOWED
    assert env.source.posted == []


def test_settings_override_still_capped() -> None:
    env = Env(Mode.SHADOW)
    env.settings.set("autonomy.draft_pr", "auto", actor="t")
    proposal = ActionProposal(
        kind=ActionKind.DRAFT_PR,
        run_id="r1",
        source="fake",
        key=KEY,
        revision=env.revision,
        payload={"title": "fix"},
    )
    env.wb.submit(proposal, job=env.job)
    row = env.conn.execute("SELECT mode FROM outbox").fetchone()
    assert row["mode"] == "shadow"
    assert env.source.posted == []


def test_field_suggestion_auto_override_is_read_and_capped_at_suggest() -> None:
    env = Env(Mode.SHADOW)
    env.settings.set(autonomy_key(ActionKind.FIELD_SUGGESTION), "auto", actor="t")
    proposal = ActionProposal(
        kind=ActionKind.FIELD_SUGGESTION,
        run_id="r1",
        source="fake",
        key=KEY,
        revision=env.revision,
        payload={"priority": "high"},
    )
    # SHADOWED would mean the override was ignored; WRITTEN would mean it was not capped.
    assert env.wb.submit(proposal, job=env.job) == WriteOutcome.SUGGESTED
    assert env.source.posted == []


def test_config_kill_switch_caps_settings_override() -> None:
    env = Env(Mode.AUTO, config_kill_switch=True)
    env.settings.set_autonomy(ActionKind.INTERNAL_NOTE, Mode.AUTO, actor="ui:maya")
    assert env.wb.submit(env.note(), job=env.job) == WriteOutcome.SHADOWED
    assert env.source.posted == []


def test_invalid_override_reads_as_shadow() -> None:
    env = Env(Mode.AUTO)
    env.settings.set(autonomy_key(ActionKind.INTERNAL_NOTE), "turbo", actor="t")
    assert env.wb.submit(env.note(), job=env.job) == WriteOutcome.SHADOWED
    assert env.source.posted == []
