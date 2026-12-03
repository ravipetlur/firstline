import sqlite3
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pydantic import BaseModel, ValidationError

from firstline.actions.models import ActionProposal, Note, NoteSection
from firstline.actions.writeback import Writeback
from firstline.app import App
from firstline.autonomy import ActionKind, Mode
from firstline.case import Case, Comment, case_revision
from firstline.clock import utcnow
from firstline.config import BudgetConfig
from firstline.connectors.base import PermanentError, RetryableError
from firstline.connectors.fake import FAKE_BOT_ID, FakeTicketSource
from firstline.engine.worker import Worker
from firstline.lanes.base import ContextPack, LaneContext, LaneResult
from firstline.llm.fake import FakeProvider
from firstline.llm.gateway import LLMGateway
from firstline.llm.ledger import Ledger
from firstline.llm.pricing import Pricing
from firstline.llm.types import BudgetExceeded, LLMRefusal, LLMRetryable
from firstline.safety.redact import RedactionError
from firstline.store import JobQueue, RunStore, SettingsStore, open_db
from firstline.store.db import iso

BOTS = frozenset({FAKE_BOT_ID})
KEY = "SUP-1"
EMAIL = "jane.doe@acme.example"
PHONE = "+1 415 555 0134"
T0 = datetime(2026, 1, 1, tzinfo=UTC)


class Out(BaseModel):
    lane: str
    saw: list[str] = []
    extra: str = ""
    fields: dict[str, Any] = {}


class StubLane:
    def __init__(
        self,
        name: str,
        *,
        raises: Exception | None = None,
        applies: bool = True,
        note_text: str | None = None,
        log: list[str] | None = None,
        extra: str = "",
        fields: dict[str, Any] | None = None,
    ) -> None:
        self.name = name
        self._extra = extra
        self._fields = fields or {}
        self._raises = raises
        self._applies = applies
        self._note_text = note_text
        self._log = log if log is not None else []
        self.ctxs: list[LaneContext] = []
        self.revision = ""

    def applies(self, case: Case, prior: dict[str, BaseModel]) -> bool:
        return self._applies

    def run(self, ctx: LaneContext) -> LaneResult:
        self.ctxs.append(ctx)
        self._log.append(self.name)
        if self._raises is not None:
            raise self._raises
        proposals: list[ActionProposal] = []
        if self._note_text is not None:
            proposals.append(
                ActionProposal(
                    kind=ActionKind.INTERNAL_NOTE,
                    run_id=ctx.run_id,
                    source="fake",
                    key=KEY,
                    revision=self.revision,
                    note=Note(
                        run_id=ctx.run_id,
                        title="T",
                        sections=[NoteSection(heading="H", lines=[self._note_text])],
                    ),
                )
            )
        return LaneResult(
            Out(lane=self.name, saw=sorted(ctx.prior), extra=self._extra, fields=self._fields),
            proposals,
        )


class Env:
    def __init__(self, tmp_path: Any, lanes: list[StubLane]) -> None:
        self.conn: sqlite3.Connection = open_db(":memory:")
        self.queue = JobQueue(self.conn)
        self.runs = RunStore(self.conn)
        self.source = FakeTicketSource(
            [
                Case(
                    source="fake",
                    key=KEY,
                    title="Printer",
                    body=f"Contact {EMAIL} please, or call {PHONE}",
                    status="open",
                    updated=T0,
                    comments=[Comment(id="c1", author_id="cust", body="hi", created=T0)],
                )
            ]
        )
        self.revision = case_revision(self.source.get_case(KEY), bot_account_ids=BOTS)
        self.queue.enqueue("fake", KEY, self.revision)
        self.lanes = lanes
        for lane in lanes:
            lane.revision = self.revision
        ledger = Ledger(self.conn, BudgetConfig())
        self.ledger = ledger
        gateway = LLMGateway(FakeProvider({}), ledger, Pricing.load())
        self.worker = Worker(
            queue=self.queue,
            runs=self.runs,
            readers={"fake": self.source},
            lanes=list(lanes),
            writeback=None,
            gateway=gateway,
            pack=ContextPack(tmp_path),
            redactor_secret=b"s3cret",
            worker_id="w1",
            bot_account_ids=BOTS,
            ledger=ledger,
            conn=self.conn,
            allowed_hosts=frozenset({"example.com"}),
        )
        self.settings = SettingsStore(self.conn)
        self.wb = Writeback(
            self.conn,
            settings=self.settings,
            queue=self.queue,
            autonomy={k: Mode.AUTO for k in ActionKind},
            readers={"fake": self.source},
            note_writers={"fake": self.source},
            notifier=None,
            slack_channel=None,
            bot_account_ids=BOTS,
            originals=self.worker.originals,
            allowed_hosts=frozenset({"example.com"}),
        )
        self.worker.writeback = self.wb

    def job_state(self) -> sqlite3.Row:
        return self.conn.execute("SELECT state, attempts FROM jobs").fetchone()

    def run_rows(self) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT lane, status FROM runs ORDER BY rowid").fetchall()

    def audit_events(self) -> list[str]:
        return [r["event"] for r in self.conn.execute("SELECT event FROM audit ORDER BY id")]


