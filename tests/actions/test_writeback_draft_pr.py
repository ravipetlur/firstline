import json
import sqlite3
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from firstline.actions.models import ActionProposal
from firstline.actions.writeback import Writeback, WriteOutcome
from firstline.autonomy import ActionKind, Mode
from firstline.case import Case, case_revision
from firstline.connectors.base import PermanentError, RetryableError
from firstline.connectors.code.catalog import FixRepoSpec
from firstline.connectors.fake import FAKE_BOT_ID, FakeNotifier, FakeTicketSource
from firstline.ports.codehost import (
    Change,
    FileChange,
    Hunk,
    NotSentError,
    OpenedPr,
    PullRequestDraft,
)
from firstline.store import Job, JobQueue, SettingsStore, open_db
from firstline.store.db import iso
from firstline.store.fixes import FixStatus, FixStore
from firstline.store.reviews import ReviewStore

BOTS = frozenset({FAKE_BOT_ID})
KEY = "SUP-1"
REPO = "web"
NOW = datetime(2026, 12, 3, 10, 0, tzinfo=UTC)
BASE = "a" * 40


class FakeCodeHost:
    def __init__(self) -> None:
        self.found: OpenedPr | None = None
        self.fail: BaseException | None = None
        self.opened: list[PullRequestDraft] = []
        self.calls: list[str] = []  # "find" and "open", in order

    def find_pr(self, draft: PullRequestDraft) -> OpenedPr | None:
        self.calls.append("find")
        return self.found

    def open_draft_pr(self, draft: PullRequestDraft) -> OpenedPr:
        self.calls.append("open")
        if self.fail is not None:
            raise self.fail
        self.opened.append(draft)
        return OpenedPr(number=7, url="https://github.example.com/acme/web/pull/7", head="h")


def _draft(
    title: str = "Fix the null check",
    body: str = "Guards the empty list.",
    branch: str = "firstline/sup-1-abcd1234",
) -> PullRequestDraft:
    return PullRequestDraft(
        repo=REPO,
        upstream="acme/web",
        fork="firstline-bot/web",
        base_branch="main",
        branch=branch,
        title=title,
        body=body,
        change=Change(
            repo=REPO,
            base_commit=BASE,
            files=[
                FileChange(
                    path="src/a.py",
                    action="modify",
                    hunks=[Hunk(start=1, old=["x = 1"], new=["x = 2"])],
                )
            ],
        ),
        marker="firstline:fix=r1",
    )


def _fix_repo(cap: int = 3) -> FixRepoSpec:
    return FixRepoSpec(
        daily_pr_cap=cap,
        github="acme/web",
        fork="firstline-bot/web",
        image="example.com/acme/test:1",
        test_command=("pytest",),
    )


EVIDENCE = "evidence"  # the stage of the rows `clear_bar` seeds (left out of `Env.outbox`)


def clear_bar(conn: sqlite3.Connection, useful: int = 80, wrong: int = 0) -> None:
    """Reviewed `draft_pr` proposals for other tickets, `useful` of them useful: 80 of 80
    clears the default 0.95 bar, which `auto` needs."""
    store = ReviewStore(conn, clock=lambda: NOW)
    for i in range(useful + wrong):
        cur = conn.execute(
            "INSERT INTO outbox (run_id, kind, source, key, stage, outcome, payload_json,"
            " created_at, updated_at) VALUES ('ev', 'draft_pr', 'fake', ?, ?, 'suggested',"
            ' \'{"revision": "ev"}\', ?, ?)',
            (f"EV-{i}", EVIDENCE, iso(NOW), iso(NOW)),
        )
        assert cur.lastrowid is not None
        store.add(cur.lastrowid, "useful" if i < useful else "wrong", reviewer="maya")


