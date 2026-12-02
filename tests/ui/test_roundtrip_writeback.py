"""Writeback, on its own connection, sees what the UI wrote at the next submit."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from starlette.testclient import TestClient

from firstline.actions.models import ActionProposal, Note, NoteSection
from firstline.actions.writeback import Writeback, WriteOutcome
from firstline.autonomy import ActionKind, Mode
from firstline.case import Case, case_revision
from firstline.connectors.fake import FAKE_BOT_ID, FakeNotifier, FakeTicketSource
from firstline.store import Job, JobQueue, SettingsStore, open_db

from .conftest import MakeClient

BOTS = frozenset({FAKE_BOT_ID})
KEY = "SUP-1"
Csrf = Callable[[TestClient], str]
AddReviews = Callable[..., list[int]]


class Env:
    def __init__(self, db: Path) -> None:
        self.conn = open_db(db)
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
            settings=SettingsStore(self.conn),
            queue=queue,
            autonomy={ActionKind.INTERNAL_NOTE: Mode.SHADOW},
            readers={"fake": self.source},
            note_writers={"fake": self.source},
            notifier=FakeNotifier(),
            slack_channel="#support",
            bot_account_ids=BOTS,
            originals=lambda _run: frozenset(),
            allowed_hosts=frozenset({"example.com"}),
        )
        self.runs = 0

    def submit(self) -> WriteOutcome:
        self.runs += 1
        run = f"r{self.runs}"
        proposal = ActionProposal(
            kind=ActionKind.INTERNAL_NOTE,
            run_id=run,
            source="fake",
            key=KEY,
            revision=self.revision,
            note=Note(
                run_id=run,
                title="Triage",
                sections=[NoteSection(heading="H", lines=[f"Driver {run}"])],
            ),
        )
        return self.wb.submit(proposal, job=self.job)


def test_writeback_sees_ui_mode_change(
    db: Path, make_client: MakeClient, csrf: Csrf, add_reviews: AddReviews
) -> None:
    env = Env(db)
    client = make_client(db)
    add_reviews(db, ActionKind.INTERNAL_NOTE, 40, 1)
    token = csrf(client)
    assert env.submit() == WriteOutcome.SHADOWED
    res = client.post(
        "/autonomy/internal_note", data={"mode": "auto", "csrf": token}, follow_redirects=False
    )
    assert res.status_code == 303
    assert env.submit() == WriteOutcome.WRITTEN
    res = client.post(
        "/autonomy/internal_note", data={"mode": "shadow", "csrf": token}, follow_redirects=False
    )
    assert res.status_code == 303
    assert env.submit() == WriteOutcome.SHADOWED
    assert len(env.source.posted) == 1
    env.conn.close()


def test_writeback_sees_ui_kill_switch(
    db: Path, make_client: MakeClient, csrf: Csrf, add_reviews: AddReviews
) -> None:
    env = Env(db)
    client = make_client(db)
    add_reviews(db, ActionKind.INTERNAL_NOTE, 40, 1)
    token = csrf(client)
    client.post(
        "/autonomy/internal_note", data={"mode": "auto", "csrf": token}, follow_redirects=False
    )
    headers = {"Accept": "application/json", "X-CSRF-Token": token}
    assert client.post("/kill", data={"state": "on"}, headers=headers).status_code == 200
    assert env.submit() == WriteOutcome.SHADOWED
    res = client.post("/kill", data={"state": "off", "confirm": "resume"}, headers=headers)
    assert res.status_code == 200
    assert env.submit() == WriteOutcome.WRITTEN
    env.conn.close()