def test_run_once_returns_true_when_job_processed_then_false_when_idle(tmp_path: Any) -> None:
    env = Env(tmp_path, [StubLane("a")])
    assert env.worker.run_once() is True
    assert env.worker.run_once() is False


def test_worker_runs_lanes_in_order_and_passes_prior(tmp_path: Any) -> None:
    log: list[str] = []
    a, b, c = (
        StubLane("a", log=log),
        StubLane("b", log=log),
        StubLane("c", applies=False, log=log),
    )
    env = Env(tmp_path, [a, b, c])
    env.worker.run_once()
    assert log == ["a", "b"]
    assert b.ctxs[0].prior.keys() == {"a"}
    assert a.ctxs[0].prior == {}
    assert [(r["lane"], r["status"]) for r in env.run_rows()] == [("a", "done"), ("b", "done")]
    assert env.job_state()["state"] == "done"


def test_worker_supersedes_stale_job(tmp_path: Any) -> None:
    lane = StubLane("a")
    env = Env(tmp_path, [lane])
    env.source.edit(KEY, body="changed")
    env.worker.run_once()
    assert lane.ctxs == []
    assert env.job_state()["state"] == "done"
    assert [r["status"] for r in env.run_rows()] == ["superseded"]


def test_retryable_error_requeues(tmp_path: Any) -> None:
    for exc in (RetryableError("x"), LLMRetryable("y")):
        env = Env(tmp_path, [StubLane("a", raises=exc)])
        env.worker.run_once()
        assert env.job_state()["state"] == "queued"
        assert [r["status"] for r in env.run_rows()] == ["failed"]


def _app(env: "Env") -> App:
    return App(
        conn=env.conn,
        writeback_conn=env.conn,
        settings=env.settings,
        queue=env.queue,
        intake=[],
        worker=env.worker,
        writeback=env.wb,
        ledger=env.ledger,
        bot_account_ids=BOTS,
    )


def test_retryable_error_with_retry_at_defers_without_an_attempt(tmp_path: Any) -> None:
    later = utcnow() + timedelta(hours=1)
    env = Env(tmp_path, [StubLane("a", raises=RetryableError("kill_switch", retry_at=later))])
    app = _app(env)
    assert app.drain() == 1  # taken once, then deferred
    row = env.conn.execute("SELECT state, attempts, last_error, not_before FROM jobs").fetchone()
    assert (row["state"], row["attempts"]) == ("queued", 0)
    assert row["last_error"] == "RetryableError: kill_switch"
    assert row["not_before"] == iso(later)
    assert [r["status"] for r in env.run_rows()] == ["failed"]
    # Only a deferred job is left: drain returns instead of spinning on it.
    assert app.drain() == 0
    assert env.job_state()["state"] == "queued"


def test_retryable_error_without_retry_at_uses_an_attempt(tmp_path: Any) -> None:
    env = Env(tmp_path, [StubLane("a", raises=RetryableError("flaky"))])
    env.worker.run_once()
    row = env.conn.execute("SELECT state, attempts, not_before FROM jobs").fetchone()
    assert (row["state"], row["attempts"], row["not_before"]) == ("queued", 1, None)


def test_permanent_error_dead_letters(tmp_path: Any) -> None:
    class M(BaseModel):
        x: int

    try:
        M.model_validate({"x": "no"})
    except ValidationError as ve:
        verr = ve
    for exc in (PermanentError("x"), verr):
        env = Env(tmp_path, [StubLane("a", raises=exc)])
        env.worker.run_once()
        assert env.job_state()["state"] == "dead"
        assert [r["status"] for r in env.run_rows()] == ["failed"]


def test_budget_exceeded_marks_refused_no_retry(tmp_path: Any) -> None:
    env = Env(tmp_path, [StubLane("a", raises=BudgetExceeded("run"))])
    env.worker.run_once()
    assert env.job_state()["state"] == "done"
    assert [r["status"] for r in env.run_rows()] == ["refused"]


