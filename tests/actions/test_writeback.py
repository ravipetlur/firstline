import json
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from firstline.actions.models import ActionProposal, Note, NoteSection, SlackMessage
from firstline.actions.writeback import Writeback, WriteOutcome
from firstline.autonomy import ActionKind, Mode
from firstline.case import Case, Comment, case_revision
from firstline.connectors.base import (
    NoteCapability,
    RetryableError,
    VisibilityNotConfirmedError,
)
from firstline.connectors.fake import FAKE_BOT_ID, FakeNotifier, FakeTicketSource
from firstline.store import Job, JobQueue, SettingsStore, open_db

BOTS = frozenset({FAKE_BOT_ID})
KEY = "SUP-1"


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 1, 1, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


class Env:
    def __init__(
        self,
        autonomy: dict[ActionKind, Mode] | None = None,
        capability: NoteCapability = NoteCapability.JSM_INTERNAL,
        notifier: FakeNotifier | None = None,
        slack_channel: str | None = "#support",
    ) -> None:
        self.conn: sqlite3.Connection = open_db(":memory:")
        self.clock = Clock()
        self.settings = SettingsStore(self.conn, clock=self.clock)
        self.queue = JobQueue(self.conn, clock=self.clock)
        self.source = FakeTicketSource(
            [
                Case(
                    source="fake",
                    key=KEY,
                    title="Printer down",
                    body="It is broken",
                    status="open",
                    updated=datetime(2026, 1, 1, tzinfo=UTC),
                    comments=[
                        Comment(
                            id="c1",
                            author_id="cust",
                            body="please help",
                            created=datetime(2026, 1, 1, tzinfo=UTC),
                        )
                    ],
                )
            ],
            capability=capability,
        )
        self.notifier = notifier if notifier is not None else FakeNotifier()
        self.revision = case_revision(self.source.get_case(KEY), bot_account_ids=BOTS)
        self.queue.enqueue("fake", KEY, self.revision)
        job = self.queue.claim("w1")
        assert job is not None
        self.job: Job = job
        self.wb = Writeback(
            self.conn,
            settings=self.settings,
            queue=self.queue,
            autonomy=autonomy if autonomy is not None else {k: Mode.AUTO for k in ActionKind},
            readers={"fake": self.source},
            note_writers={"fake": self.source},
            notifier=self.notifier,
            slack_channel=slack_channel,
            bot_account_ids=BOTS,
            originals=lambda _run: frozenset(),
            allowed_hosts=frozenset({"example.com"}),
        )

    def note(self, run_id: str = "r1", line: str = "Looks like a driver issue") -> ActionProposal:
        return ActionProposal(
            kind=ActionKind.INTERNAL_NOTE,
            run_id=run_id,
            source="fake",
            key=KEY,
            revision=self.revision,
            note=Note(
                run_id=run_id, title="Triage", sections=[NoteSection(heading="H", lines=[line])]
            ),
        )

    def outbox(self) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM outbox ORDER BY id").fetchall()

    def audit_events(self) -> list[str]:
        return [r["event"] for r in self.conn.execute("SELECT event FROM audit ORDER BY id")]


def test_default_shadow_writes_nothing() -> None:
    env = Env(autonomy={ActionKind.INTERNAL_NOTE: Mode.SHADOW})
    assert env.wb.submit(env.note(), job=env.job) == WriteOutcome.SHADOWED
    assert env.source.posted == []


def test_missing_autonomy_entry_is_off() -> None:
    env = Env(autonomy={})
    assert env.wb.submit(env.note(), job=env.job) == WriteOutcome.OFF
    assert env.source.posted == []


def test_suggest_mode_note_not_written() -> None:
    env = Env(autonomy={ActionKind.INTERNAL_NOTE: Mode.SUGGEST})
    assert env.wb.submit(env.note(), job=env.job) == WriteOutcome.SUGGESTED
    assert env.source.posted == []


def test_auto_writes_note_once() -> None:
    env = Env()
    assert env.wb.submit(env.note(), job=env.job) == WriteOutcome.WRITTEN
    assert env.wb.submit(env.note(), job=env.job) == WriteOutcome.ALREADY_WRITTEN
    assert len(env.source.posted) == 1