class Env:
    def __init__(
        self,
        mode: Mode = Mode.AUTO,
        *,
        approvers: frozenset[str] = frozenset({"maya"}),
        spec_status: FixStatus | None = FixStatus.BUILT,
        code_host: bool = True,
        repos: bool = True,
        cap: int = 3,
        evidence: bool = True,
    ) -> None:
        """`evidence`: in `auto`, seed reviews that clear the bar (auto acts as suggest
        below it)."""
        self.conn: sqlite3.Connection = open_db(":memory:")
        if mode is Mode.AUTO and evidence:
            clear_bar(self.conn)
        self.settings = SettingsStore(self.conn, clock=lambda: NOW)
        self.queue = JobQueue(self.conn, clock=lambda: NOW)
        self.fixes = FixStore(self.conn, clock=lambda: NOW)
        self.source = FakeTicketSource(
            [
                Case(
                    source="fake",
                    key=KEY,
                    title="Crash",
                    body="It crashes",
                    status="open",
                    updated=NOW,
                    comments=[],
                )
            ]
        )
        self.host = FakeCodeHost()
        self.revision = case_revision(self.source.get_case(KEY), bot_account_ids=BOTS)
        self.spec_id: int | None = None
        if spec_status is not None:
            self.spec_id = self.fixes.add(
                source="fake",
                key=KEY,
                revision=self.revision,
                run_id="r1",
                repo=REPO,
                status=spec_status,
                spec={"title": "fix"},
            )
        self.wb = Writeback(
            self.conn,
            settings=self.settings,
            queue=self.queue,
            autonomy={ActionKind.DRAFT_PR: mode},
            readers={"fake": self.source},
            note_writers={"fake": self.source},
            notifier=FakeNotifier(),
            slack_channel="#support",
            bot_account_ids=BOTS,
            originals=lambda _run: frozenset(),
            allowed_hosts=frozenset({"example.com"}),
            clock=lambda: NOW,
            code_host=self.host if code_host else None,
            fix_repos={REPO: _fix_repo(cap)} if repos else {},
            fixes=self.fixes,
            approvers=approvers,
        )

    def job(self, stage: str = "fix_pr") -> Job:
        self.queue.enqueue("fake", KEY, self.revision, stage=stage)
        job = self.queue.claim("w1")
        assert job is not None and job.stage == stage
        return job

    def proposal(
        self, draft: PullRequestDraft | None = None, *, stage: str = "fix_pr", **payload: str
    ) -> ActionProposal:
        return ActionProposal(
            kind=ActionKind.DRAFT_PR,
            run_id="r1",
            source="fake",
            key=KEY,
            revision=self.revision,
            stage=stage,
            pr=draft or _draft(),
            payload=payload,
        )

    def outbox(self) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM outbox WHERE stage != ? ORDER BY id", (EVIDENCE,)
        ).fetchall()

    def spec(self) -> Any:
        assert self.spec_id is not None
        row = self.fixes.get(self.spec_id)
        assert row is not None
        return row


def test_draft_pr_shadow_by_default_nothing_sent() -> None:
    env = Env(Mode.SHADOW)
    assert env.wb.submit(env.proposal(), job=env.job()) == WriteOutcome.SHADOWED
    assert env.host.opened == []
    spec = env.spec()
    assert spec.status is FixStatus.BUILT
    assert spec.outbox_id == env.outbox()[0]["id"]


def test_draft_pr_auto_opens_and_marks_spec_opened() -> None:
    env = Env()
    assert env.wb.submit(env.proposal(), job=env.job()) == WriteOutcome.WRITTEN
    assert [d.branch for d in env.host.opened] == ["firstline/sup-1-abcd1234"]
    row = env.outbox()[0]
    assert row["outcome"] == "written"
    assert row["external_id"] == "https://github.example.com/acme/web/pull/7"
    spec = env.spec()
    assert spec.status is FixStatus.OPENED
    assert spec.outbox_id == row["id"]


def test_draft_pr_suggest_without_approval_is_suggested() -> None:
    env = Env(Mode.SUGGEST)
    assert env.wb.submit(env.proposal(), job=env.job("fix_build")) == WriteOutcome.SUGGESTED
    assert env.host.opened == []
    assert env.spec().outbox_id == env.outbox()[0]["id"]
    assert env.spec().status is FixStatus.BUILT


def _suggest_then_approve(env: Env, approver: str = "maya") -> int:
    env.wb.submit(env.proposal(), job=env.job("fix_build"))
    oid = int(env.outbox()[0]["id"])
    env.fixes.approve_pr(oid, approver, env.queue)
    return oid


def test_draft_pr_suggest_with_current_approver_opens() -> None:
    env = Env(Mode.SUGGEST)
    oid = _suggest_then_approve(env)
    out = env.wb.submit(env.proposal(suggested_outbox_id=str(oid)), job=env.job("fix_pr"))
    assert out == WriteOutcome.WRITTEN
    assert len(env.host.opened) == 1
    assert env.spec().status is FixStatus.OPENED


