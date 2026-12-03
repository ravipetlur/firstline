"""The worker and the fix lane: the investigate -> fix_spec handoff, dispatch of the three fix
stages, the stage filter, the fix stages' limits and the pending-spec expiry."""

from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fix_support import (
    APPROVER,
    GOOD_EDIT,
    NEW_TEST,
    TEST_PY,
    FakeCodeHost,
    build_result,
    clear_bar,
    fix_repo,
    passing_run,
    spec_result,
)
from investigate_support import (
    BOTS,
    KEY,
    REPO,
    RETRY_PY,
    InvEnv,
    completed,
    finding,
)

from firstline.actions.writeback import LazyCodeHost
from firstline.agents.fake import FakeCodeAgent, ScriptedBuild
from firstline.autonomy import ActionKind, Mode
from firstline.config import ConfigError, FixConfig
from firstline.connectors.base import RetryableError
from firstline.connectors.code.fake import FakeCodeReader, FakeRepo
from firstline.connectors.container_fake import FakeTestRunner
from firstline.engine.fix_build_job import FixBuildJob
from firstline.engine.fix_spec_job import FixSpecJob
from firstline.llm.pricing import Pricing
from firstline.ports.agent import AgentResult
from firstline.ports.codehost import CodeHostWriter
from firstline.store import JobQueue
from firstline.store.db import iso
from firstline.store.fixes import FixSpecRow, FixStatus, FixStore

FIX_SHA = "c" * 40
FIX_STAGES = frozenset({"fix_spec", "fix_build", "fix_pr"})


class Crash(BaseException):
    """Simulates the process dying (not an Exception, so the worker cannot handle it)."""


class FixWorkerEnv(InvEnv):
    """`InvEnv` with the fix lane wired into the same worker and Writeback: a fake code reader
    holding one fix repo, a scripted fix agent and test runner, and a fake code host."""

    def __init__(
        self,
        tmp_path: Path,
        *,
        fix_cfg: FixConfig | None = None,
        draft_pr_mode: Mode = Mode.SHADOW,
        stages: frozenset[str] | None = None,
        investigation: AgentResult | None = None,
        code_host: Callable[[FixWorkerEnv], CodeHostWriter] | None = None,
        **kw: Any,
    ) -> None:
        """`code_host`: builds Writeback's code host from the env (default: `self.host`)."""
        self.fix_cfg = fix_cfg if fix_cfg is not None else FixConfig(enabled=True)
        self.draft_pr_mode = draft_pr_mode
        self.stages = stages
        self.host = FakeCodeHost()
        self._code_host = code_host
        self.runner = FakeTestRunner({REPO: [passing_run()]})
        self.fix_agent = FakeCodeAgent(
            {},
            specs={KEY: spec_result()},
            builds={KEY: ScriptedBuild(edits=[GOOD_EDIT, NEW_TEST], result=build_result())},
        )
        kw.setdefault("agent", FakeCodeAgent({KEY: investigation or completed()}))
        super().__init__(tmp_path, **kw)

    def _autonomy(self, mode: Mode) -> dict[ActionKind, Mode]:
        return {**super()._autonomy(mode), ActionKind.DRAFT_PR: self.draft_pr_mode}

    def _worker_extra(self) -> dict[str, Any]:
        self.fixes = FixStore(self.conn, clock=self.clock)
        if self.draft_pr_mode is Mode.AUTO:
            clear_bar(self.conn, self.clock)
        reader = FakeCodeReader(
            [
                FakeRepo(
                    spec=fix_repo(),
                    files={"webhooks/retry.py": RETRY_PY, "tests/test_retry.py": TEST_PY},
                    commit=FIX_SHA,
                )
            ]
        )
        repos = {REPO: fix_repo()}
        self.spec_job = FixSpecJob(
            queue=self.queue,
            runs=self.runs,
            ledger=self.ledger,
            pricing=Pricing.load(),
            agent=self.fix_agent,
            exporter=reader,
            real=reader,
            tools_factory=lambda case, redactor: self.tools,
            repos=repos,
            cfg=self.fix_cfg,
            fixes=self.fixes,
            settings_conn=self.conn,
            draft_pr_mode=self.draft_pr_mode,
            clock=self.clock,
            log_query_names=["api-errors"],
            allowed_hosts=frozenset({"example.com"}),
            bot_account_ids=BOTS,
            slack_configured=True,
        )
        self.build_job = FixBuildJob(
            queue=self.queue,
            runs=self.runs,
            ledger=self.ledger,
            pricing=Pricing.load(),
            agent=self.fix_agent,
            exporter=reader,
            real=reader,
            runner=self.runner,
            repos=repos,
            cfg=self.fix_cfg,
            fixes=self.fixes,
            settings_conn=self.conn,
            draft_pr_mode=self.draft_pr_mode,
            clock=self.clock,
        )
        return {
            "fix_spec": self.spec_job,
            "fix_build": self.build_job,
            "fixes": self.fixes,
            "stages": self.stages,
            "clock": self.clock,
        }

    def _writeback_extra(self) -> dict[str, Any]:
        spec = fix_repo().fix
        assert spec is not None
        return {
            "code_host": self.host if self._code_host is None else self._code_host(self),
            "fix_repos": {REPO: spec},
            "fixes": FixStore(self.conn, clock=self.clock),
            "approvers": frozenset({APPROVER}),
        }

    # -- helpers -----------------------------------------------------------------------------

    def specs(self) -> list[FixSpecRow]:
        ids = [r["id"] for r in self.conn.execute("SELECT id FROM fix_specs ORDER BY id")]
        rows = [self.fixes.get(i) for i in ids]
        return [r for r in rows if r is not None]

    def spec(self) -> FixSpecRow:
        [row] = self.specs()
        return row

    def statuses(self, lane: str) -> list[str]:
        return [status for _, status, _ in self.runs_of(lane)]