def test_public_comment_with_marker_does_not_block_write() -> None:
    env = Env()
    env.source.edit(
        KEY,
        comments=[
            Comment(
                id="c2",
                author_id="cust",
                body="hi\nfirstline:run=r1",
                created=datetime(2026, 1, 1, tzinfo=UTC),
                internal=False,
            )
        ],
    )
    new_rev = case_revision(env.source.get_case(KEY), bot_account_ids=BOTS)
    proposal = env.note().model_copy(update={"revision": new_rev})
    env.queue.enqueue("fake", KEY, new_rev)
    job = env.queue.claim("w1")
    assert job is not None
    assert env.wb.submit(proposal, job=job) == WriteOutcome.WRITTEN
    assert len(env.source.posted) == 1


def test_kill_switch_forces_shadow() -> None:
    env = Env()
    env.settings.set_kill_switch(True, actor="op")
    assert env.wb.submit(env.note(), job=env.job) == WriteOutcome.SHADOWED
    assert env.source.posted == []


def test_kill_switch_read_on_every_call() -> None:
    env = Env()
    env.settings.set_kill_switch(True, actor="op")
    assert env.wb.submit(env.note("r1"), job=env.job) == WriteOutcome.SHADOWED
    env.settings.set_kill_switch(False, actor="op")
    assert env.wb.submit(env.note("r2"), job=env.job) == WriteOutcome.WRITTEN
    env.settings.set_kill_switch(True, actor="op")
    assert env.wb.submit(env.note("r3"), job=env.job) == WriteOutcome.SHADOWED


def test_superseded_when_revision_changes_before_write() -> None:
    env = Env()
    proposal = env.note()
    env.source.edit(KEY, body="Actually it is the scanner")
    assert env.wb.submit(proposal, job=env.job) == WriteOutcome.SUPERSEDED
    assert env.source.posted == []


def test_refuses_stale_fence() -> None:
    env = Env()
    env.clock.now += timedelta(seconds=1000)
    assert env.wb.submit(env.note(), job=env.job) == WriteOutcome.REFUSED_STALE_FENCE
    assert env.source.posted == []


def test_refuses_stale_fence_after_reclaim() -> None:
    env = Env()
    env.clock.now += timedelta(seconds=1000)
    assert env.queue.claim("w2") is not None
    assert env.wb.submit(env.note(), job=env.job) == WriteOutcome.REFUSED_STALE_FENCE


def test_refuses_unsupported_capability() -> None:
    env = Env(capability=NoteCapability.UNSUPPORTED)
    assert env.wb.submit(env.note(), job=env.job) == WriteOutcome.REFUSED_UNSUPPORTED
    assert env.source.posted == []


def test_unknown_source_is_unsupported() -> None:
    env = Env()
    env.wb._readers = {}  # pyright: ignore[reportPrivateUsage]
    assert env.wb.submit(env.note(), job=env.job) == WriteOutcome.REFUSED_UNSUPPORTED


def test_scrub_violation_blocks_even_in_auto() -> None:
    env = Env()
    proposal = env.note(line="ping @channel and mail bob@acme.example")
    assert env.wb.submit(proposal, job=env.job) == WriteOutcome.REFUSED_SCRUB
    assert env.source.posted == []


def test_scrub_checked_before_kill_switch_and_mode() -> None:
    env = Env(autonomy={ActionKind.INTERNAL_NOTE: Mode.OFF})
    proposal = env.note(line="ping @channel")
    assert env.wb.submit(proposal, job=env.job) == WriteOutcome.REFUSED_SCRUB


def test_field_suggestion_never_written() -> None:
    env = Env()
    proposal = ActionProposal(
        kind=ActionKind.FIELD_SUGGESTION,
        run_id="r1",
        source="fake",
        key=KEY,
        revision=env.revision,
        payload={"priority": "high"},
    )
    assert env.wb.submit(proposal, job=env.job) == WriteOutcome.SUGGESTED
    assert env.source.posted == []
    assert env.notifier.sent == []


def test_field_suggestion_payload_is_scrubbed() -> None:
    env = Env()
    proposal = ActionProposal(
        kind=ActionKind.FIELD_SUGGESTION,
        run_id="r1",
        source="fake",
        key=KEY,
        revision=env.revision,
        payload={"owner": "<!channel>"},
    )
    assert env.wb.submit(proposal, job=env.job) == WriteOutcome.REFUSED_SCRUB


def slack(env: Env, text: str = "Ticket needs eyes", link: str | None = None) -> ActionProposal:
    return ActionProposal(
        kind=ActionKind.SLACK_MESSAGE,
        run_id="r1",
        source="fake",
        key=KEY,
        revision=env.revision,
        slack=SlackMessage(text=text, link=link),
    )


