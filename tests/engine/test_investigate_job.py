"""InvestigateJob: gates, ledger reservation and settlement, snapshots, request and checks."""

from __future__ import annotations

import logging
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from investigate_support import (
    EMAIL,
    KEY,
    REPO,
    SHA,
    SPEND_USD,
    T0,
    CallbackAgent,
    FakeExporter,
    FakeTools,
    InvEnv,
    completed,
    finding,
    seed_runs,
    spend,
)

from firstline.agents.fake import FakeCodeAgent
from firstline.config import BudgetConfig, InvestigateConfig
from firstline.connectors.base import PermanentError, RetryableError
from firstline.engine.agent_spend import PROVIDER_DEFERRAL_LIMIT, PROVIDER_DEFERRED
from firstline.lanes.investigate import RepoEntry, RepoMatch
from firstline.ports.agent import (
    AgentResult,
    Evidence,
    InvestigationRequest,
    ModelSpend,
    ToolError,
)
from firstline.store.db import iso

D = Decimal


def _triage_then_investigate(env: InvEnv) -> None:
    assert env.worker.run_once() is True  # triage stage
    assert [r["state"] for r in env.jobs("investigate")] == ["queued"]
    assert env.worker.run_once() is True  # investigate stage


# -- budget ------------------------------------------------------------------------------


def test_investigate_reserves_stage_cap_above_global_per_run(tmp_path: Path) -> None:
    agent = FakeCodeAgent({KEY: completed()})
    env = InvEnv(
        tmp_path,
        agent=agent,
        budget=BudgetConfig(per_run_usd=D("1")),
        cfg=InvestigateConfig(enabled=True, max_usd_per_run=D("2")),
    )
    _triage_then_investigate(env)
    run_id, status, out = env.inv_run()
    assert status == "done"
    assert [(r["status"], r["est_usd"]) for r in env.ledger_rows(run_id)] == [("settled", "2")]
    assert out["reserved_usd"] == "2"
    assert agent.requests[0].limits.max_budget_usd == D("1.6")  # 0.8 x the reservation


def test_day_cap_blocks_investigate_refused(tmp_path: Path) -> None:
    agent = FakeCodeAgent({KEY: completed()})
    env = InvEnv(tmp_path, agent=agent, budget=BudgetConfig(per_day_usd=D("1")))
    _triage_then_investigate(env)
    run_id, status, out = env.inv_run()
    assert status == "refused"
    assert (out["reason"], out["scope"]) == ("budget", "day")
    assert env.ledger_rows(run_id) == []
    assert agent.requests == []
    assert env.exporter.roots == []
    assert [r["state"] for r in env.jobs("investigate")] == ["done"]


def test_kill_switch_skips_before_reserve(tmp_path: Path) -> None:
    agent = FakeCodeAgent({KEY: completed()})
    env = InvEnv(tmp_path, agent=agent)
    env.worker.run_once()
    env.settings.set_kill_switch(True, actor="test")
    env.worker.run_once()
    run_id, status, out = env.inv_run()
    assert (status, out) == ("skipped", {"reason": "kill_switch"})
    assert env.ledger_rows(run_id) == []
    assert agent.requests == []
    assert env.exporter.roots == []


def test_config_kill_switch_skips_before_reserve(tmp_path: Path) -> None:
    # safety.kill_switch in the config stops investigations too, not only writes.
    agent = FakeCodeAgent({KEY: completed()})
    env = InvEnv(tmp_path, agent=agent, config_kill_switch=True)
    _triage_then_investigate(env)
    run_id, status, out = env.inv_run()
    assert (status, out) == ("skipped", {"reason": "kill_switch"})
    assert env.ledger_rows(run_id) == []
    assert env.ledger.runs_reserved(lane="investigate") == 0
    assert agent.requests == []
    assert env.exporter.roots == []


def _set_config_switch(env: InvEnv) -> None:
    env.investigate._config_kill_switch = True  # pyright: ignore[reportPrivateUsage]


def test_config_kill_switch_stops_after_an_export(tmp_path: Path) -> None:
    env_ref: list[InvEnv] = []
    exporter = FakeExporter(after_export=lambda repo: _set_config_switch(env_ref[0]))
    agent = FakeCodeAgent({KEY: completed()})
    env = InvEnv(tmp_path, agent=agent, repos=_two_repos(), exporter=exporter)
    env_ref.append(env)
    _triage_then_investigate(env)
    run_id, status, out = env.inv_run()
    assert (status, out["reason"]) == ("skipped", "kill_switch")
    assert len(exporter.roots) == 1
    assert agent.requests == []
    assert [r["status"] for r in env.ledger_rows(run_id)] == ["released"]


def test_config_kill_switch_stops_the_agent_at_its_checkpoint(tmp_path: Path) -> None:
    seen: list[bool] = []
    env_ref: list[InvEnv] = []

    def run(req: InvestigationRequest) -> AgentResult:
        seen.append(req.checkpoint())
        _set_config_switch(env_ref[0])
        seen.append(req.checkpoint())
        return AgentResult(terminal="aborted", spend=spend())

    env = InvEnv(tmp_path, agent=CallbackAgent(run))
    env_ref.append(env)
    _triage_then_investigate(env)
    assert seen == [True, False]
    assert env.inv_run()[1] == "failed"


def test_max_per_day_counts_reserved_runs(tmp_path: Path) -> None:
    # The first run reaches the reservation and then fails (export error, reservation
    # released): it still counts, so the second case is skipped.
    exporter = FakeExporter(fail=PermanentError("repo unreachable"))
    agent = FakeCodeAgent({})
    env = InvEnv(
        tmp_path,
        agent=agent,
        exporter=exporter,
        keys=("SUP-1", "SUP-2"),
        cfg=InvestigateConfig(enabled=True, max_per_day=1),
    )
    env.drain()
    runs = env.runs_of("investigate")
    assert [(s, o.get("reason")) for _, s, o in runs] == [
        ("failed", None),
        ("skipped", "max_per_day"),
    ]
    assert [r["status"] for r in env.ledger_rows(runs[0][0])] == ["released"]
    assert env.ledger_rows(runs[1][0]) == []
    assert len(exporter.roots) == 1