def test_draft_pr_suggest_removed_approver_refused() -> None:
    env = Env(Mode.SUGGEST, approvers=frozenset({"omar"}))  # maya is no longer an approver
    oid = _suggest_then_approve(env, "maya")
    out = env.wb.submit(env.proposal(suggested_outbox_id=str(oid)), job=env.job("fix_pr"))
    assert out == WriteOutcome.SUGGESTED
    assert env.host.opened == []
    assert env.spec().status is FixStatus.BUILT


def _approved_row(env: Env, *, key: str = KEY, revision: str | None = None) -> int:
    """An approved suggested draft_pr row, optionally for another ticket or revision."""
    other = env.proposal().model_copy(update={"key": key, "revision": revision or env.revision})
    cur = env.conn.execute(
        "INSERT INTO outbox (kind, source, key, outcome, payload_json) VALUES"
        " ('draft_pr', 'fake', ?, 'suggested', ?)",
        (key, other.model_dump_json()),
    )
    assert cur.lastrowid is not None
    spec = env.fixes.add(
        source="fake",
        key=key,
        revision=other.revision,
        run_id="r9",
        repo=REPO,
        status=FixStatus.BUILT,
        spec={},
    )
    env.fixes.set_outbox(spec, cur.lastrowid)
    env.fixes.approve_pr(cur.lastrowid, "maya", env.queue)
    return cur.lastrowid


def test_draft_pr_suggest_ignores_rows_of_another_ticket_or_revision_or_bad_id() -> None:
    env = Env(Mode.SUGGEST)
    ids = [
        str(_approved_row(env, key="SUP-2")),
        str(_approved_row(env, revision="other-revision")),
        "999",
        "abc",
        "",
        "\u0661",  # a non-ASCII digit
    ]
    for bad in ids:
        env.conn.execute("DELETE FROM jobs WHERE stage='fix_pr' AND key=?", (KEY,))
        out = env.wb.submit(env.proposal(suggested_outbox_id=bad), job=env.job("fix_pr"))
        assert out == WriteOutcome.SUGGESTED, bad
    assert env.host.opened == []


def test_draft_pr_suggest_changed_content_under_an_approval_refused() -> None:
    env = Env(Mode.SUGGEST)
    oid = _suggest_then_approve(env)
    for changed in (
        _draft(body="A different body"),
        _draft().model_copy(
            update={
                "change": _draft().change.model_copy(
                    update={"files": [FileChange(path="src/b.py", action="create", hunks=[])]}
                )
            }
        ),
    ):
        env.conn.execute("DELETE FROM jobs WHERE stage='fix_pr'")
        p = env.proposal(changed, suggested_outbox_id=str(oid))
        assert env.wb.submit(p, job=env.job("fix_pr")) == WriteOutcome.REFUSED_NOT_APPROVED
    assert env.host.opened == []


def test_draft_pr_suggest_resubmission_after_retryable_error_still_opens() -> None:
    env = Env(Mode.SUGGEST)
    oid = _suggest_then_approve(env)
    env.host.fail = NotSentError("rate limited", retryable=True)
    job = env.job("fix_pr")
    with pytest.raises(RetryableError):
        env.wb.submit(env.proposal(suggested_outbox_id=str(oid)), job=job)
    assert env.spec().outbox_id == oid  # still the approved row
    env.host.fail = None
    again = env.proposal(suggested_outbox_id=str(env.spec().outbox_id))
    assert env.wb.submit(again, job=job) == WriteOutcome.WRITTEN
    assert env.spec().status is FixStatus.OPENED


def test_draft_pr_wrong_targets_refused() -> None:
    for update in (
        {"upstream": "evil/web"},
        {"fork": "someone/web"},
        {"repo": "other"},
    ):
        env = Env()
        if "repo" in update:
            env.wb._fix_repos = {"other": _fix_repo(), REPO: _fix_repo()}  # type: ignore[attr-defined]
        p = env.proposal(_draft().model_copy(update=update))
        assert env.wb.submit(p, job=env.job()) == WriteOutcome.REFUSED_NOT_APPROVED, update
        assert env.host.opened == []


def test_draft_pr_targets_match_case_insensitively() -> None:
    env = Env()
    p = env.proposal(_draft().model_copy(update={"upstream": "ACME/Web"}))
    assert env.wb.submit(p, job=env.job()) == WriteOutcome.WRITTEN