# -- the investigate -> fix_spec handoff ----------------------------------------------------


@pytest.mark.parametrize("where", ["ack", "enqueue"])
def test_investigate_done_enqueues_fix_spec_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    env = FixWorkerEnv(tmp_path)
    assert env.worker.run_once() is True  # triage
    real_ack, real_enqueue = env.queue.ack, env.queue.enqueue

    def crash_ack(job: Any) -> bool:
        if job.stage == "investigate":
            raise Crash()
        return real_ack(job)

    def crash_enqueue(*args: Any, **kwargs: Any) -> bool:
        if kwargs.get("stage") == "fix_spec":
            raise Crash()
        return real_enqueue(*args, **kwargs)

    if where == "ack":
        monkeypatch.setattr(env.queue, "ack", crash_ack)
    else:
        monkeypatch.setattr(env.queue, "enqueue", crash_enqueue)
    with pytest.raises(Crash):
        env.worker.run_once()  # the investigation ran, then the process died
    assert env.statuses("investigate") == ["done"]
    # Neither the ack nor the enqueue is committed: they share one transaction.
    assert env.jobs("fix_spec") == []
    assert env.jobs("investigate")[0]["state"] == "leased"

    monkeypatch.setattr(env.queue, "ack", real_ack)
    monkeypatch.setattr(env.queue, "enqueue", real_enqueue)
    env.clock.advance(901)  # the crashed worker's lease lapses; the job is replayed
    assert env.worker.run_once() is True
    assert env.jobs("investigate")[0]["state"] == "done"
    assert len(env.jobs("fix_spec")) == 1

    # Another pass over the same revision (a requeued job) never adds a second job.
    assert env.queue.rearm("fake", KEY, env.revision(), "investigate")
    assert env.worker.run_once() is True
    assert env.statuses("investigate") == ["done", "done", "done"]
    assert len(env.jobs("fix_spec")) == 1
    env.drain()
    assert len(env.jobs("fix_spec")) == 1
    assert env.spec().status is FixStatus.PENDING