def test_max_per_day_ignores_runs_refused_before_reservation(tmp_path: Path) -> None:
    agent = FakeCodeAgent({})
    env = InvEnv(
        tmp_path,
        agent=agent,
        keys=("SUP-1", "SUP-2"),
        cfg=InvestigateConfig(enabled=True, max_per_day=1),
    )
    env.settings.set_kill_switch(True, actor="test")
    env.drain()  # both investigations skipped by the kill switch: neither reached the ledger
    reasons = [o["reason"] for _, _, o in env.runs_of("investigate")]
    assert reasons == ["kill_switch", "kill_switch"]
    assert env.ledger.runs_reserved(lane="investigate") == 0


# -- settlement --------------------------------------------------------------------------


def test_case_edited_during_run_superseded_spend_settled(tmp_path: Path) -> None:
    env_ref: list[InvEnv] = []

    def edit_then_finish(req: InvestigationRequest) -> AgentResult:
        env_ref[0].source.edit(KEY, body="Update: it only fails for EU tenants.")
        return completed()

    env = InvEnv(tmp_path, agent=CallbackAgent(edit_then_finish))
    env_ref.append(env)
    _triage_then_investigate(env)
    run_id, status, out = env.inv_run()
    assert status == "superseded"
    assert [(r["status"], D(r["actual_usd"])) for r in env.ledger_rows(run_id)] == [
        ("settled", SPEND_USD)
    ]
    assert env.outbox("investigate") == []
    assert env.investigation_notes() == []
    assert out["agent"]["output"]["finding"]["summary"] == finding().summary  # stored, not written


def test_max_budget_terminal_failed_spend_settled(tmp_path: Path) -> None:
    result = AgentResult(terminal="max_budget", spend=spend(), sdk_cost_usd=D("0.61"), turns=9)
    env = InvEnv(tmp_path, agent=FakeCodeAgent({KEY: result}))
    _triage_then_investigate(env)
    run_id, status, out = env.inv_run()
    assert status == "failed"
    assert out["terminal"] == "max_budget"
    assert [(r["status"], D(r["actual_usd"])) for r in env.ledger_rows(run_id)] == [
        ("settled", SPEND_USD)
    ]
    assert (D(out["settled_usd"]), out["sdk_cost_usd"]) == (SPEND_USD, "0.61")
    assert env.outbox("investigate") == []
    assert [r["outcome"] for r in env.outbox("triage") if r["kind"] == "internal_note"] == [
        "written"
    ]
    assert [r["state"] for r in env.jobs("investigate")] == ["done"]


@pytest.mark.parametrize("terminal", ["max_turns", "no_output", "error"])
def test_other_unfinished_terminals_fail_and_propose_nothing(tmp_path: Path, terminal: str) -> None:
    result = AgentResult.model_validate({"terminal": terminal, "spend": spend()})
    env = InvEnv(tmp_path, agent=FakeCodeAgent({KEY: result}))
    _triage_then_investigate(env)
    run_id, status, out = env.inv_run()
    assert (status, out["terminal"]) == ("failed", terminal)
    assert [r["status"] for r in env.ledger_rows(run_id)] == ["settled"]
    assert env.outbox("investigate") == []


def test_aborted_without_spend_settles_full_reservation(tmp_path: Path) -> None:
    env = InvEnv(tmp_path, agent=FakeCodeAgent({KEY: AgentResult(terminal="aborted")}))
    _triage_then_investigate(env)
    run_id, status, out = env.inv_run()
    assert status == "failed"
    assert [(r["status"], D(r["actual_usd"])) for r in env.ledger_rows(run_id)] == [
        ("settled", D("2"))
    ]
    assert out["settled_basis"] == "full_reservation"
    assert env.outbox("investigate") == []


def test_error_without_usage_settles_full_reservation(tmp_path: Path) -> None:
    env = InvEnv(tmp_path, agent=FakeCodeAgent({KEY: AgentResult(terminal="error")}))
    _triage_then_investigate(env)
    run_id, status, out = env.inv_run()
    assert status == "failed"
    assert [(r["status"], D(r["actual_usd"])) for r in env.ledger_rows(run_id)] == [
        ("settled", D("2"))
    ]
    assert out["settled_basis"] == "full_reservation"


def test_no_output_without_usage_settles_full_reservation(tmp_path: Path) -> None:
    env = InvEnv(tmp_path, agent=FakeCodeAgent({KEY: AgentResult(terminal="no_output")}))
    _triage_then_investigate(env)
    run_id, status, out = env.inv_run()
    assert status == "failed"
    assert [(r["status"], D(r["actual_usd"])) for r in env.ledger_rows(run_id)] == [
        ("settled", D("2"))
    ]
    assert out["settled_basis"] == "full_reservation"


@pytest.mark.parametrize("terminal", ["completed", "max_turns", "max_budget"])
def test_any_terminal_without_usage_settles_full_reservation(tmp_path: Path, terminal: str) -> None:
    result = AgentResult.model_validate(
        {"terminal": terminal, "finding": finding() if terminal == "completed" else None}
    )
    env = InvEnv(tmp_path, agent=FakeCodeAgent({KEY: result}))
    _triage_then_investigate(env)
    run_id, _, out = env.inv_run()
    assert [D(r["actual_usd"]) for r in env.ledger_rows(run_id)] == [D("2")]
    assert out["settled_basis"] == "full_reservation"


@pytest.mark.parametrize(
    "error", ["managed settings present", "the investigate agent needs a POSIX host"]
)
def test_agent_not_started_releases_and_skips(tmp_path: Path, error: str) -> None:
    # The adapter proved no Messages request was made: nothing is booked (Ruling AB).
    result = AgentResult(terminal="error", started=False, error=error)
    env = InvEnv(tmp_path, agent=FakeCodeAgent({KEY: result}))
    _triage_then_investigate(env)
    run_id, status, out = env.inv_run()
    assert status == "skipped"
    assert out["reason"] == "agent_not_started"
    assert out["agent"] == {"output": {"finding": None, "error": error}}
    assert [r["status"] for r in env.ledger_rows(run_id)] == ["released"]
    assert "settled_usd" not in out
    assert env.ledger.spent("run", run_id) == D(0)
    assert env.outbox("investigate") == []
    assert [r["state"] for r in env.jobs("investigate")] == ["done"]  # not retried


def test_started_error_still_settles_full_reservation(tmp_path: Path) -> None:
    result = AgentResult(terminal="error", started=True, error="agent run failed")
    env = InvEnv(tmp_path, agent=FakeCodeAgent({KEY: result}))
    _triage_then_investigate(env)
    run_id, status, out = env.inv_run()
    assert status == "failed"
    assert [(r["status"], D(r["actual_usd"])) for r in env.ledger_rows(run_id)] == [
        ("settled", D("2"))
    ]
    assert out["settled_basis"] == "full_reservation"