def test_draft_pr_retry_after_crash_marks_spec_opened_and_not_capped() -> None:
    env = Env(cap=1)
    job = env.job()
    assert env.wb.submit(env.proposal(), job=job) == WriteOutcome.WRITTEN
    # simulate a crash between the written row and the spec transition
    env.fixes.transition(env.spec().id, FixStatus.BUILT, expect={FixStatus.OPENED})
    assert env.wb.submit(env.proposal(), job=job) == WriteOutcome.ALREADY_WRITTEN
    assert env.spec().status is FixStatus.OPENED
    assert len(env.host.opened) == 1


def test_draft_pr_uncertain_and_posting_rows_count_toward_the_cap() -> None:
    env = Env()
    for i, outcome in enumerate(("uncertain", "posting", "written")):
        env.conn.execute(
            "INSERT INTO outbox (kind, source, key, outcome, payload_json, created_at, updated_at)"
            " VALUES ('draft_pr', 'fake', ?, ?, '{\"pr\": {\"repo\": \"web\"}}', ?, ?)",
            (f"OLD-{i}", outcome, "2026-12-03T01:00:00.000000Z", "2026-12-03T01:00:00.000000Z"),
        )
    assert env.wb.submit(env.proposal(), job=env.job()) == WriteOutcome.REFUSED_CAP
    assert env.host.opened == []


def test_draft_pr_not_sent_error_audited_once() -> None:
    env = Env()
    env.host.fail = NotSentError("fork missing")
    with pytest.raises(PermanentError):
        env.wb.submit(env.proposal(), job=env.job())
    n = env.conn.execute("SELECT COUNT(*) AS n FROM audit WHERE event='writeback.outcome'")
    assert n.fetchone()["n"] == 1


def test_draft_pr_daily_cap() -> None:
    env = Env()
    for i in range(3):
        env.conn.execute(
            "INSERT INTO outbox (kind, source, key, outcome, payload_json, created_at, updated_at)"
            " VALUES ('draft_pr', 'fake', ?, 'written', '{\"pr\": {\"repo\": \"web\"}}', ?, ?)",
            (f"OLD-{i}", "2026-12-03T01:00:00.000000Z", "2026-12-03T01:00:00.000000Z"),
        )
    assert env.wb.submit(env.proposal(), job=env.job()) == WriteOutcome.REFUSED_CAP
    assert env.host.opened == []
    assert env.spec().status is FixStatus.BUILT


def test_draft_pr_cap_counts_only_today_and_only_this_repo() -> None:
    env = Env()
    rows = [
        ("web", "2026-12-02T23:00:00.000000Z"),  # yesterday
        ("other", "2026-12-03T01:00:00.000000Z"),  # another repo
        ("other", "2026-12-03T02:00:00.000000Z"),
        ("web", "2026-12-03T03:00:00.000000Z"),
        ("web", "2026-12-03T04:00:00.000000Z"),
    ]
    for i, (repo, at) in enumerate(rows):
        env.conn.execute(
            "INSERT INTO outbox (kind, source, key, outcome, payload_json, created_at, updated_at)"
            " VALUES ('draft_pr', 'fake', ?, 'written', ?, ?, ?)",
            (f"OLD-{i}", f'{{"pr": {{"repo": "{repo}"}}}}', at, at),
        )
    assert env.wb.submit(env.proposal(), job=env.job()) == WriteOutcome.WRITTEN


def test_draft_pr_spec_not_built_refused() -> None:
    for status in (FixStatus.PENDING, FixStatus.OPENED, None):
        env = Env(spec_status=status)
        out = env.wb.submit(env.proposal(), job=env.job())
        assert out == WriteOutcome.REFUSED_NOT_APPROVED
        assert env.host.opened == []


def test_draft_pr_unsupported_without_code_host_or_fix_block() -> None:
    for env in (Env(code_host=False), Env(repos=False)):
        assert env.wb.submit(env.proposal(), job=env.job()) == WriteOutcome.REFUSED_UNSUPPORTED
        assert env.host.opened == []


def test_draft_pr_kill_switch_shadows() -> None:
    env = Env()
    env.settings.set_kill_switch(True, actor="test")
    assert env.wb.submit(env.proposal(), job=env.job()) == WriteOutcome.SHADOWED
    assert env.host.opened == []