@pytest.mark.parametrize(
    "case",
    ["lane_off", "draft_pr_off", "low_confidence", "no_engineering", "unfinished", "kill_switch"],
)
def test_not_wanted_no_fix_spec(tmp_path: Path, case: str) -> None:
    kw: dict[str, Any] = {}
    if case == "lane_off":
        kw["fix_cfg"] = FixConfig(enabled=False)
    elif case == "draft_pr_off":
        kw["draft_pr_mode"] = Mode.OFF
    elif case == "low_confidence":
        kw["investigation"] = completed(finding=finding(confidence="medium"))
    elif case == "no_engineering":
        kw["investigation"] = completed(finding=finding(needs_engineering=False))
    elif case == "unfinished":  # the run did not end DONE
        kw["investigation"] = completed(terminal="max_turns")
    env = FixWorkerEnv(tmp_path, **kw)
    assert env.worker.run_once() is True  # triage
    if case == "kill_switch":
        # Set after the investigation's own check: the handoff reads it again.
        real = env.investigate.run

        def run_then_kill(*args: Any) -> Any:
            out = real(*args)
            env.settings.set_kill_switch(True, actor="test")
            return out

        env.investigate.run = run_then_kill  # type: ignore[method-assign]
    env.drain()
    assert [r["state"] for r in env.jobs("investigate")] == ["done"]
    assert env.jobs("fix_spec") == []
    assert env.runs_of("fix_spec") == []
    assert env.specs() == []


def test_worker_without_fix_lane_enqueues_no_fix_spec(tmp_path: Path) -> None:
    env = InvEnv(tmp_path, agent=FakeCodeAgent({KEY: completed()}))
    env.drain()
    assert [s for _, s, _ in env.runs_of("investigate")] == ["done"]
    assert [r["state"] for r in env.jobs("investigate")] == ["done"]
    assert env.jobs("fix_spec") == []


# -- dispatch -------------------------------------------------------------------------------


def test_worker_dispatches_fix_stages(tmp_path: Path) -> None:
    env = FixWorkerEnv(tmp_path, draft_pr_mode=Mode.SUGGEST)
    env.drain()
    assert env.statuses("fix_spec") == ["done"]
    assert [r["state"] for r in env.jobs("fix_spec")] == ["done"]
    spec = env.spec()
    assert spec.status is FixStatus.PENDING
    assert len(env.fix_agent.spec_requests) == 1

    env.fixes.approve(spec.id, APPROVER, env.queue)  # the UI's approval queues fix_build
    env.drain()
    assert env.statuses("fix_build") == ["done"]
    assert [r["state"] for r in env.jobs("fix_build")] == ["done"]
    built = env.spec()
    assert built.status is FixStatus.BUILT
    assert len(env.fix_agent.build_requests) == 1
    assert [(r["kind"], r["outcome"]) for r in env.outbox("fix_build")] == [
        ("draft_pr", "suggested")
    ]

    assert built.outbox_id is not None
    env.fixes.approve_pr(built.outbox_id, APPROVER, env.queue)  # "Open draft PR"
    env.drain()
    assert env.statuses("fix_pr") == ["done"]
    assert [r["state"] for r in env.jobs("fix_pr")] == ["done"]
    assert len(env.host.opened) == 1
    assert env.spec().status is FixStatus.OPENED
    assert [(r["kind"], r["outcome"]) for r in env.outbox("fix_pr")] == [("draft_pr", "written")]


def test_shadow_build_records_the_change_and_opens_nothing(tmp_path: Path) -> None:
    env = FixWorkerEnv(tmp_path)  # draft_pr shadow, the default
    env.drain()
    env.fixes.approve(env.spec().id, APPROVER, env.queue)
    env.drain()
    assert env.spec().status is FixStatus.BUILT
    assert [(r["kind"], r["outcome"]) for r in env.outbox("fix_build")] == [
        ("draft_pr", "shadowed")
    ]
    assert env.host.opened == []