def test_lane_sees_only_redacted_text(tmp_path: Any) -> None:
    lane = StubLane("a")
    env = Env(tmp_path, [lane])
    seen_originals: list[frozenset[str]] = []
    orig_run = lane.run

    def probing_run(ctx: LaneContext) -> LaneResult:
        seen_originals.append(env.worker.originals(ctx.run_id))
        return orig_run(ctx)

    lane.run = probing_run  # type: ignore[method-assign]
    env.worker.run_once()
    ctx = lane.ctxs[0]
    assert EMAIL in ctx.case.body
    assert EMAIL not in ctx.redacted.model_dump_json()
    assert ctx.redacted.key == KEY
    assert EMAIL in seen_originals[0]
    # originals (raw PII) are dropped once the job is finished
    with pytest.raises(KeyError):
        env.worker.originals(KEY)
    with pytest.raises(KeyError):
        env.worker.originals(ctx.run_id)
    assert env.worker._active == {}  # pyright: ignore[reportPrivateUsage]


def test_redaction_error_refuses_without_retry_or_lane(tmp_path: Any, monkeypatch: Any) -> None:
    lane = StubLane("a")
    env = Env(tmp_path, [lane])

    def boom(self: Any, case: Case) -> Case:
        raise RedactionError("nope")

    monkeypatch.setattr("firstline.engine.worker.Redactor.redact_case", boom)
    env.worker.run_once()
    assert lane.ctxs == []
    assert env.job_state()["state"] == "done"
    assert [r["status"] for r in env.run_rows()] == ["refused"]
    assert "engine.redaction_refused" in env.audit_events()


def test_proposals_go_through_writeback(tmp_path: Any) -> None:
    env = Env(tmp_path, [StubLane("a", note_text="Looks like a driver issue")])
    env.worker.run_once()
    assert len(env.source.posted) == 1
    assert env.job_state()["state"] == "done"
    outcomes = [r["outcome"] for r in env.conn.execute("SELECT outcome FROM outbox")]
    assert outcomes == ["written"]


def test_scrub_uses_worker_originals(tmp_path: Any) -> None:
    env = Env(tmp_path, [StubLane("a", note_text=f"reach them at {EMAIL}")])
    env.worker.run_once()
    assert env.source.posted == []
    outcomes = [r["outcome"] for r in env.conn.execute("SELECT outcome FROM outbox")]
    assert outcomes == ["refused_scrub"]


def test_startup_releases_stale_reservations_once(tmp_path: Any, monkeypatch: Any) -> None:
    env = Env(tmp_path, [StubLane("a")])
    calls: list[Any] = []
    monkeypatch.setattr(env.ledger, "release_stale", lambda older_than: calls.append(older_than))
    env.worker.run_once()
    env.worker.run_once()
    from datetime import timedelta

    assert calls == [timedelta(hours=1)]


def test_missing_writeback_fails_loudly(tmp_path: Any) -> None:
    env = Env(tmp_path, [StubLane("a", note_text="x")])
    env.worker.writeback = None
    with pytest.raises(RuntimeError):
        env.worker.run_once()


def test_unknown_originals_ref_fails_closed(tmp_path: Any) -> None:
    env = Env(tmp_path, [StubLane("a")])
    with pytest.raises(KeyError):
        env.worker.originals("nope")
    job = env.queue.claim("w2")
    assert job is not None
    note = ActionProposal(
        kind=ActionKind.INTERNAL_NOTE,
        run_id="unregistered",
        source="fake",
        key=KEY,
        revision=env.revision,
        note=Note(
            run_id="unregistered", title="T", sections=[NoteSection(heading="H", lines=["x"])]
        ),
    )
    with pytest.raises(KeyError):
        env.wb.submit(note, job=job)
    assert env.source.posted == []


def test_llm_refusal_refuses_acks_and_audits(tmp_path: Any) -> None:
    env = Env(tmp_path, [StubLane("a", raises=LLMRefusal("no"))])
    env.worker.run_once()
    assert env.job_state()["state"] == "done"
    assert [r["status"] for r in env.run_rows()] == ["refused"]
    assert "engine.llm_refused" in env.audit_events()


def test_late_lane_failure_submits_nothing(tmp_path: Any) -> None:
    a = StubLane("a", note_text="fine note")
    b = StubLane("b", raises=PermanentError("boom"))
    env = Env(tmp_path, [a, b])
    env.worker.run_once()
    assert env.conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0] == 0
    assert env.source.posted == []
    assert env.job_state()["state"] == "dead"
    assert [r["status"] for r in env.run_rows()] == ["failed", "failed"]


def _output(env: Env) -> dict[str, Any]:
    import json

    row = env.conn.execute("SELECT output_json FROM runs WHERE lane='a'").fetchone()
    return json.loads(row["output_json"])


def test_clean_output_is_stored(tmp_path: Any) -> None:
    env = Env(tmp_path, [StubLane("a", extra="see https://docs.example.com/x")])
    env.worker.run_once()
    assert _output(env)["output"]["extra"] == "see https://docs.example.com/x"