def test_slack_goes_through_writeback() -> None:
    env = Env()
    assert env.wb.submit(slack(env), job=env.job) == WriteOutcome.WRITTEN
    assert env.notifier.sent == [("#support", SlackMessage(text="Ticket needs eyes", link=None))]


def test_slack_link_is_scrubbed() -> None:
    env = Env()
    proposal = slack(env, link="https://evil.test/x")
    assert env.wb.submit(proposal, job=env.job) == WriteOutcome.REFUSED_SCRUB
    assert env.notifier.sent == []


def test_slack_allowed_link_ok() -> None:
    env = Env()
    assert env.wb.submit(slack(env, link="https://example.com/t/1"), job=env.job) == (
        WriteOutcome.WRITTEN
    )


def test_slack_without_channel_or_notifier_refused() -> None:
    env = Env(slack_channel=None)
    assert env.wb.submit(slack(env), job=env.job) == WriteOutcome.REFUSED_UNSUPPORTED
    assert env.notifier.sent == []


def test_slack_superseded_and_stale_fence() -> None:
    env = Env()
    proposal = slack(env)
    env.source.edit(KEY, title="changed")
    assert env.wb.submit(proposal, job=env.job) == WriteOutcome.SUPERSEDED
    env.clock.now += timedelta(seconds=1000)
    assert env.wb.submit(proposal, job=env.job) == WriteOutcome.REFUSED_STALE_FENCE
    assert env.notifier.sent == []


def test_kind_without_body_is_programming_error() -> None:
    env = Env()
    bad = env.note().model_copy(update={"note": None})
    with pytest.raises(ValueError):
        env.wb.submit(bad, job=env.job)
    bad_slack = slack(env).model_copy(update={"slack": None})
    with pytest.raises(ValueError):
        env.wb.submit(bad_slack, job=env.job)


def test_outbox_records_every_outcome() -> None:
    env = Env()
    env.wb.submit(env.note("r1"), job=env.job)  # WRITTEN
    env.wb.submit(env.note("r1"), job=env.job)  # ALREADY_WRITTEN
    env.wb.submit(env.note("r2", line="@channel"), job=env.job)  # REFUSED_SCRUB
    env.settings.set_kill_switch(True, actor="op")
    env.wb.submit(env.note("r3"), job=env.job)  # SHADOWED
    rows = env.outbox()
    assert [r["outcome"] for r in rows] == [
        "written",
        "already_written",
        "refused_scrub",
        "shadowed",
    ]
    assert rows[0]["external_id"] == "fake-note-1"
    assert rows[0]["mode"] == "auto"
    assert rows[3]["mode"] == "shadow"
    assert rows[0]["run_id"] == "r1" and rows[0]["kind"] == "internal_note"
    assert rows[0]["source"] == "fake" and rows[0]["key"] == KEY
    assert rows[0]["created_at"] and rows[0]["updated_at"]
    json.loads(rows[0]["payload_json"])
    assert env.audit_events().count("writeback.outcome") == 4


def test_scrub_refusal_does_not_persist_offending_text() -> None:
    env = Env()
    env.wb.submit(env.note(line="mail bob@acme.example"), job=env.job)
    row = env.outbox()[0]
    assert "bob@acme.example" not in row["payload_json"]
    detail = [r["detail_json"] for r in env.conn.execute("SELECT detail_json FROM audit")]
    assert all("bob@acme.example" not in d for d in detail)


class BoomWriter(FakeTicketSource):
    def post_internal_note(self, key: str, note: Note) -> str:
        raise RetryableError("boom")


def test_writer_exception_recorded_uncertain_and_reraised() -> None:
    env = Env()
    boom = BoomWriter(list(env.source._cases.values()))  # pyright: ignore[reportPrivateUsage]
    env.wb._note_writers = {"fake": boom}  # pyright: ignore[reportPrivateUsage]
    with pytest.raises(RetryableError):
        env.wb.submit(env.note(), job=env.job)
    assert env.outbox()[0]["outcome"] == "uncertain"
    assert "writeback.outcome" in env.audit_events()


def test_failure_before_claim_stays_error() -> None:
    env = Env()

    def bad_get_case(key: str) -> Case:
        raise RetryableError("read failed")

    env.source.get_case = bad_get_case  # type: ignore[method-assign]
    with pytest.raises(RetryableError):
        env.wb.submit(env.note(), job=env.job)
    assert env.outbox()[0]["outcome"] == "error"