def test_ticket_edits_never_supersede_a_build_or_its_pr(tmp_path: Path) -> None:
    env = FixWorkerEnv(tmp_path, draft_pr_mode=Mode.SUGGEST)
    env.drain()
    env.fixes.approve(env.spec().id, APPROVER, env.queue)
    env.source.edit(KEY, body="Also seen on the staging tenant.")  # after the approval
    env.drain()
    assert env.statuses("fix_build") == ["done"]
    assert env.spec().status is FixStatus.BUILT
    outbox_id = env.spec().outbox_id
    assert outbox_id is not None
    env.fixes.approve_pr(outbox_id, APPROVER, env.queue)
    env.source.edit(KEY, body="And on the production tenant.")  # before the click is worked
    env.drain()
    assert env.statuses("fix_pr") == ["done"]
    assert env.spec().status is FixStatus.OPENED
    assert len(env.host.opened) == 1
    assert env.runs_of("engine") == []  # nothing was superseded


def test_fix_spec_job_still_superseded_by_a_ticket_edit(tmp_path: Path) -> None:
    env = FixWorkerEnv(tmp_path)
    env.worker.run_once()  # triage
    env.worker.run_once()  # investigate: queues fix_spec for this revision
    assert len(env.jobs("fix_spec")) == 1
    env.source.edit(KEY, body="Actually it is the DNS.")
    env.worker.run_once()  # fix_spec
    assert env.statuses("engine") == ["superseded"]
    assert env.runs_of("fix_spec") == []
    assert env.fix_agent.spec_requests == []
    assert [r["state"] for r in env.jobs("fix_spec")] == ["done"]


@pytest.mark.parametrize("wired", [True, False])
def test_fix_spec_job_with_lane_off_is_skipped(tmp_path: Path, wired: bool) -> None:
    env = FixWorkerEnv(tmp_path, fix_cfg=FixConfig(enabled=False)) if wired else InvEnv(tmp_path)
    env.conn.execute("DELETE FROM jobs")
    env.queue.enqueue("fake", KEY, env.revision(), stage="fix_spec")
    env.drain()
    assert [r["state"] for r in env.jobs("fix_spec")] == ["done"]
    [(_, status, out)] = env.runs_of("fix_spec")
    assert (status, out) == ("skipped", {"reason": "disabled"})


@pytest.mark.parametrize("wired", [True, False])
@pytest.mark.parametrize("stage", ["fix_build", "fix_pr"])
def test_build_jobs_wait_while_the_lane_is_off(tmp_path: Path, stage: str, wired: bool) -> None:
    """Acking an approval's job away would leave its spec approved, blocking the ticket for
    good: the job stays queued until the lane is on again."""
    env = FixWorkerEnv(tmp_path, fix_cfg=FixConfig(enabled=False)) if wired else InvEnv(tmp_path)
    env.conn.execute("DELETE FROM jobs")
    env.queue.enqueue("fake", KEY, env.revision(), stage=stage)
    env.queue.enqueue("fake", KEY, "an-older-revision")  # other stages still run
    assert env.drain() == 1
    assert [r["state"] for r in env.jobs("triage")] == ["done"]  # (superseded)
    assert [r["state"] for r in env.jobs(stage)] == ["queued"]
    assert env.runs_of(stage) == []