def test_aborted_with_sdk_cost_settles_sdk_cost(tmp_path: Path) -> None:
    result = AgentResult(terminal="aborted", sdk_cost_usd=D("0.37"))
    env = InvEnv(tmp_path, agent=FakeCodeAgent({KEY: result}))
    _triage_then_investigate(env)
    run_id, status, out = env.inv_run()
    assert status == "failed"
    assert [(r["status"], D(r["actual_usd"])) for r in env.ledger_rows(run_id)] == [
        ("settled", D("0.37"))
    ]
    assert (out["settled_basis"], out["sdk_cost_usd"]) == ("sdk_cost", "0.37")


def test_agent_exception_settles_full_reservation(tmp_path: Path) -> None:
    def boom(req: InvestigationRequest) -> AgentResult:
        raise RuntimeError("sdk subprocess died")

    env = InvEnv(tmp_path, agent=CallbackAgent(boom))
    _triage_then_investigate(env)
    run_id, status, _ = env.inv_run()
    assert status == "failed"
    assert [(r["status"], D(r["actual_usd"])) for r in env.ledger_rows(run_id)] == [
        ("settled", D("2"))
    ]


def test_overrun_audited(tmp_path: Path) -> None:
    big = completed(spend=spend(input_tokens=100_000, output_tokens=200_000))  # 0.4 + 4.0
    env = InvEnv(tmp_path, agent=FakeCodeAgent({KEY: big}))
    _triage_then_investigate(env)
    run_id, status, _ = env.inv_run()
    assert status == "done"
    assert [D(r["actual_usd"]) for r in env.ledger_rows(run_id)] == [D("4.4")]  # never capped
    [detail] = env.audit("budget.overrun")
    assert detail["run_id"] == run_id
    assert (D(detail["reserved_usd"]), D(detail["settled_usd"])) == (D("2"), D("4.4"))
    [alert] = env.audit("budget.alert")  # in the ledger's own alert shape
    assert (alert["scope"], alert["run_id"], alert["essential"]) == ("run", run_id, False)
    assert (D(alert["cap"]), D(alert["would_spend"])) == (D("2"), D("4.4"))


def test_no_overrun_audit_within_reservation(tmp_path: Path) -> None:
    env = InvEnv(tmp_path, agent=FakeCodeAgent({KEY: completed()}))
    _triage_then_investigate(env)
    assert env.audit("budget.overrun") == []
    assert env.audit("budget.alert") == []


def test_unpriced_model_settles_conservatively(tmp_path: Path) -> None:
    result = completed(
        spend=[ModelSpend(model="mystery-model", input_tokens=10, output_tokens=10)],
        sdk_cost_usd=D("3.5"),
    )
    env = InvEnv(tmp_path, agent=FakeCodeAgent({KEY: result}))
    _triage_then_investigate(env)
    run_id, _, out = env.inv_run()
    assert [D(r["actual_usd"]) for r in env.ledger_rows(run_id)] == [D("3.5")]
    assert out["settled_basis"] == "unpriced"


# -- snapshots ---------------------------------------------------------------------------


def test_snapshot_dir_removed_after_run(tmp_path: Path) -> None:
    seen: list[bool] = []

    def look(req: InvestigationRequest) -> AgentResult:
        seen.append((req.snapshot_root / REPO / "webhooks" / "retry.py").is_file())
        return completed()

    env = InvEnv(tmp_path, agent=CallbackAgent(look))
    _triage_then_investigate(env)
    assert seen == [True]
    [root] = env.exporter.roots
    assert not root.exists()
    assert env.inv_run()[1] == "done"


def test_read_only_snapshot_is_still_removed(tmp_path: Path) -> None:
    env = InvEnv(
        tmp_path, agent=FakeCodeAgent({KEY: completed()}), exporter=FakeExporter(read_only=True)
    )
    _triage_then_investigate(env)
    [root] = env.exporter.roots
    assert not root.exists()
    assert env.inv_run()[1] == "done"


def test_request_build_failure_releases_reservation(tmp_path: Path) -> None:
    env = InvEnv(tmp_path, agent=FakeCodeAgent({KEY: completed()}))

    def broken_factory(case: Any, redactor: Any) -> Any:
        raise RuntimeError("tools unavailable")

    env.investigate._tools_factory = broken_factory  # pyright: ignore[reportPrivateUsage]
    _triage_then_investigate(env)
    run_id, status, _ = env.inv_run()
    assert status == "failed"
    assert [r["status"] for r in env.ledger_rows(run_id)] == ["released"]
    [root] = env.exporter.roots
    assert not root.exists()