def test_output_with_original_value_is_withheld(tmp_path: Any) -> None:
    env = Env(tmp_path, [StubLane("a", extra=f"customer is {EMAIL}")])
    env.worker.run_once()
    out = _output(env)
    assert out["withheld"] == "scrub"
    assert "leak:EMAIL" in out["violations"]
    assert "output" not in out
    dump = "\n".join(str(tuple(r)) for r in env.conn.execute("SELECT * FROM runs"))
    assert EMAIL not in dump
    assert env.job_state()["state"] == "done"


def test_output_with_disallowed_link_is_withheld_without_host(tmp_path: Any) -> None:
    env = Env(tmp_path, [StubLane("a", extra="see https://evil.test/x")])
    env.worker.run_once()
    out = _output(env)
    assert out == {"withheld": "scrub", "violations": ["link"], "outcomes": []}
    dump = "\n".join(str(tuple(r)) for r in env.conn.execute("SELECT * FROM runs"))
    assert "evil.test" not in dump


def test_output_scrubbed_per_leaf_not_json_escaped(tmp_path: Any) -> None:
    # JSON-escaped, the newline becomes a backslash-n that hides the mention from the scrub.
    env = Env(tmp_path, [StubLane("a", extra="ok\n@here")])
    env.worker.run_once()
    out = _output(env)
    assert out.get("withheld") == "scrub", out
    assert out["violations"] == ["mention"]


def test_slow_lanes_renew_lease_and_still_write(tmp_path: Any) -> None:
    lane = StubLane("a", note_text="Looks like a driver issue")
    env = Env(tmp_path, [lane])
    orig_run = lane.run

    def slow_run(ctx: LaneContext) -> LaneResult:
        # the lanes outlived the lease; nobody reclaimed the job
        env.conn.execute("UPDATE jobs SET lease_expires_at='2000-01-01T00:00:00.000000Z'")
        return orig_run(ctx)

    lane.run = slow_run  # type: ignore[method-assign]
    env.worker.run_once()
    outcomes = [r["outcome"] for r in env.conn.execute("SELECT outcome FROM outbox")]
    assert outcomes == ["written"]
    assert len(env.source.posted) == 1


def test_phone_split_across_fields_is_withheld(tmp_path: Any) -> None:
    lane = StubLane("a", fields={"first": "call +1 415", "second": "555 0134 today"})
    env = Env(tmp_path, [lane])
    env.worker.run_once()
    out = _output(env)
    assert out.get("withheld") == "scrub", out
    assert "leak:PHONE" in out["violations"]


def test_card_number_stored_as_int_is_withheld(tmp_path: Any) -> None:
    env = Env(tmp_path, [StubLane("a", fields={"ref": 4111111111111111})])
    env.worker.run_once()
    out = _output(env)
    assert out.get("withheld") == "scrub", out
    assert "pii:CARD" in out["violations"]


def test_bools_and_small_numbers_do_not_withhold(tmp_path: Any) -> None:
    env = Env(tmp_path, [StubLane("a", fields={"ok": True, "confidence": 0.84, "n": 3})])
    env.worker.run_once()
    assert "output" in _output(env)


def _all_rows(conn: sqlite3.Connection) -> str:
    tables = [r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
    return "\n".join(
        str(tuple(row))
        for t in tables
        for row in conn.execute(f"SELECT * FROM {t}")  # noqa: S608
    )


@pytest.mark.parametrize(
    "exc",
    [
        PermanentError(f"bad output: {EMAIL} {EMAIL}"),
        RetryableError(f"try again {EMAIL}"),
        RuntimeError(f"unexpected {EMAIL}"),
        LLMRefusal(f"refused because {EMAIL}"),
    ],
)
def test_error_text_with_originals_is_not_stored_or_logged(
    tmp_path: Any, exc: Exception, caplog: pytest.LogCaptureFixture, monkeypatch: Any
) -> None:
    import logging

    monkeypatch.setattr(logging.getLogger("firstline.engine.worker"), "disabled", False)
    env = Env(tmp_path, [StubLane("a", raises=exc)])
    with caplog.at_level(logging.DEBUG):
        env.worker.run_once()
    assert EMAIL not in _all_rows(env.conn)
    for record in caplog.records:
        assert EMAIL not in record.getMessage()
        assert record.exc_info is None
    row = env.conn.execute("SELECT output_json FROM runs").fetchone()
    assert type(exc).__name__ in row["output_json"]


def test_clean_error_text_is_kept(tmp_path: Any) -> None:
    env = Env(tmp_path, [StubLane("a", raises=PermanentError("upstream 404"))])
    env.worker.run_once()
    assert "upstream 404" in env.conn.execute("SELECT last_error FROM jobs").fetchone()[0]