class FlakyNotifier(FakeNotifier):
    def __init__(self) -> None:
        super().__init__()
        self.fail_next = True

    def post_message(self, channel: str, message: SlackMessage) -> str:
        if self.fail_next:
            self.fail_next = False
            raise RetryableError("timeout after accept")
        return super().post_message(channel, message)


def test_slack_post_failure_is_uncertain_and_never_reposted() -> None:
    notifier = FlakyNotifier()
    env = Env(notifier=notifier)
    with pytest.raises(RetryableError):
        env.wb.submit(slack(env), job=env.job)
    assert env.outbox()[0]["outcome"] == "uncertain"
    retry = slack(env).model_copy(update={"run_id": "r2"})
    assert env.wb.submit(retry, job=env.job) == WriteOutcome.UNCERTAIN
    assert notifier.sent == []
    assert env.outbox()[1]["outcome"] == "uncertain"


def test_note_post_failure_is_uncertain_and_never_reposted() -> None:
    env = Env()
    real = env.source.post_internal_note
    calls: list[str] = []

    def flaky(key: str, note: Note) -> str:
        calls.append(note.run_id)
        raise RetryableError("5xx after accept")

    env.source.post_internal_note = flaky  # type: ignore[method-assign]
    with pytest.raises(RetryableError):
        env.wb.submit(env.note("r1"), job=env.job)
    env.source.post_internal_note = real  # type: ignore[method-assign]
    assert env.wb.submit(env.note("r2"), job=env.job) == WriteOutcome.UNCERTAIN
    assert calls == ["r1"] and env.source.posted == []


def test_submit_refuses_open_transaction() -> None:
    env = Env()
    env.conn.execute("BEGIN")
    with pytest.raises(RuntimeError):
        env.wb.submit(env.note(), job=env.job)
    env.conn.execute("ROLLBACK")
    assert env.source.posted == []


# ---- fix round 1 -------------------------------------------------------------------


def test_same_note_with_new_run_id_posts_once() -> None:
    env = Env()
    assert env.wb.submit(env.note("r1"), job=env.job) == WriteOutcome.WRITTEN
    assert env.wb.submit(env.note("r2"), job=env.job) == WriteOutcome.ALREADY_WRITTEN
    assert len(env.source.posted) == 1
    assert env.outbox()[1]["external_id"] == env.outbox()[0]["external_id"]


def test_same_slack_with_new_run_id_posts_once() -> None:
    env = Env()
    first = slack(env)
    second = first.model_copy(update={"run_id": "r2"})
    assert env.wb.submit(first, job=env.job) == WriteOutcome.WRITTEN
    assert env.wb.submit(second, job=env.job) == WriteOutcome.ALREADY_WRITTEN
    assert len(env.notifier.sent) == 1


def _posting_row(env: Env, kind: ActionKind, run_id: str = "rx") -> None:
    env.conn.execute(
        "INSERT INTO outbox (run_id, kind, source, key, mode, outcome, payload_json)"
        " VALUES (?, ?, 'fake', ?, 'auto', 'posting', ?)",
        (run_id, kind.value, KEY, json.dumps({"revision": env.revision})),
    )


def test_posting_row_blocks_note_repost() -> None:
    env = Env()
    _posting_row(env, ActionKind.INTERNAL_NOTE)
    assert env.wb.submit(env.note("r2"), job=env.job) == WriteOutcome.UNCERTAIN
    assert env.source.posted == []
    assert "writeback.outcome" in env.audit_events()


def test_posting_row_blocks_slack_repost() -> None:
    env = Env()
    _posting_row(env, ActionKind.SLACK_MESSAGE)
    assert env.wb.submit(slack(env), job=env.job) == WriteOutcome.UNCERTAIN
    assert env.notifier.sent == []


def test_row_is_posting_while_post_in_flight() -> None:
    env = Env()
    seen: list[str] = []
    real = env.source.post_internal_note

    def spy(key: str, note: Note) -> str:
        seen.append(env.outbox()[-1]["outcome"])
        return real(key, note)

    env.source.post_internal_note = spy  # type: ignore[method-assign]
    env.wb.submit(env.note(), job=env.job)
    assert seen == ["posting"]