def test_draft_pr_scrub_refuses_email_in_body() -> None:
    env = Env()
    p = env.proposal(_draft(body="Reported by jane.doe@acme.example"))
    assert env.wb.submit(p, job=env.job()) == WriteOutcome.REFUSED_SCRUB
    assert env.host.opened == []


def test_draft_pr_scrub_refuses_email_in_title() -> None:
    env = Env()
    p = env.proposal(_draft(title="Fix for jane.doe@acme.example"))
    assert env.wb.submit(p, job=env.job()) == WriteOutcome.REFUSED_SCRUB
    assert env.host.opened == []


def test_draft_pr_scrub_refuses_email_in_branch() -> None:
    env = Env()
    p = env.proposal(_draft(branch="firstline/jane.doe@acme.example"))
    assert env.wb.submit(p, job=env.job()) == WriteOutcome.REFUSED_SCRUB
    assert env.host.opened == []


def test_draft_pr_ticket_edit_does_not_supersede() -> None:
    env = Env()
    job = env.job()
    env.source.edit(KEY, body="The customer changed their mind")
    assert env.wb.submit(env.proposal(), job=job) == WriteOutcome.WRITTEN
    assert len(env.host.opened) == 1


def test_draft_pr_stale_fence_refused() -> None:
    env = Env()
    job = env.job()
    env.conn.execute("UPDATE jobs SET lease_expires_at='2000-01-01T00:00:00.000000Z'")
    assert env.wb.submit(env.proposal(), job=job) == WriteOutcome.REFUSED_STALE_FENCE
    assert env.host.opened == []


def test_draft_pr_already_open_found() -> None:
    env = Env()
    env.host.found = OpenedPr(number=3, url="https://github.example.com/acme/web/pull/3", head="h")
    assert env.wb.submit(env.proposal(), job=env.job()) == WriteOutcome.ALREADY_WRITTEN
    assert env.host.opened == []
    assert env.spec().status is FixStatus.OPENED
    assert env.outbox()[0]["external_id"].endswith("/pull/3")


def test_draft_pr_error_after_send_uncertain_not_retried() -> None:
    env = Env()
    env.host.fail = RuntimeError("connection reset after send")
    with pytest.raises(RuntimeError):
        env.wb.submit(env.proposal(), job=env.job())
    assert env.outbox()[0]["outcome"] == "uncertain"
    assert env.spec().status is FixStatus.BUILT
    assert env.spec().outbox_id == env.outbox()[0]["id"]
    # A later attempt, even from another stage, never calls the host again while the earlier
    # one may still land: it waits until 10 minutes after it.
    env.host.fail = None
    with pytest.raises(RetryableError, match="uncertain") as found:
        env.wb.submit(env.proposal(stage="again"), job=env.job("again"))
    assert found.value.retry_at == NOW + timedelta(minutes=10)
    assert env.host.opened == []
    assert env.spec().status is FixStatus.BUILT
    assert [r["outcome"] for r in env.outbox()] == ["uncertain", "error"]


def _unsettled(env: Env, outcome: str, at: datetime) -> int:
    """An earlier attempt at this revision's PR that may have reached the host."""
    cur = env.conn.execute(
        "INSERT INTO outbox (run_id, kind, source, key, stage, outcome, payload_json,"
        " created_at, updated_at) VALUES ('r0', 'draft_pr', 'fake', ?, 'fix_build', ?, ?, ?, ?)",
        (KEY, outcome, env.proposal(stage="fix_build").model_dump_json(), iso(at), iso(at)),
    )
    assert cur.lastrowid is not None
    return cur.lastrowid


@pytest.mark.parametrize("outcome", ["uncertain", "posting"])
def test_draft_pr_unsettled_attempt_found_on_the_host_is_already_written(outcome: str) -> None:
    env = Env()
    _unsettled(env, outcome, NOW - timedelta(minutes=1))
    env.host.found = OpenedPr(number=3, url="https://github.example.com/acme/web/pull/3", head="h")
    assert env.wb.submit(env.proposal(), job=env.job()) == WriteOutcome.ALREADY_WRITTEN
    assert env.host.opened == []
    spec = env.spec()
    assert spec.status is FixStatus.OPENED
    assert env.outbox()[-1]["external_id"].endswith("/pull/3")