def test_repo_selection_failure_releases_reservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import firstline.engine.investigate_job as job_module

    def broken(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("catalog entry unreadable")

    monkeypatch.setattr(job_module, "select_repos", broken)
    agent = FakeCodeAgent({KEY: completed()})
    env = InvEnv(tmp_path, agent=agent)
    _triage_then_investigate(env)
    run_id, status, out = env.inv_run()
    assert status == "failed"
    assert "catalog entry unreadable" in out["error"]
    assert [r["status"] for r in env.ledger_rows(run_id)] == ["released"]
    assert agent.requests == []


def test_temp_dir_failure_releases_reservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import types

    import firstline.engine.investigate_job as job_module

    def no_space(**kwargs: Any) -> Any:
        raise OSError("no space left on device")

    monkeypatch.setattr(job_module, "tempfile", types.SimpleNamespace(TemporaryDirectory=no_space))
    agent = FakeCodeAgent({KEY: completed()})
    env = InvEnv(tmp_path, agent=agent)
    _triage_then_investigate(env)
    run_id, status, _ = env.inv_run()
    assert status == "failed"
    assert [r["status"] for r in env.ledger_rows(run_id)] == ["released"]
    assert agent.requests == []


def test_failed_settle_after_agent_error_releases_and_keeps_the_agent_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sqlite3

    def boom(req: InvestigationRequest) -> AgentResult:
        raise RuntimeError("sdk subprocess died")

    def broken_settle(*args: Any, **kwargs: Any) -> None:
        raise sqlite3.OperationalError("disk I/O error")

    env = InvEnv(tmp_path, agent=CallbackAgent(boom))
    assert env.worker.run_once() is True  # triage settles its own calls normally
    monkeypatch.setattr(env.ledger, "settle", broken_settle)
    assert env.worker.run_once() is True
    run_id, status, out = env.inv_run()
    assert status == "failed"
    assert "sdk subprocess died" in out["error"]  # the cause, not the settle error
    assert [r["status"] for r in env.ledger_rows(run_id)] == ["released"]  # never left open
    assert [r["state"] for r in env.jobs("investigate")] == ["dead"]


def test_snapshot_dir_removed_when_agent_raises(tmp_path: Path) -> None:
    def boom(req: InvestigationRequest) -> AgentResult:
        raise RuntimeError("crash")

    env = InvEnv(tmp_path, agent=CallbackAgent(boom))
    _triage_then_investigate(env)
    [root] = env.exporter.roots
    assert not root.exists()


def test_snapshot_metadata_recorded(tmp_path: Path) -> None:
    env = InvEnv(tmp_path, agent=FakeCodeAgent({KEY: completed()}))
    _triage_then_investigate(env)
    out = env.inv_run()[2]
    assert out["repos"] == [REPO]
    # SnapshotInfo's counts and flags only: never file lists or skipped paths
    assert out["snapshots"] == [
        {
            "repo": REPO,
            "commit": SHA,
            "file_count": 1,
            "skipped_total": 0,
            "truncated": False,
            "truncated_reason": None,
        }
    ]
    assert "snapshot_skips" not in out


def test_unavailable_repo_is_a_per_repo_skip(tmp_path: Path) -> None:
    other = "billing-api"
    repos = [
        RepoEntry(name=REPO, match=RepoMatch(routes=["bug"])),
        RepoEntry(name=other, match=RepoMatch(routes=["bug"])),
    ]
    agent = FakeCodeAgent({KEY: completed()})
    env = InvEnv(tmp_path, agent=agent, repos=repos, exporter=FakeExporter(unavailable=[other]))
    _triage_then_investigate(env)
    _, status, out = env.inv_run()
    assert status == "done"
    assert out["repos"] == [REPO, other]
    assert [s["repo"] for s in out["snapshots"]] == [REPO]
    assert out["snapshot_skips"] == [{"repo": other, "reason": "repo_unavailable"}]
    [req] = agent.requests
    assert req.repos == [REPO]  # the agent is only told about repos it can read


def test_no_repo_available_still_investigates_logs_only(tmp_path: Path) -> None:
    agent = FakeCodeAgent({KEY: completed()})
    env = InvEnv(tmp_path, agent=agent, exporter=FakeExporter(unavailable=[REPO]))
    _triage_then_investigate(env)
    _, status, out = env.inv_run()
    assert out["snapshots"] == []
    assert out["snapshot_skips"] == [{"repo": REPO, "reason": "repo_unavailable"}]
    [req] = agent.requests
    assert req.repos == []
    # the scripted code evidence cannot be verified without a snapshot
    assert status == "done"
    assert out["agent"]["output"]["finding"]["evidence"] == []


def _two_repos() -> list[RepoEntry]:
    return [
        RepoEntry(name=REPO, match=RepoMatch(routes=["bug"])),
        RepoEntry(name="billing-api", match=RepoMatch(routes=["bug"])),
    ]


def test_lease_lost_between_exports_releases_and_retries(tmp_path: Path) -> None:
    # The first export outlasts the 900 s lease: the run must not go on to the next export or
    # the agent (another worker may hold the job by now), and nothing stays reserved.
    env_ref: list[InvEnv] = []
    lapsed: list[str] = []

    def slow_first(repo: str) -> None:
        if not lapsed:
            lapsed.append(repo)
            env_ref[0].clock.advance(901)

    exporter = FakeExporter(after_export=slow_first)
    agent = FakeCodeAgent({KEY: completed()})
    env = InvEnv(tmp_path, agent=agent, repos=_two_repos(), exporter=exporter)
    env_ref.append(env)
    _triage_then_investigate(env)
    [(run_id, status, out)] = env.runs_of("investigate")
    assert status == "failed"
    assert "lease lost" in out["error"]
    assert len(exporter.roots) == 1  # billing-api was never exported
    assert agent.requests == []
    assert [r["status"] for r in env.ledger_rows(run_id)] == ["released"]
    assert [r["state"] for r in env.jobs("investigate")] == ["queued"]  # retried, not dead

    env.drain()  # the retry runs from a fresh root with a fresh reservation
    runs = env.runs_of("investigate")
    assert [s for _, s, _ in runs] == ["failed", "done"]
    assert [r["status"] for r in env.ledger_rows(runs[1][0])] == ["settled"]
    assert len(agent.requests) == 1


def test_lease_extended_after_each_export(tmp_path: Path) -> None:
    # Two exports of 600 s each (the code reader's per-export budget): 1200 s in all, past one
    # 900 s lease, so the lease must be extended between them and again before the agent.
    env_ref: list[InvEnv] = []
    seen: list[bool] = []

    def slow(repo: str) -> None:
        env_ref[0].clock.advance(600)

    def run(req: InvestigationRequest) -> AgentResult:
        seen.append(req.checkpoint())  # False once the lease lapsed (it is never revived)
        return completed()

    env = InvEnv(
        tmp_path,
        agent=CallbackAgent(run),
        repos=_two_repos(),
        exporter=FakeExporter(after_export=slow),
    )
    env_ref.append(env)
    _triage_then_investigate(env)
    _, status, out = env.inv_run()
    assert seen == [True]
    assert status == "done"
    assert [s["repo"] for s in out["snapshots"]] == [REPO, "billing-api"]


def test_kill_switch_during_exports_skips_and_releases(tmp_path: Path) -> None:
    env_ref: list[InvEnv] = []

    def kill(repo: str) -> None:
        env_ref[0].settings.set_kill_switch(True, actor="test")

    exporter = FakeExporter(after_export=kill)
    agent = FakeCodeAgent({KEY: completed()})
    env = InvEnv(tmp_path, agent=agent, repos=_two_repos(), exporter=exporter)
    env_ref.append(env)
    _triage_then_investigate(env)
    run_id, status, out = env.inv_run()
    assert (status, out["reason"]) == ("skipped", "kill_switch")
    assert len(exporter.roots) == 1  # no further export once the switch is on
    assert agent.requests == []
    assert [r["status"] for r in env.ledger_rows(run_id)] == ["released"]
    assert not exporter.roots[0].exists()


def test_retried_run_exports_into_a_fresh_root(tmp_path: Path) -> None:
    # The exporter refuses an existing <root>/<repo>, so a retry must not reuse a run root.
    exporter = FakeExporter(fail_once=RetryableError("mirror busy"))
    env = InvEnv(tmp_path, agent=FakeCodeAgent({KEY: completed()}), exporter=exporter)
    env.drain()
    runs = env.runs_of("investigate")
    assert [s for _, s, _ in runs] == ["failed", "done"]
    first, second = exporter.roots
    assert first != second
    assert not first.exists() and not second.exists()


def test_tool_errors_are_recorded_on_the_run(tmp_path: Path) -> None:
    def run(req: InvestigationRequest) -> AgentResult:
        for call in (
            lambda: req.tools.summarize_logs("api-errors", {}, 24),
            lambda: req.tools.recent_changes(REPO, None, 7),
        ):
            with pytest.raises(ToolError):
                call()
        return completed()

    env = InvEnv(tmp_path, agent=CallbackAgent(run), tools=FakeTools(refuse=True))
    _triage_then_investigate(env)
    _, status, out = env.inv_run()
    assert status == "done"
    assert out["tool_errors"]["output"] == [
        {"tool": "logs_summarize", "error": "logs unavailable (temporary)", "retryable": True},
        {
            "tool": "recent_changes",
            "error": "repo not available (mirror not synced)",
            "retryable": False,
        },
    ]


# -- request, lease and checkpoint -------------------------------------------------------


def test_request_fields(tmp_path: Path) -> None:
    agent = FakeCodeAgent({KEY: completed()})
    env = InvEnv(tmp_path, agent=agent)
    _triage_then_investigate(env)
    [req] = agent.requests
    run_id = env.inv_run()[0]
    assert (req.case_key, req.run_id) == (KEY, run_id)
    assert EMAIL not in req.case_text
    assert "<EMAIL_" not in req.case_text  # placeholders are escaped like triage input
    assert "\\u003cEMAIL_" in req.case_text
    assert "\\u003cfail\\u003e" in req.case_text
    assert "Webhook retries" in req.case_text
    assert req.triage_summary == "route=bug priority=p2 labels=webhooks"
    assert req.repos == [REPO]
    assert req.log_queries == ["api-errors"]
    assert req.limits.model == "claude-opus-5-5"
    assert (req.limits.max_turns, req.limits.max_tool_calls) == (40, 60)
    assert req.limits.max_budget_usd == D("1.6")
    # The tools are built for the redacted case.
    [tool_case] = env.tool_cases
    assert EMAIL not in tool_case.body


def test_case_text_is_the_whole_case_without_firstline_notes(tmp_path: Path) -> None:
    # The agent sees what triage and assist see (comments, fields, status), so a repro step
    # in a comment reaches it; Firstline's own notes stay out (Ruling AC).
    from firstline.case import Comment
    from firstline.connectors.fake import FAKE_BOT_ID

    human = Comment(
        id="c1",
        author_id="customer-7",
        body=f"Repro: send two webhooks within a second. Mail {EMAIL} if needed.",
        created=T0,
    )
    agent = FakeCodeAgent({KEY: completed()})
    env = InvEnv(tmp_path, agent=agent, comments=[human])
    _triage_then_investigate(env)
    raw = env.source.get_case(KEY)
    # the customer's comment, then the assist note triage posted before the agent ran
    assert [c.author_id for c in raw.comments][:2] == ["customer-7", FAKE_BOT_ID]
    [req] = agent.requests
    assert "Repro: send two webhooks within a second." in req.case_text
    assert EMAIL not in req.case_text  # redacted, as the title and body are
    assert '"component": "webhooks"' in req.case_text
    assert '"status": "open"' in req.case_text
    assert "Check the retry settings" not in req.case_text  # the assist note, by the bot
    assert FAKE_BOT_ID not in req.case_text


def test_first_action_renews_lease_to_900s(tmp_path: Path) -> None:
    leases: list[str] = []
    env_ref: list[InvEnv] = []

    def look(req: InvestigationRequest) -> AgentResult:
        leases.append(env_ref[0].jobs("investigate")[0]["lease_expires_at"])
        return completed()

    env = InvEnv(tmp_path, agent=CallbackAgent(look))
    env_ref.append(env)
    _triage_then_investigate(env)
    assert leases == [iso(env.clock() + _seconds(900))]


def _seconds(n: int) -> Any:
    from datetime import timedelta

    return timedelta(seconds=n)


def test_checkpoint_renews_and_reports_lease_and_kill_switch(tmp_path: Path) -> None:
    results: list[Any] = []
    env_ref: list[InvEnv] = []

    def run(req: InvestigationRequest) -> AgentResult:
        env = env_ref[0]
        env.clock.advance(600)
        results.append(req.checkpoint())  # renews to now + 900
        results.append(
            env.jobs("investigate")[0]["lease_expires_at"] == iso(env.clock() + _seconds(900))
        )
        env.settings.set_kill_switch(True, actor="test")
        results.append(req.checkpoint())
        env.settings.set_kill_switch(False, actor="test")
        results.append(req.checkpoint())
        return AgentResult(terminal="aborted", spend=spend())

    env = InvEnv(tmp_path, agent=CallbackAgent(run))
    env_ref.append(env)
    _triage_then_investigate(env)
    assert results == [True, True, False, True]


def test_checkpoint_never_revives_a_lapsed_lease(tmp_path: Path) -> None:
    results: list[Any] = []
    env_ref: list[InvEnv] = []

    def run(req: InvestigationRequest) -> AgentResult:
        env = env_ref[0]
        env.clock.advance(901)  # the lease lapsed (another worker may now hold the slot)
        results.append(req.checkpoint())
        results.append(env.jobs("investigate")[0]["lease_expires_at"] < iso(env.clock()))
        return AgentResult(terminal="aborted")

    env = InvEnv(tmp_path, agent=CallbackAgent(run))
    env_ref.append(env)
    _triage_then_investigate(env)
    assert results == [False, True]


def test_checkpoint_false_once_job_reclaimed(tmp_path: Path) -> None:
    results: list[bool] = []
    env_ref: list[InvEnv] = []

    def run(req: InvestigationRequest) -> AgentResult:
        env = env_ref[0]
        env.conn.execute("UPDATE jobs SET fence = fence + 1 WHERE stage='investigate'")
        results.append(req.checkpoint())
        return AgentResult(terminal="aborted")

    env = InvEnv(tmp_path, agent=CallbackAgent(run))
    env_ref.append(env)
    _triage_then_investigate(env)
    assert results == [False]


# -- output checks -----------------------------------------------------------------------


def test_recorded_tool_calls_feed_evidence_checks(tmp_path: Path) -> None:
    def run(req: InvestigationRequest) -> AgentResult:
        req.tools.summarize_logs("api-errors", {}, 24)
        req.tools.recent_changes(REPO, None, 7)
        evidence = [
            Evidence(kind="log", ref="api-errors@24h", detail="Timeouts spike"),
            Evidence(kind="change", ref=SHA[:10], detail="Backoff tuned"),
            Evidence(kind="log", ref="db-slow@24h", detail="never called"),
            Evidence(kind="change", ref="fffffffffff", detail="never returned"),
        ]
        return completed(finding=finding(evidence=evidence))

    env = InvEnv(tmp_path, agent=CallbackAgent(run))
    _triage_then_investigate(env)
    _, status, out = env.inv_run()
    assert status == "done"
    kept = out["agent"]["output"]["finding"]["evidence"]
    assert [e["ref"] for e in kept] == ["api-errors@24h", SHA[:10]]
    assert len(out["agent"]["output"]["dropped"]) == 2
    [note] = env.investigation_notes()
    assert "db-slow" not in note.to_plain()


def test_slack_message_names_the_ticket(tmp_path: Path) -> None:
    env = InvEnv(tmp_path, agent=FakeCodeAgent({KEY: completed()}))
    _triage_then_investigate(env)
    texts = [m.text for _, m in env.notifier.sent]
    [investigated] = [t for t in texts if "investigated" in t]
    assert investigated.startswith(f"[{KEY}] Firstline investigated a bug report")
    assert any(t.startswith(f"[{KEY}] ") and "triaged as" in t for t in texts)  # same form


def test_unverified_evidence_forces_low_and_no_slack(tmp_path: Path) -> None:
    bad = finding(
        evidence=[Evidence(kind="code", ref=f"{REPO}:webhooks/retry.py:L90-L99", detail="x")]
    )
    env = InvEnv(tmp_path, agent=FakeCodeAgent({KEY: completed(finding=bad)}))
    _triage_then_investigate(env)
    assert [r["kind"] for r in env.outbox("investigate")] == ["investigation_note"]
    [note] = env.investigation_notes()
    assert "Confidence: low" in note.to_plain()


def test_note_refused_by_scrub_withholds_slack_and_stored_finding(tmp_path: Path) -> None:
    hostile = finding(likely_cause="Ping @channel now, the retry loop is broken.")
    env = InvEnv(tmp_path, agent=FakeCodeAgent({KEY: completed(finding=hostile)}))
    _triage_then_investigate(env)
    _, status, out = env.inv_run()
    assert status == "done"
    assert [(r["kind"], r["outcome"]) for r in env.outbox("investigate")] == [
        ("investigation_note", "refused_scrub")
    ]
    assert out["outcomes"] == ["refused_scrub"]
    assert out["agent"] == {"withheld": "scrub", "violations": ["mention"]}
    assert "tool_calls" in out  # the tool-call audit is kept apart from the model output


def test_tool_call_audit_stored(tmp_path: Path) -> None:
    from firstline.ports.agent import ToolCallRecord

    calls = [
        ToolCallRecord(tool="Read", arg_shape={"file_path": "x.py"}, result_chars=10, allowed=True),
        ToolCallRecord(
            tool="Bash",
            arg_shape={"command": "<str len=9>"},
            result_chars=0,
            allowed=False,
            reason="tool not allowed",
        ),
    ]
    env = InvEnv(tmp_path, agent=FakeCodeAgent({KEY: completed(tool_calls=calls)}))
    _triage_then_investigate(env)
    out = env.inv_run()[2]
    assert [c["tool"] for c in out["tool_calls"]["output"]] == ["Read", "Bash"]
    assert out["tool_calls"]["output"][1]["allowed"] is False
    assert out["turns"] == 6
    assert out["terminal"] == "completed"


def test_shadow_mode_records_without_posting(tmp_path: Path) -> None:
    from firstline.autonomy import Mode

    env = InvEnv(tmp_path, agent=FakeCodeAgent({KEY: completed()}), autonomy=Mode.SHADOW)
    _triage_then_investigate(env)
    assert [(r["kind"], r["outcome"]) for r in env.outbox("investigate")] == [
        ("investigation_note", "shadowed"),
        ("slack_message", "shadowed"),
    ]
    assert env.source.posted == []


# -- sources without internal notes (Ruling AD) ------------------------------------------

GH_KEY = "example-org/widget-api#7"


def test_github_issue_investigated_when_slack_can_carry_the_finding(tmp_path: Path) -> None:
    agent = FakeCodeAgent({GH_KEY: completed()})
    env = InvEnv(tmp_path, agent=agent, source_name="github", keys=(GH_KEY,))
    _triage_then_investigate(env)
    assert env.inv_run()[1] == "done"
    assert [(r["kind"], r["outcome"]) for r in env.outbox("investigate")] == [
        ("investigation_note", "refused_unsupported"),  # GitHub comments are public
        ("slack_message", "written"),
    ]


@pytest.mark.parametrize(
    ("slack", "slack_when"), [(False, "needs_engineering"), (True, "never"), (False, "never")]
)
def test_github_issue_not_investigated_without_a_slack_path(
    tmp_path: Path, slack: bool, slack_when: str
) -> None:
    # Its note is refused for GitHub in every mode: with no Slack path nobody could see it.
    agent = FakeCodeAgent({GH_KEY: completed()})
    env = InvEnv(
        tmp_path,
        agent=agent,
        source_name="github",
        keys=(GH_KEY,),
        slack=slack,
        cfg=InvestigateConfig(enabled=True, slack_when=slack_when),  # type: ignore[arg-type]
    )
    assert env.worker.run_once() is True  # triage
    assert [r["state"] for r in env.jobs()] == ["done"]
    assert env.jobs("investigate") == []
    assert env.drain() == 0
    assert agent.requests == []


def test_source_with_internal_notes_investigated_without_slack(tmp_path: Path) -> None:
    env = InvEnv(
        tmp_path,
        agent=FakeCodeAgent({KEY: completed()}),
        slack=False,
        cfg=InvestigateConfig(enabled=True, slack_when="never"),
    )
    _triage_then_investigate(env)
    assert env.inv_run()[1] == "done"
    assert [r["kind"] for r in env.outbox("investigate")] == ["investigation_note"]


def test_queued_github_job_without_a_slack_path_skips_before_reserving(tmp_path: Path) -> None:
    # A job queued earlier (say, before notify was removed from the config) spends nothing.
    agent = FakeCodeAgent({GH_KEY: completed()})
    env = InvEnv(tmp_path, agent=agent, source_name="github", keys=(GH_KEY,), slack=False)
    assert env.worker.run_once() is True  # triage: no investigate job
    env.queue.enqueue("github", GH_KEY, env.revision(GH_KEY), stage="investigate")
    assert env.worker.run_once() is True
    run_id, status, out = env.inv_run()
    assert (status, out) == ("skipped", {"reason": "no_visible_output"})
    assert env.ledger_rows(run_id) == []
    assert agent.requests == []
    assert env.exporter.roots == []


# -- minors: stored output, ledger prompt sha, repo binding -----------------------------


def test_finding_is_stored_when_the_revision_check_fails(tmp_path: Path) -> None:
    # M3: a transient source error after the agent must not lose the paid finding.
    env_ref: list[InvEnv] = []

    def run(req: InvestigationRequest) -> AgentResult:
        def down(key: str) -> Any:
            raise RetryableError("source briefly down")

        env_ref[0].source.get_case = down  # type: ignore[method-assign]
        return completed()

    env = InvEnv(tmp_path, agent=CallbackAgent(run))
    env_ref.append(env)
    _triage_then_investigate(env)
    _, status, out = env.inv_run()
    assert status == "failed"
    assert "source briefly down" in out["error"]
    assert out["agent"]["output"]["finding"]["summary"] == finding().summary
    assert [r["state"] for r in env.jobs("investigate")] == ["dead"]  # never paid for twice


def test_ledger_rows_carry_the_investigate_prompt_sha(tmp_path: Path) -> None:
    # M4
    from firstline import prompts

    env = InvEnv(tmp_path, agent=FakeCodeAgent({KEY: completed()}))
    _triage_then_investigate(env)
    run_id = env.inv_run()[0]
    [row] = env.conn.execute(
        "SELECT prompt_tag, prompt_sha FROM ledger WHERE run_id=?", (run_id,)
    ).fetchall()
    assert (row["prompt_tag"], row["prompt_sha"]) == (
        "investigate@1",
        prompts.load("investigate@1").sha256,
    )


@pytest.mark.parametrize("active", [True, False, None])
def test_sandbox_state_is_stored(tmp_path: Path, active: bool | None) -> None:
    # M6
    env = InvEnv(tmp_path, agent=FakeCodeAgent({KEY: completed(sandbox_active=active)}))
    _triage_then_investigate(env)
    assert env.inv_run()[2]["sandbox_active"] is active


def test_recent_changes_refuses_a_repo_outside_this_run(tmp_path: Path) -> None:
    # M12: only the run's repos; a sha from any other repo never becomes citable.
    errors: list[str] = []

    def run(req: InvestigationRequest) -> AgentResult:
        with pytest.raises(ToolError) as exc:
            req.tools.recent_changes("billing-api", None, 7)
        errors.append(str(exc.value))
        evidence = [Evidence(kind="change", ref=SHA[:10], detail="Backoff tuned")]
        return completed(finding=finding(evidence=evidence))

    tools = FakeTools()
    env = InvEnv(tmp_path, agent=CallbackAgent(run), tools=tools)
    _triage_then_investigate(env)
    _, status, out = env.inv_run()
    assert status == "done"
    assert tools.calls == []  # the port was never asked
    assert errors == [f"repo is not part of this investigation (repos: {REPO})"]
    assert out["agent"]["output"]["finding"]["evidence"] == []
    assert out["tool_errors"]["output"][0]["tool"] == "recent_changes"


def test_recent_changes_answers_for_a_repo_of_this_run(tmp_path: Path) -> None:
    def run(req: InvestigationRequest) -> AgentResult:
        assert req.tools.recent_changes(REPO, None, 7)[0][0] == SHA
        return completed()

    tools = FakeTools()
    env = InvEnv(tmp_path, agent=CallbackAgent(run), tools=tools)
    _triage_then_investigate(env)
    assert tools.calls == [("changes", REPO)]


# -- CodeAgent identity, spend cap and retryable not-started runs -------------------------


def test_investigate_records_backend_and_provider(tmp_path: Path) -> None:
    env = InvEnv(tmp_path, agent=FakeCodeAgent({KEY: completed()}))
    _triage_then_investigate(env)
    _, _, out = env.inv_run()
    assert (out["backend"], out["provider"]) == ("fake", None)


def test_investigate_passes_max_spend_usd(tmp_path: Path) -> None:
    agent = FakeCodeAgent({KEY: completed()})
    env = InvEnv(tmp_path, agent=agent)
    _triage_then_investigate(env)
    limits = agent.requests[0].limits
    assert (limits.max_spend_usd, limits.max_budget_usd) == (D("2"), D("1.6"))


def test_investigate_retryable_not_started_releases_and_retries(tmp_path: Path) -> None:
    result = AgentResult(terminal="error", started=False, retryable=True, error="429")
    env = InvEnv(tmp_path, agent=FakeCodeAgent({KEY: result}))
    _triage_then_investigate(env)
    run_id, status, out = env.inv_run()
    # A retryable error (not the permanent one an agent that ran gets): the job is deferred.
    assert status == "skipped"
    assert out["reason"] == "deferred: agent_provider_unavailable"
    assert out["error"].endswith("agent provider unavailable; retrying later")
    assert out["agent"] == {"output": {"finding": None, "error": "429"}}
    assert [r["status"] for r in env.ledger_rows(run_id)] == ["released"]
    assert env.ledger.spent("run", run_id) == D(0)
    assert "settled_usd" not in out
    [job] = env.jobs("investigate")
    not_before = env.conn.execute(
        "SELECT not_before FROM jobs WHERE id=?", (job["id"],)
    ).fetchone()["not_before"]
    # Deferred five minutes, no attempt used.
    assert (job["state"], job["attempts"]) == ("queued", 0)
    assert not_before == iso(env.clock.now + timedelta(minutes=5))


# -- the daily cap and provider deferrals -----------------------------------------------


class _Flaky:
    """An agent whose provider is unavailable for the first `down` runs, then answers."""

    backend = "fake"
    provider: str | None = None

    def __init__(self, down: int) -> None:
        self.down = down
        self.calls = 0

    def investigate(self, req: Any) -> AgentResult:
        self.calls += 1
        if self.calls <= self.down:
            return AgentResult(terminal="error", started=False, retryable=True, error="429")
        return completed()

    def draft_spec(self, req: Any) -> Any:
        raise AssertionError("never")

    def build_fix(self, req: Any) -> Any:
        raise AssertionError("never")


def test_provider_deferrals_do_not_use_the_daily_cap(tmp_path: Path) -> None:
    agent = _Flaky(down=4)
    env = InvEnv(tmp_path, agent=agent, cfg=InvestigateConfig(enabled=True, max_per_day=3))
    env.worker.run_once()  # triage, which queues the investigate job
    for _ in range(5):
        env.worker.run_once()
        env.clock.advance(5 * 60)
    runs = env.runs_of("investigate")
    assert [(s, o.get("reason")) for _, s, o in runs] == [
        ("skipped", "deferred: agent_provider_unavailable")
    ] * 4 + [("done", None)]
    assert agent.calls == 5
    assert [r["state"] for r in env.jobs("investigate")] == ["done"]

    # Past the deferral bound: the runs that gave up waiting (an attempt each, nothing spent)
    # use no slot either, so once the provider is back the investigation runs.
    gave_up = 3  # as many as the cap, which they would fill if they counted
    agent = _Flaky(down=PROVIDER_DEFERRAL_LIMIT + gave_up)
    env = InvEnv(tmp_path, agent=agent, cfg=InvestigateConfig(enabled=True, max_per_day=gave_up))
    env.worker.run_once()  # triage
    for _ in range(PROVIDER_DEFERRAL_LIMIT + gave_up + 1):
        env.worker.run_once()
        env.clock.advance(5 * 60)
    runs = env.runs_of("investigate")
    assert [(s, o.get("reason")) for _, s, o in runs] == (
        [("skipped", PROVIDER_DEFERRED)] * PROVIDER_DEFERRAL_LIMIT
        + [("failed", "agent_provider_unavailable")] * gave_up
        + [("done", None)]
    )
    assert [(r["state"], r["attempts"]) for r in env.jobs("investigate")] == [("done", gave_up + 1)]
    # Only the run that spent counts toward the cap.
    assert (
        env.ledger.runs_reserved(
            lane="investigate", except_run_reasons=(PROVIDER_DEFERRED, "agent_provider_unavailable")
        )
        == 1
    )


_SPEND_LOG = "firstline.engine.agent_spend"
_DEFERRED_LOG = f"investigate job for case {KEY}: agent provider unavailable; deferred 5 minutes"
_GAVE_UP_LOG = (
    f"investigate job for case {KEY}: agent provider unavailable"
    f" after {PROVIDER_DEFERRAL_LIMIT} deferrals in a row; not deferred again"
)


def _provider_warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.name == _SPEND_LOG and r.levelno == logging.WARNING
    ]