def test_build_redaction_refusal_fails_the_approved_spec(tmp_path: Path) -> None:
    env = FixWorkerEnv(tmp_path)
    env.drain()
    env.fixes.approve(env.spec().id, APPROVER, env.queue)
    # An edit after the approval the redactor cannot handle (over its input cap).
    env.source.edit(KEY, body="x" * 200_001)
    env.drain()
    assert [r["state"] for r in env.jobs("fix_build")] == ["done"]
    assert env.statuses("engine") == ["refused"]
    assert env.fix_agent.build_requests == []
    spec = env.spec()
    assert (spec.status, spec.reasons) == (FixStatus.FAILED, ["redaction"])
    assert env.fixes.blocking("fake", KEY) is None  # the ticket may get a new spec
    assert env.audit("fix.failed") == [
        {"spec_id": spec.id, "reason": "redaction", "job_id": env.jobs("fix_build")[0]["id"]}
    ]


def test_redaction_refusal_ack_and_spec_failure_are_atomic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = FixWorkerEnv(tmp_path)
    env.drain()
    env.fixes.approve(env.spec().id, APPROVER, env.queue)
    env.source.edit(KEY, body="x" * 200_001)
    real = env.fixes.transition

    def crash(*args: Any, **kwargs: Any) -> bool:
        raise Crash()

    monkeypatch.setattr(env.fixes, "transition", crash)
    with pytest.raises(Crash):
        env.worker.run_once()
    # Neither the ack nor the spec's failure is committed.
    assert [r["state"] for r in env.jobs("fix_build")] == ["leased"]
    assert env.spec().status is FixStatus.APPROVED
    assert env.audit("fix.failed") == []

    monkeypatch.setattr(env.fixes, "transition", real)
    env.clock.advance(301)  # the crashed worker's lease lapses; the job is replayed
    assert env.worker.run_once() is True
    assert [r["state"] for r in env.jobs("fix_build")] == ["done"]
    assert env.spec().status is FixStatus.FAILED
    assert len(env.audit("fix.failed")) == 1


@pytest.mark.parametrize("stage", ["fix_build", "fix_pr"])
def test_source_outage_defers_a_build_without_using_attempts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    env = FixWorkerEnv(tmp_path, draft_pr_mode=Mode.SUGGEST)
    env.drain()
    env.fixes.approve(env.spec().id, APPROVER, env.queue)
    if stage == "fix_pr":
        env.drain()
        outbox_id = env.spec().outbox_id
        assert outbox_id is not None
        env.fixes.approve_pr(outbox_id, APPROVER, env.queue)
    real = env.source.get_case

    def down(key: str) -> Any:
        raise RetryableError("source unavailable (status 503)")

    monkeypatch.setattr(env.source, "get_case", down)
    for _ in range(8):  # more passes than the queue's attempts: never dead-lettered
        assert env.worker.run_once() is True
        row = env.conn.execute(
            "SELECT state, attempts, not_before FROM jobs WHERE stage=?", (stage,)
        ).fetchone()
        assert (row["state"], row["attempts"]) == ("queued", 0)
        assert row["not_before"] == iso(env.clock() + timedelta(minutes=5))
        assert env.worker.run_once() is False  # not before then
        env.clock.advance(301)
    monkeypatch.setattr(env.source, "get_case", real)
    env.drain()
    assert [r["state"] for r in env.jobs(stage)] == ["done"]
    assert env.spec().status is (FixStatus.BUILT if stage == "fix_build" else FixStatus.OPENED)


def test_build_job_reaching_a_lane_off_worker_waits(tmp_path: Path) -> None:
    """Build jobs are not claimed while the lane is off; one that is claimed all the same
    (a filter bug, say) is deferred, never acked away from its approved spec."""
    env = FixWorkerEnv(tmp_path, fix_cfg=FixConfig(enabled=False))
    env.conn.execute("DELETE FROM jobs")
    env.queue.enqueue("fake", KEY, env.revision(), stage="fix_build")
    env.worker._stages = None  # the claim filter is gone
    assert env.worker.run_once() is True
    row = env.conn.execute(
        "SELECT state, attempts, not_before FROM jobs WHERE stage='fix_build'"
    ).fetchone()
    assert (row["state"], row["attempts"]) == ("queued", 0)
    assert row["not_before"] == iso(env.clock() + timedelta(hours=1))
    assert env.runs_of("fix_build") == []