@pytest.mark.parametrize("outcome", ["uncertain", "posting"])
def test_draft_pr_old_unsettled_attempt_not_on_the_host_gets_one_fresh_attempt(
    outcome: str,
) -> None:
    env = Env()
    old = _unsettled(env, outcome, NOW - timedelta(minutes=11))
    assert env.wb.submit(env.proposal(), job=env.job()) == WriteOutcome.WRITTEN
    assert len(env.host.opened) == 1
    assert env.spec().status is FixStatus.OPENED
    row = env.conn.execute("SELECT outcome FROM outbox WHERE id=?", (old,)).fetchone()
    assert row["outcome"] == "error"
    resolved = [
        json.loads(r["detail_json"])
        for r in env.conn.execute(
            "SELECT detail_json FROM audit WHERE event='writeback.outcome'"
        ).fetchall()
    ]
    assert {"outbox_id": old, "outcome": "error", "error": "not found on GitHub"}.items() <= (
        resolved[0].items()
    )


@pytest.mark.parametrize("outcome", ["uncertain", "posting"])
def test_draft_pr_recent_unsettled_attempt_not_on_the_host_waits(outcome: str) -> None:
    env = Env()
    at = NOW - timedelta(minutes=4)
    old = _unsettled(env, outcome, at)
    with pytest.raises(RetryableError) as found:
        env.wb.submit(env.proposal(), job=env.job())
    assert found.value.retry_at == at + timedelta(minutes=10)
    assert env.host.opened == []
    assert env.spec().status is FixStatus.BUILT
    row = env.conn.execute("SELECT outcome FROM outbox WHERE id=?", (old,)).fetchone()
    assert row["outcome"] == outcome  # untouched: it may still land
    # The waiting attempt is no uncertain write of its own: it never counts toward the cap.
    assert env.outbox()[-1]["outcome"] == "error"


def test_draft_pr_fresh_attempt_after_an_old_unsettled_one_still_obeys_the_cap() -> None:
    env = Env(cap=1)
    _unsettled(env, "uncertain", NOW - timedelta(minutes=30))
    env.conn.execute(
        "INSERT INTO outbox (kind, source, key, outcome, payload_json, created_at, updated_at)"
        " VALUES ('draft_pr', 'fake', 'OLD-1', 'written', '{\"pr\": {\"repo\": \"web\"}}', ?, ?)",
        (iso(NOW), iso(NOW)),
    )
    assert env.wb.submit(env.proposal(), job=env.job()) == WriteOutcome.REFUSED_CAP
    assert env.host.opened == []


def test_draft_pr_not_sent_error_is_error_and_permanent() -> None:
    env = Env()
    env.host.fail = NotSentError("fork missing")
    with pytest.raises(PermanentError, match="fork missing"):
        env.wb.submit(env.proposal(), job=env.job())
    assert env.outbox()[0]["outcome"] == "error"
    assert env.spec().status is FixStatus.BUILT


def test_draft_pr_not_sent_error_retryable_raises_retryable() -> None:
    env = Env()
    env.host.fail = NotSentError("rate limited", retryable=True)
    job = env.job()
    with pytest.raises(RetryableError, match="rate limited"):
        env.wb.submit(env.proposal(), job=job)
    assert env.outbox()[0]["outcome"] == "error"
    # an error row does not block the retry
    env.host.fail = None
    assert env.wb.submit(env.proposal(), job=job) == WriteOutcome.WRITTEN


def test_draft_pr_set_outbox_failure_refuses_without_sending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = Env()
    monkeypatch.setattr(env.fixes, "set_outbox", lambda *_a: False)
    assert env.wb.submit(env.proposal(), job=env.job()) == WriteOutcome.REFUSED_NOT_APPROVED
    assert env.host.opened == []


def test_draft_pr_proposal_requires_pr() -> None:
    env = Env()
    p = ActionProposal(
        kind=ActionKind.DRAFT_PR, run_id="r1", source="fake", key=KEY, revision=env.revision
    )
    with pytest.raises(ValueError, match="DRAFT_PR"):
        env.wb.submit(p, job=env.job())


# -- one error taxonomy for the code host --------------------------------------------------


def test_draft_pr_not_sent_wait_carries_its_retry_time_and_spares_the_cap() -> None:
    """A definite refusal an operator can fix (a 401 at creation, say): recorded as an error,
    not uncertain; retried when the host says; the daily cap is not used up."""
    env = Env(cap=1)
    later = NOW + timedelta(hours=1)
    env.host.fail = NotSentError(
        "github create pull request: status 401", retryable=True, retry_at=later
    )
    job = env.job()
    with pytest.raises(RetryableError) as found:
        env.wb.submit(env.proposal(), job=job)
    assert found.value.retry_at == later
    assert env.outbox()[0]["outcome"] == "error"
    assert env.spec().status is FixStatus.BUILT
    env.host.fail = None
    assert env.wb.submit(env.proposal(), job=job) == WriteOutcome.WRITTEN
    assert env.spec().status is FixStatus.OPENED