def test_provider_deferral_logs_one_fixed_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    vendor = "upstream: organization acme-prod has no credit left"
    result = AgentResult(terminal="error", started=False, retryable=True, error=vendor)
    env = InvEnv(tmp_path, agent=FakeCodeAgent({KEY: result}))
    env.worker.run_once()  # triage
    with caplog.at_level(logging.WARNING):
        env.worker.run_once()
    assert _provider_warnings(caplog) == [_DEFERRED_LOG]
    assert vendor not in caplog.text


def test_provider_deferrals_stop_after_the_limit_and_use_attempts(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """About an hour of five-minute deferrals (no attempt used), then the job stops waiting:
    each run uses an attempt (a run that gave up does not restart the count) until the job is
    dead-lettered."""
    agent = _Flaky(down=10_000)
    env = InvEnv(tmp_path, agent=agent)
    env.worker.run_once()  # triage
    with caplog.at_level(logging.WARNING):
        for _ in range(PROVIDER_DEFERRAL_LIMIT):
            env.worker.run_once()
            [job] = env.jobs("investigate")
            assert (job["state"], job["attempts"]) == ("queued", 0)
            env.clock.advance(5 * 60)
        env.worker.run_once()
        [job] = env.jobs("investigate")
        assert (job["state"], job["attempts"]) == ("queued", 1)
        not_before = env.conn.execute(
            "SELECT not_before FROM jobs WHERE id=?", (job["id"],)
        ).fetchone()["not_before"]
        assert not_before is None  # not deferred: claimable again at once
        env.drain()
    [job] = env.jobs("investigate")
    assert job["state"] == "dead"
    runs = env.runs_of("investigate")
    gave_up = [("failed", "agent_provider_unavailable")] * 5  # the queue's five attempts
    assert [(s, o.get("reason")) for _, s, o in runs] == [
        ("skipped", PROVIDER_DEFERRED)
    ] * PROVIDER_DEFERRAL_LIMIT + gave_up
    assert agent.calls == PROVIDER_DEFERRAL_LIMIT + 5
    assert (
        _provider_warnings(caplog) == [_DEFERRED_LOG] * PROVIDER_DEFERRAL_LIMIT + [_GAVE_UP_LOG] * 5
    )


def test_a_run_that_was_not_a_provider_deferral_restarts_the_count(tmp_path: Path) -> None:
    env = InvEnv(tmp_path, agent=_Flaky(down=10_000))
    env.worker.run_once()  # triage
    [job] = env.jobs("investigate")
    deferred = ("skipped", {"reason": PROVIDER_DEFERRED})
    other = ("failed", {"error": "RetryableError: investigate lease lost"})
    limit = PROVIDER_DEFERRAL_LIMIT
    seed_runs(env.conn, job["id"], "investigate", [deferred] * limit + [other])
    seed_runs(env.conn, job["id"], "investigate", [deferred] * (limit - 1))
    # Another lane's runs of the same job are not this stage's deferrals.
    seed_runs(env.conn, job["id"], "triage", [deferred] * 3)
    env.worker.run_once()  # the limit-th deferral since the other run: still deferred
    [job] = env.jobs("investigate")
    assert (job["state"], job["attempts"]) == ("queued", 0)
    env.clock.advance(5 * 60)
    env.worker.run_once()  # one more would pass the limit: an attempt is used
    [job] = env.jobs("investigate")
    assert (job["state"], job["attempts"]) == ("queued", 1)


def test_cap_reached_by_real_runs_still_skips(tmp_path: Path) -> None:
    env = InvEnv(
        tmp_path,
        agent=FakeCodeAgent({"SUP-1": completed(), "SUP-2": completed()}),
        keys=("SUP-1", "SUP-2"),
        cfg=InvestigateConfig(enabled=True, max_per_day=1),
    )
    env.drain()
    runs = env.runs_of("investigate")
    assert [(s, o.get("reason")) for _, s, o in runs] == [
        ("done", None),
        ("skipped", "max_per_day"),
    ]