def test_audit_failure_after_post_still_records_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = Env()

    def boom(*_a: object, **_k: object) -> None:
        raise sqlite3.OperationalError("audit down")

    monkeypatch.setattr("firstline.actions.writeback.audit", boom)
    assert env.wb.submit(env.note(), job=env.job) == WriteOutcome.WRITTEN
    row = env.outbox()[0]
    assert row["outcome"] == "written" and row["external_id"] == "fake-note-1"
    assert len(env.source.posted) == 1


def test_proposal_must_match_job() -> None:
    env = Env()
    for update in ({"key": "SUP-9"}, {"source": "other"}, {"revision": "deadbeef"}):
        proposal = env.note().model_copy(update=update)
        assert env.wb.submit(proposal, job=env.job) == WriteOutcome.REFUSED_STALE_FENCE
    assert env.source.posted == []


def test_note_run_id_must_match_proposal_run_id() -> None:
    env = Env()
    bad = env.note("r1").model_copy(update={"run_id": "r2"})
    with pytest.raises(ValueError):
        env.wb.submit(bad, job=env.job)


def test_fence_rechecked_right_before_post() -> None:
    env = Env()
    real_find = env.source.find_note_by_marker

    def slow_find(key: str, marker: str) -> str | None:
        env.clock.now += timedelta(seconds=1000)  # lease expires during the network call
        return real_find(key, marker)

    env.source.find_note_by_marker = slow_find  # type: ignore[method-assign]
    assert env.wb.submit(env.note(), job=env.job) == WriteOutcome.REFUSED_STALE_FENCE
    assert env.source.posted == []


class _BrokenSettings:
    def kill_switch(self) -> bool:
        raise RuntimeError("settings exploded")

    def autonomy_mode(self, kind: ActionKind, default: Mode) -> Mode:
        return default


def test_any_kill_switch_exception_reads_as_on() -> None:
    env = Env()
    env.wb._settings = _BrokenSettings()  # type: ignore[assignment]  # pyright: ignore
    assert env.wb.submit(env.note(), job=env.job) == WriteOutcome.SHADOWED
    assert env.source.posted == []


def test_audited_error_text_is_truncated() -> None:
    env = Env()

    class Loud(FakeTicketSource):
        def post_internal_note(self, key: str, note: Note) -> str:
            raise RetryableError("x" * 5000)

    env.wb._note_writers = {"fake": Loud(list(env.source._cases.values()))}  # pyright: ignore
    with pytest.raises(RetryableError):
        env.wb.submit(env.note(), job=env.job)
    detail = env.conn.execute(
        "SELECT detail_json FROM audit WHERE event='writeback.outcome'"
    ).fetchone()["detail_json"]
    assert len(detail) < 600 and "x" * 201 not in detail and "x" * 200 in detail


class PublicWriter(FakeTicketSource):
    def post_internal_note(self, key: str, note: Note) -> str:
        raise VisibilityNotConfirmedError(f"{key}: public comment created (id=9)")


def test_visibility_not_confirmed_trips_kill_switch() -> None:
    env = Env()
    env.wb._note_writers = {  # pyright: ignore[reportPrivateUsage]
        "fake": PublicWriter(list(env.source._cases.values()))  # pyright: ignore[reportPrivateUsage]
    }
    assert env.settings.kill_switch() is False
    with pytest.raises(VisibilityNotConfirmedError):
        env.wb.submit(env.note(), job=env.job)
    assert env.outbox()[0]["outcome"] == "uncertain"
    assert env.settings.kill_switch() is True
    rows = env.conn.execute(
        "SELECT actor, detail_json FROM audit WHERE event='settings.set'"
    ).fetchall()
    assert [(r["actor"], json.loads(r["detail_json"])["value"]) for r in rows] == [
        ("writeback", "on")
    ]
    assert "writeback.kill_switch_tripped" in env.audit_events()
    # everything after is capped at shadow
    assert env.wb.submit(env.note(run_id="r2", line="other"), job=env.job) == WriteOutcome.SHADOWED


def test_other_writer_errors_do_not_trip_kill_switch() -> None:
    env = Env()
    boom = BoomWriter(list(env.source._cases.values()))  # pyright: ignore[reportPrivateUsage]
    env.wb._note_writers = {"fake": boom}  # pyright: ignore[reportPrivateUsage]
    with pytest.raises(RetryableError):
        env.wb.submit(env.note(), job=env.job)
    assert env.settings.kill_switch() is False