def test_draft_pr_already_existing_on_the_host_is_already_written() -> None:
    from firstline.ports.codehost import PullRequestExistsError

    env = Env()
    env.host.fail = PullRequestExistsError(
        OpenedPr(number=4, url="https://github.example.com/acme/web/pull/4", head="h")
    )
    assert env.wb.submit(env.proposal(), job=env.job()) == WriteOutcome.ALREADY_WRITTEN
    row = env.outbox()[0]
    assert (row["outcome"], row["external_id"]) == (
        "already_written",
        "https://github.example.com/acme/web/pull/4",
    )
    assert env.spec().status is FixStatus.OPENED


# -- auto needs the agreement bar -----------------------------------------------------------


def test_draft_pr_auto_below_the_bar_acts_as_suggest() -> None:
    """`autonomy.draft_pr: auto` in the config reaches no further than suggest until reviewers
    agree with the built changes often enough (`promotion.bars.draft_pr`)."""
    env = Env(Mode.AUTO, evidence=False)
    assert env.wb.submit(env.proposal(), job=env.job("fix_build")) == WriteOutcome.SUGGESTED
    assert env.host.opened == []
    assert env.outbox()[0]["mode"] == "suggest"
    assert env.spec().status is FixStatus.BUILT
    # As in suggest, an approver's click opens it.
    oid = int(env.outbox()[0]["id"])
    env.fixes.approve_pr(oid, "maya", env.queue)
    out = env.wb.submit(env.proposal(suggested_outbox_id=str(oid)), job=env.job("fix_pr"))
    assert out == WriteOutcome.WRITTEN
    assert env.spec().status is FixStatus.OPENED


def test_draft_pr_auto_below_the_bar_counts_wrong_labels() -> None:
    env = Env(Mode.AUTO, evidence=False)
    clear_bar(env.conn, useful=80, wrong=10)
    assert env.wb.submit(env.proposal(), job=env.job()) == WriteOutcome.SUGGESTED
    assert env.host.opened == []


def test_draft_pr_auto_override_below_the_bar_acts_as_suggest() -> None:
    env = Env(Mode.SHADOW)
    env.settings.set_autonomy(ActionKind.DRAFT_PR, Mode.AUTO, actor="test")
    assert env.wb.submit(env.proposal(), job=env.job()) == WriteOutcome.SUGGESTED
    clear_bar(env.conn)
    again = env.proposal(stage="again")
    assert env.wb.submit(again, job=env.job("again")) == WriteOutcome.WRITTEN


def test_draft_pr_auto_with_unreadable_evidence_acts_as_suggest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import firstline.actions.writeback as wb

    env = Env()

    def broken(*args: Any) -> Any:
        raise sqlite3.OperationalError("database disk image is malformed")

    monkeypatch.setattr(wb, "gather_evidence", broken)
    assert env.wb.submit(env.proposal(), job=env.job()) == WriteOutcome.SUGGESTED
    assert env.host.opened == []


def test_draft_pr_auto_uses_the_configured_bar() -> None:
    env = Env(Mode.AUTO, evidence=False)
    clear_bar(env.conn, useful=5)
    env.wb._bars = {ActionKind.DRAFT_PR: 0.5}  # type: ignore[attr-defined]
    assert env.wb.submit(env.proposal(), job=env.job()) == WriteOutcome.WRITTEN


def test_draft_pr_fresh_suggestion_replaces_an_unapproved_row() -> None:
    """A resubmission that is not an approved one (the mode moved from auto to suggest after
    the cap refused it) leaves a new suggested row: that row is now the one to click, and the
    only one the inbox shows for the fix."""
    env = Env(Mode.SUGGEST)
    capped = int(
        env.conn.execute(
            "INSERT INTO outbox (kind, source, key, stage, outcome, payload_json)"
            " VALUES ('draft_pr', 'fake', ?, 'fix_build', 'refused_cap', ?)",
            (KEY, env.proposal(stage="fix_build").model_dump_json()),
        ).lastrowid
        or 0
    )
    env.fixes.set_outbox(env.spec().id, capped)
    out = env.wb.submit(env.proposal(suggested_outbox_id=str(capped)), job=env.job("fix_pr"))
    assert out == WriteOutcome.SUGGESTED
    new = int(env.outbox()[-1]["id"])
    assert new != capped
    assert env.spec().outbox_id == new