def test_failed_candidate_check_is_audited(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = FixWorkerEnv(tmp_path)

    def broken(*args: Any) -> bool:
        raise RuntimeError("database disk image is malformed: jane.doe@acme.example")

    monkeypatch.setattr(env.spec_job, "wants", broken)
    env.drain()
    assert [r["state"] for r in env.jobs("investigate")] == ["done"]  # the investigation stands
    assert env.jobs("fix_spec") == []
    [detail] = env.audit("fix.candidate_check_failed")
    assert detail == {
        "source": "fake",
        "key": KEY,
        "job_id": env.jobs("investigate")[0]["id"],
        "error": "RuntimeError",
    }


# -- the code host is built only when a PR goes out -------------------------------------------


class Factory:
    """A code host factory for `LazyCodeHost`: fails like an unset token until `ok`."""

    def __init__(self, host: FakeCodeHost) -> None:
        self.host = host
        self.ok = False
        self.calls = 0

    def __call__(self) -> CodeHostWriter:
        self.calls += 1
        if not self.ok:
            raise ConfigError("missing env var FL_TEST_FORK_TOKEN for fix.github fork token")
        return self.host


def _lazy(env: FixWorkerEnv) -> CodeHostWriter:
    env.factory = Factory(env.host)  # type: ignore[attr-defined]
    return LazyCodeHost(env.factory, clock=env.clock)  # type: ignore[attr-defined]


@pytest.mark.parametrize("mode", [Mode.SHADOW, Mode.SUGGEST])
def test_shadow_and_unapproved_suggest_never_touch_the_host(tmp_path: Path, mode: Mode) -> None:
    env = FixWorkerEnv(tmp_path, draft_pr_mode=mode, code_host=_lazy)
    env.drain()
    env.fixes.approve(env.spec().id, APPROVER, env.queue)
    env.drain()  # nothing raises
    assert env.spec().status is FixStatus.BUILT
    expected = "shadowed" if mode is Mode.SHADOW else "suggested"
    assert [r["outcome"] for r in env.outbox("fix_build")] == [expected]
    assert env.factory.calls == 0  # type: ignore[attr-defined]
    assert env.host.opened == []


@pytest.mark.parametrize("mode", [Mode.AUTO, Mode.SUGGEST])
def test_token_outage_keeps_the_built_change(tmp_path: Path, mode: Mode) -> None:
    env = FixWorkerEnv(tmp_path, draft_pr_mode=mode, code_host=_lazy)
    env.drain()
    env.fixes.approve(env.spec().id, APPROVER, env.queue)
    env.drain()
    if mode is Mode.SUGGEST:
        outbox_id = env.spec().outbox_id
        assert outbox_id is not None
        env.fixes.approve_pr(outbox_id, APPROVER, env.queue)
        env.drain()
    # The token does not resolve: nothing was sent, and the paid-for build is kept.
    assert env.factory.calls == 1  # type: ignore[attr-defined]
    assert env.spec().status is FixStatus.BUILT
    row = env.conn.execute("SELECT state, not_before FROM jobs WHERE stage='fix_pr'").fetchone()
    assert (row["state"], row["not_before"]) == ("queued", iso(env.clock() + timedelta(minutes=30)))
    assert env.host.opened == []

    env.factory.ok = True  # type: ignore[attr-defined]  # the token is set, the process restarted
    env.clock.advance(30 * 60 + 1)
    env.drain()
    assert env.spec().status is FixStatus.OPENED
    assert len(env.host.opened) == 1


# -- the stage filter and limits ------------------------------------------------------------


def test_worker_claims_only_its_stages(tmp_path: Path) -> None:
    env = FixWorkerEnv(tmp_path, stages=FIX_STAGES)
    assert env.worker.run_once() is False  # the queued triage job is not this worker's
    assert [r["state"] for r in env.jobs("triage")] == ["queued"]
    env.queue.enqueue("fake", KEY, env.revision(), stage="fix_spec")
    assert env.worker.run_once() is True
    assert [r["state"] for r in env.jobs("fix_spec")] == ["done"]
    assert env.worker.run_once() is False
    assert [r["state"] for r in env.jobs("triage")] == ["queued"]


def test_worker_rejects_unknown_stage_names(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="unknown stage"):
        FixWorkerEnv(tmp_path, stages=frozenset({"fix_spec", "deploy"}))


def test_fix_stage_limits_follow_max_concurrent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = FixWorkerEnv(tmp_path, fix_cfg=FixConfig(enabled=True, max_concurrent=2))
    seen: list[tuple[Any, Any]] = []
    real = JobQueue.claim

    def spy(self: JobQueue, worker_id: str, *args: Any, **kwargs: Any) -> Any:
        seen.append((kwargs.get("stage_limits"), kwargs.get("stages")))
        return real(self, worker_id, *args, **kwargs)

    monkeypatch.setattr(JobQueue, "claim", spy)
    env.drain()
    limits = {"investigate": 1, "fix_spec": 2, "fix_build": 2, "fix_pr": 1}
    assert len(seen) >= 3
    assert seen == [(limits, None)] * len(seen)


# -- expiry ---------------------------------------------------------------------------------


def test_expire_runs_each_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = FixWorkerEnv(tmp_path, fix_cfg=FixConfig(enabled=True, spec_ttl_days=2))
    calls: list[timedelta] = []
    real = FixStore.expire_pending

    def spy(self: FixStore, ttl: timedelta) -> int:
        calls.append(ttl)
        return real(self, ttl)

    monkeypatch.setattr(FixStore, "expire_pending", spy)
    worked = env.drain()
    assert len(calls) == worked + 1  # every pass, the empty one that ends the drain too
    assert set(calls) == {timedelta(days=2)}
    spec = env.spec()
    assert spec.status is FixStatus.PENDING

    env.clock.advance(timedelta(days=2).total_seconds() - 60)
    assert env.worker.run_once() is False
    assert env.spec().status is FixStatus.PENDING
    env.clock.advance(120)
    assert env.worker.run_once() is False  # nothing to claim, but the pass expired the spec
    assert env.spec().status is FixStatus.EXPIRED


def test_no_fix_store_no_expiry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[timedelta] = []
    monkeypatch.setattr(FixStore, "expire_pending", lambda self, ttl: calls.append(ttl) or 0)
    env = InvEnv(tmp_path)
    assert env.drain() >= 1
    assert calls == []


# -- a dead build job never strands its approved spec -------------------------------------------


def test_build_job_dead_lettered_before_building_fails_the_spec(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from firstline.connectors.base import PermanentError

    env = FixWorkerEnv(tmp_path)
    env.drain()
    spec = env.spec()
    env.fixes.approve(spec.id, APPROVER, env.queue)

    def gone(key: str) -> Any:
        raise PermanentError("no such issue")

    monkeypatch.setattr(env.source, "get_case", gone)
    assert env.worker.run_once() is True
    [job] = env.jobs("fix_build")
    assert job["state"] == "dead"
    failed = env.spec()
    assert (failed.status, failed.reasons) == (FixStatus.FAILED, ["job_dead"])
    assert env.fixes.blocking("fake", KEY) is None
    assert env.audit("fix.failed") == [
        {"spec_id": spec.id, "reason": "job_dead", "job_id": job["id"]}
    ]
    # requeue-dead still works for the job: it runs and finds nothing to build.
    assert env.queue.requeue_dead() == 1
    monkeypatch.undo()
    env.drain()
    assert [r["state"] for r in env.jobs("fix_build")] == ["done"]
    assert env.spec().status is FixStatus.FAILED
    assert env.fix_agent.build_requests == []


def test_dead_letter_and_spec_failure_are_atomic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from firstline.connectors.base import PermanentError

    env = FixWorkerEnv(tmp_path)
    env.drain()
    env.fixes.approve(env.spec().id, APPROVER, env.queue)

    def gone(key: str) -> Any:
        raise PermanentError("no such issue")

    def crash(*args: Any, **kwargs: Any) -> bool:
        raise Crash()

    monkeypatch.setattr(env.source, "get_case", gone)
    monkeypatch.setattr(env.fixes, "transition", crash)
    with pytest.raises(Crash):
        env.worker.run_once()
    assert [r["state"] for r in env.jobs("fix_build")] == ["leased"]
    assert env.spec().status is FixStatus.APPROVED
    assert env.audit("fix.failed") == []


def test_build_job_dead_lettered_by_lease_expiry_fails_the_spec(tmp_path: Path) -> None:
    env = FixWorkerEnv(tmp_path)
    env.drain()
    env.fixes.approve(env.spec().id, APPROVER, env.queue)
    # Its worker died on every attempt (a poison job): the lease lapsed at the last attempt.
    env.conn.execute(
        "UPDATE jobs SET state='leased', attempts=5, lease_expires_at=? WHERE stage='fix_build'",
        (iso(env.clock() - timedelta(seconds=1)),),
    )
    env.worker.run_once()
    assert [r["state"] for r in env.jobs("fix_build")] == ["dead"]
    assert (env.spec().status, env.spec().reasons) == (FixStatus.FAILED, ["job_dead"])
    assert len(env.audit("fix.failed")) == 1


def test_build_job_dead_while_building_fails_the_spec(tmp_path: Path) -> None:
    """Nothing builds once the job is dead: a spec left `building` is failed too."""
    env = FixWorkerEnv(tmp_path)
    env.drain()
    spec = env.spec()
    env.fixes.approve(spec.id, APPROVER, env.queue)
    env.fixes.transition(spec.id, FixStatus.BUILDING, expect={FixStatus.APPROVED})
    env.conn.execute(
        "UPDATE jobs SET state='leased', attempts=5, lease_expires_at=? WHERE stage='fix_build'",
        (iso(env.clock() - timedelta(seconds=1)),),
    )
    env.worker.run_once()
    assert (env.spec().status, env.spec().reasons) == (FixStatus.FAILED, ["job_dead"])


def test_pr_job_dead_keeps_the_built_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from firstline.connectors.base import PermanentError

    env = FixWorkerEnv(tmp_path, draft_pr_mode=Mode.SUGGEST)
    env.drain()
    env.fixes.approve(env.spec().id, APPROVER, env.queue)
    env.drain()
    outbox_id = env.spec().outbox_id
    assert outbox_id is not None
    env.fixes.approve_pr(outbox_id, APPROVER, env.queue)

    def gone(key: str) -> Any:
        raise PermanentError("no such issue")

    monkeypatch.setattr(env.source, "get_case", gone)
    env.worker.run_once()
    assert [r["state"] for r in env.jobs("fix_pr")] == ["dead"]
    assert env.spec().status is FixStatus.BUILT
    assert env.audit("fix.failed") == []


def test_each_pass_expires_a_shadowed_build_nobody_can_open(tmp_path: Path) -> None:
    env = FixWorkerEnv(tmp_path)  # draft_pr shadow: nothing will ever open the change
    env.drain()
    env.fixes.approve(env.spec().id, APPROVER, env.queue)
    env.drain()
    assert env.spec().status is FixStatus.BUILT
    env.clock.advance(int(timedelta(days=7, minutes=1).total_seconds()))
    env.worker.run_once()
    assert env.spec().status is FixStatus.EXPIRED
    assert env.fixes.blocking("fake", KEY) is None
    assert env.audit("fix.expired") == [{"from": "built", "spec_id": env.spec().id}]
