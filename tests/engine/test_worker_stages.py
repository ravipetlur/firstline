"""Stage-aware worker: the triage -> investigate handoff and investigate-job dispatch."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from investigate_support import (
    KEY,
    CallbackAgent,
    InvEnv,
    NoteLane,
    completed,
)

from firstline.agents.fake import FakeCodeAgent
from firstline.config import InvestigateConfig
from firstline.lanes.base import LaneContext, LaneResult
from firstline.ports.agent import AgentResult, InvestigationRequest
from firstline.store import JobQueue


class Crash(BaseException):
    """Simulates the process dying (not an Exception, so the worker cannot handle it)."""


@pytest.mark.parametrize("where", ["ack", "enqueue"])
def test_triage_ack_and_investigate_enqueue_are_atomic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    env = InvEnv(tmp_path)
    real_ack, real_enqueue = env.queue.ack, env.queue.enqueue

    def crash_ack(job: Any) -> bool:
        raise Crash()

    def crash_enqueue(*args: Any, **kwargs: Any) -> bool:
        if kwargs.get("stage") == "investigate":
            raise Crash()
        return real_enqueue(*args, **kwargs)

    if where == "ack":
        monkeypatch.setattr(env.queue, "ack", crash_ack)
    else:
        monkeypatch.setattr(env.queue, "enqueue", crash_enqueue)
    with pytest.raises(Crash):
        env.worker.run_once()
    # Triage proposals were submitted, but neither the ack nor the enqueue is committed.
    assert len(env.source.posted) == 1
    assert env.jobs("investigate") == []
    assert env.jobs("triage")[0]["state"] == "leased"

    monkeypatch.setattr(env.queue, "ack", real_ack)
    monkeypatch.setattr(env.queue, "enqueue", real_enqueue)
    env.clock.advance(301)  # the crashed worker's lease lapses; the job is replayed
    assert env.worker.run_once() is True
    assert env.jobs("triage")[0]["state"] == "done"
    assert len(env.jobs("investigate")) == 1
    assert len(env.source.posted) == 1  # the replayed triage note deduped in the outbox
    env.drain()
    assert len(env.jobs("investigate")) == 1  # exactly one, even after everything ran


def test_non_bug_route_enqueues_nothing(tmp_path: Path) -> None:
    env = InvEnv(tmp_path, route="support")
    env.drain()
    assert env.jobs("triage")[0]["state"] == "done"
    assert env.jobs("investigate") == []
    assert env.runs_of("investigate") == []


def test_disabled_lane_enqueues_nothing(tmp_path: Path) -> None:
    for env in (
        InvEnv(tmp_path, cfg=InvestigateConfig(enabled=False)),
        InvEnv(tmp_path, with_investigate=False),
    ):
        env.drain()
        assert env.jobs("investigate") == []


def test_investigate_job_with_lane_off_is_skipped(tmp_path: Path) -> None:
    env = InvEnv(tmp_path, with_investigate=False)
    env.queue.enqueue("fake", KEY, env.revision(), stage="investigate")
    env.drain()
    assert [r["state"] for r in env.jobs("investigate")] == ["done"]
    [(_, status, out)] = env.runs_of("investigate")
    assert (status, out) == ("skipped", {"reason": "disabled"})


def test_investigate_failure_keeps_triage_written(tmp_path: Path) -> None:
    def boom(req: InvestigationRequest) -> AgentResult:
        raise RuntimeError("agent crashed")

    env = InvEnv(tmp_path, agent=CallbackAgent(boom))
    env.worker.run_once()  # triage stage
    triage_before = env.outbox("triage")
    assert [r["outcome"] for r in triage_before if r["kind"] == "internal_note"] == ["written"]
    runs_before = env.runs_of("triage") + env.runs_of("assist")

    env.worker.run_once()  # investigate stage: the agent raises
    _, status, out = env.inv_run()
    assert status == "failed"
    assert "RuntimeError" in out["error"]
    assert [r["state"] for r in env.jobs("investigate")] == ["dead"]
    # Triage outcomes are untouched.
    assert [tuple(r) for r in env.outbox("triage")] == [tuple(r) for r in triage_before]
    assert env.runs_of("triage") + env.runs_of("assist") == runs_before
    assert [s for _, s, _ in runs_before] == ["done", "done"]
    assert len(env.source.posted) == 1
    assert env.outbox("investigate") == []


def test_investigate_uses_stored_verdict_not_recomputed(tmp_path: Path) -> None:
    agent = FakeCodeAgent({KEY: completed()})
    env = InvEnv(tmp_path, agent=agent)
    env.worker.run_once()  # triage stage: one model call
    assert env.provider.calls == 1
    # Change the stored verdict: the investigate stage must read it, not ask the model again.
    run_id, _, out = env.runs_of("triage")[0]
    out["output"]["priority"] = "p1"
    env.conn.execute("UPDATE runs SET output_json=? WHERE run_id=?", (json.dumps(out), run_id))
    env.worker.run_once()  # investigate stage
    assert env.provider.calls == 1
    assert len(agent.requests) == 1
    assert "priority=p1" in agent.requests[0].triage_summary
    assert env.inv_run()[1] == "done"


def test_investigate_without_triage_run_is_skipped(tmp_path: Path) -> None:
    agent = FakeCodeAgent({KEY: completed()})
    env = InvEnv(tmp_path, agent=agent)
    env.conn.execute("DELETE FROM jobs")
    env.queue.enqueue("fake", KEY, env.revision(), stage="investigate")
    env.drain()
    _, status, out = env.inv_run()
    assert (status, out["reason"]) == ("skipped", "no_triage_verdict")
    assert agent.requests == []
    assert [r["state"] for r in env.jobs("investigate")] == ["done"]


def test_withheld_triage_output_is_skipped(tmp_path: Path) -> None:
    agent = FakeCodeAgent({KEY: completed()})
    env = InvEnv(tmp_path, agent=agent)
    env.worker.run_once()
    run_id, _, _ = env.runs_of("triage")[0]
    env.conn.execute(
        "UPDATE runs SET output_json=? WHERE run_id=?",
        (json.dumps({"withheld": "scrub", "violations": ["mention"]}), run_id),
    )
    env.worker.run_once()
    assert env.inv_run()[2]["reason"] == "no_triage_verdict"
    assert agent.requests == []


def test_route_no_longer_qualifies_is_skipped(tmp_path: Path) -> None:
    agent = FakeCodeAgent({KEY: completed()})
    env = InvEnv(tmp_path, agent=agent)
    env.worker.run_once()
    run_id, _, out = env.runs_of("triage")[0]
    out["output"]["route"] = "feature"
    env.conn.execute("UPDATE runs SET output_json=? WHERE run_id=?", (json.dumps(out), run_id))
    env.worker.run_once()
    _, status, inv_out = env.inv_run()
    assert (status, inv_out["reason"], inv_out["route"]) == ("skipped", "route", "feature")
    assert agent.requests == []


def test_case_edited_between_stages_supersedes_before_start(tmp_path: Path) -> None:
    agent = FakeCodeAgent({KEY: completed()})
    env = InvEnv(tmp_path, agent=agent)
    env.worker.run_once()
    env.source.edit(KEY, body="Actually it is the DNS.")
    env.worker.run_once()
    assert agent.requests == []
    assert [s for _, s, _ in env.runs_of("engine")] == ["superseded"]
    assert env.runs_of("investigate") == []
    assert [r["state"] for r in env.jobs("investigate")] == ["done"]


def test_investigate_proposals_carry_the_job_stage(tmp_path: Path) -> None:
    env = InvEnv(tmp_path, agent=FakeCodeAgent({KEY: completed()}))
    env.drain()
    rows = env.outbox("investigate")
    assert [(r["kind"], r["outcome"]) for r in rows] == [
        ("investigation_note", "written"),
        ("slack_message", "written"),
    ]
    assert len(env.investigation_notes()) == 1
    # Triage and investigate Slack messages dedupe in separate stage buckets.
    assert len(env.notifier.sent) == 2


@pytest.mark.parametrize(("investigate", "limit"), [(True, 3), (False, 1)])
def test_every_claim_passes_stage_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, investigate: bool, limit: int
) -> None:
    env = InvEnv(
        tmp_path,
        cfg=InvestigateConfig(enabled=True, max_concurrent=3),
        with_investigate=investigate,
    )
    seen: list[Any] = []
    real = JobQueue.claim

    def spy(self: JobQueue, worker_id: str, *args: Any, **kwargs: Any) -> Any:
        seen.append(kwargs.get("stage_limits"))
        return real(self, worker_id, *args, **kwargs)

    monkeypatch.setattr(JobQueue, "claim", spy)
    env.drain()
    assert len(seen) >= 2
    # The fix stages are capped too, lane on or off (FixConfig's max_concurrent default 1).
    expected = {"investigate": limit, "fix_spec": 1, "fix_build": 1, "fix_pr": 1}
    assert seen == [expected] * len(seen)


def test_triage_job_still_runs_lanes_as_before(tmp_path: Path) -> None:
    env = InvEnv(tmp_path, route="support")
    env.worker.run_once()
    assert [s for _, s, _ in env.runs_of("triage")] == ["done"]
    assert [s for _, s, _ in env.runs_of("assist")] == ["done"]
    assert [r["stage"] for r in env.outbox()] == ["triage"] * len(env.outbox())


def test_submit_binds_proposal_stage_to_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The job is the authority on stage, as on source, key and revision: a proposal carrying
    # another stage is bound to its job's stage rather than refused as a stale fence.
    real_run = NoteLane.run

    def mislabelled(self: NoteLane, ctx: LaneContext) -> LaneResult:
        result = real_run(self, ctx)
        return LaneResult(
            result.output, [p.model_copy(update={"stage": "investigate"}) for p in result.proposals]
        )

    monkeypatch.setattr(NoteLane, "run", mislabelled)
    env = InvEnv(tmp_path, route="support")
    env.worker.run_once()
    assert [
        (r["kind"], r["stage"], r["outcome"]) for r in env.outbox() if r["kind"] == "internal_note"
    ] == [("internal_note", "triage", "written")]


def test_case_snapshot_cannot_fail_an_investigate_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The admin UI's case snapshot is an upsert per revision, recorded by the triage stage. The
    # investigate job shares that revision, so it never records one and cannot fail on it.
    env = InvEnv(tmp_path, agent=FakeCodeAgent({KEY: completed()}))
    env.worker.run_once()  # triage stage
    rows = env.conn.execute("SELECT key, revision FROM case_snapshots").fetchall()
    assert [tuple(r) for r in rows] == [(KEY, env.revision())]

    def broken(**kwargs: Any) -> None:
        raise RuntimeError("snapshot store broken")

    monkeypatch.setattr(env.worker._snapshots, "record", broken)
    env.worker.run_once()  # investigate stage
    assert [r["state"] for r in env.jobs("investigate")] == ["done"]
    _, status, _ = env.inv_run()
    assert status == "done"
    assert [r["kind"] for r in env.outbox("investigate")][0] == "investigation_note"