def test_draft_pr_approved_row_keeps_the_link_for_a_new_click() -> None:
    """The approver on the row was removed: the resubmission is a fresh suggestion, but the
    spec stays on the approved row, which a current approver clicks again."""
    env = Env(Mode.SUGGEST, approvers=frozenset({"omar"}))
    old = _suggest_then_approve(env, "maya")
    job = env.job("fix_pr")
    out = env.wb.submit(env.proposal(suggested_outbox_id=str(old)), job=job)
    assert out == WriteOutcome.SUGGESTED
    assert env.spec().outbox_id == old
    env.queue.ack(job)
    env.fixes.approve_pr(old, "omar", env.queue)  # the re-click re-arms the finished job
    out = env.wb.submit(env.proposal(suggested_outbox_id=str(old)), job=env.job("fix_pr"))
    assert out == WriteOutcome.WRITTEN
    assert env.spec().status is FixStatus.OPENED


def test_draft_pr_kill_switch_during_the_pr_job_keeps_the_approved_click() -> None:
    """The kill switch was on when the fix_pr job ran (shadowed). Once it is off, the
    approved row can be clicked again and the PR opens: the paid build is not stranded."""
    env = Env(Mode.SUGGEST)
    oid = _suggest_then_approve(env)
    env.settings.set_kill_switch(True, actor="test")
    job = env.job("fix_pr")
    out = env.wb.submit(env.proposal(suggested_outbox_id=str(oid)), job=job)
    assert out == WriteOutcome.SHADOWED
    assert env.spec().outbox_id == oid
    assert env.host.opened == []
    env.queue.ack(job)
    env.settings.set_kill_switch(False, actor="test")
    env.fixes.approve_pr(oid, "maya", env.queue)  # the re-click
    out = env.wb.submit(env.proposal(suggested_outbox_id=str(oid)), job=env.job("fix_pr"))
    assert out == WriteOutcome.WRITTEN
    assert len(env.host.opened) == 1
    assert env.spec().status is FixStatus.OPENED


@pytest.mark.parametrize("outcome", ["uncertain", "posting"])
@pytest.mark.parametrize("found", [True, False])
def test_draft_pr_relinks_away_from_a_row_that_may_have_opened_it(
    outcome: str, found: bool
) -> None:
    """A fresh suggestion replaces a row that may have reached the host: a click on it still
    reaches the host only through the dedupe, so find_pr runs before any post. One PR at
    most, and the spec ends opened."""
    env = Env(Mode.SUGGEST)
    maybe = _unsettled(env, outcome, NOW - timedelta(minutes=30))
    env.fixes.set_outbox(env.spec().id, maybe)
    job = env.job("fix_pr")
    out = env.wb.submit(env.proposal(suggested_outbox_id=str(maybe)), job=job)
    assert out == WriteOutcome.SUGGESTED
    fresh = int(env.outbox()[-1]["id"])
    assert env.spec().outbox_id == fresh  # the row an approver clicks now
    assert env.host.calls == []
    env.queue.ack(job)
    env.fixes.approve_pr(fresh, "maya", env.queue)
    if found:
        env.host.found = OpenedPr(
            number=3, url="https://github.example.com/acme/web/pull/3", head="h"
        )
    out = env.wb.submit(env.proposal(suggested_outbox_id=str(fresh)), job=env.job("fix_pr"))
    assert out == (WriteOutcome.ALREADY_WRITTEN if found else WriteOutcome.WRITTEN)
    assert env.host.calls[0] == "find"
    assert len(env.host.opened) == (0 if found else 1)
    assert env.spec().status is FixStatus.OPENED


def test_draft_pr_refused_resubmission_keeps_the_specs_row() -> None:
    env = Env(Mode.SUGGEST)
    oid = _suggest_then_approve(env)
    p = env.proposal(_draft(body="A different body"), suggested_outbox_id=str(oid))
    assert env.wb.submit(p, job=env.job("fix_pr")) == WriteOutcome.REFUSED_NOT_APPROVED
    assert env.spec().outbox_id == oid
