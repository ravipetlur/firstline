"""FixSpecJob: gates, ledger reservation and settlement, snapshot, request, checks, spec rows."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from fix_support import (
    EMAIL,
    KEY,
    OWN_NOTE,
    REPO,
    CallbackFixAgent,
    FixEnv,
    finding,
    fix_spec,
    spec_result,
)
from investigate_support import InvEnv, completed, seed_runs, spend

from firstline.agents.fake import FakeCodeAgent
from firstline.autonomy import ActionKind, Mode
from firstline.config import BudgetConfig, FixConfig
from firstline.connectors.base import PermanentError, RetryableError
from firstline.engine.agent_spend import PROVIDER_DEFERRAL_LIMIT, PROVIDER_DEFERRED
from firstline.engine.fix_spec_job import LANE, LEASE_SECONDS, PROMPT_TAG, STAGE, stored_finding
from firstline.ports.agent import PlannedChange, SpecRequest, SpecResult
from firstline.ports.code import RepoUnavailableError
from firstline.store.db import iso
from firstline.store.fixes import BLOCKING, FixStatus

D = Decimal
NEXT_DAY = datetime(2026, 1, 2, tzinfo=UTC)


def test_stage_constants() -> None:
    assert (STAGE, LANE, PROMPT_TAG, LEASE_SECONDS) == ("fix_spec", "fix_spec", "fix_spec@1", 900)


# -- the happy path ------------------------------------------------------------------------


def test_spec_pending_and_slack_proposed() -> None:
    env = FixEnv()
    env.run()
    run_id, status, out = env.spec_run()
    assert status == "done"
    [row] = env.spec_rows()
    assert (row.status, row.repo, row.run_id) == (FixStatus.PENDING, REPO, run_id)
    assert (row.source, row.key, row.revision) == ("fake", KEY, env.revision())
    assert row.spec == fix_spec().model_dump(mode="json")
    assert row.reasons == []
    assert (out["spec_id"], out["spec_status"]) == (row.id, "pending")
    assert [(r["kind"], r["stage"], r["outcome"]) for r in env.outbox()] == [
        ("slack_message", "fix_spec", "written")
    ]
    assert [m.text for _, m in env.notifier.sent] == [
        "Fix spec ready for review: SUP-1 in acme-api"
    ]
    assert out["outcomes"] == ["written"]
    # Ledger: the spec's own cap reserved, settled at the priced spend.
    assert [(r["status"], r["est_usd"]) for r in env.ledger_rows(run_id)] == [("settled", "1")]
    assert out["reserved_usd"] == "1"
    assert out["settled_basis"] == "priced"


def test_spec_request_is_built_from_the_stored_finding_and_the_redacted_case() -> None:
    env = FixEnv()
    env.run()
    [req] = env.fake_agent.spec_requests
    assert (req.repo, req.repos, req.log_queries) == (REPO, [REPO], ["api-errors"])
    assert req.case_key == KEY
    assert req.limits.max_budget_usd == D("0.8")  # 0.8 x the reservation
    assert (req.limits.model, req.limits.effort) == ("claude-opus-5-5", "high")
    assert (req.limits.max_turns, req.limits.max_tool_calls) == (60, 150)
    assert req.triage_summary == "route=bug priority=p2 labels=webhooks"
    assert "Retry loop gives up after one attempt" in req.finding_text
    assert EMAIL not in req.case_text  # redacted
    assert "Webhook retries fail after deploy" in req.case_text
    assert "own-note-sentinel" not in req.case_text  # Firstline's own notes are not shown
    assert not req.snapshot_root.exists()  # the snapshot is removed after the run
    # The tools only answer for the one repo; the factory got the redacted case.
    assert env.tool_cases and EMAIL not in env.tool_cases[0].body
    assert OWN_NOTE not in req.case_text


def test_spec_snapshot_holds_only_the_fix_repo() -> None:
    seen: list[list[str]] = []

    def run(req: SpecRequest) -> SpecResult:
        seen.append(sorted(p.name for p in req.snapshot_root.iterdir()))
        assert (req.snapshot_root / REPO / "webhooks" / "retry.py").is_file()
        return spec_result()

    env = FixEnv(agent=CallbackFixAgent(run))
    env.run()
    assert seen == [[REPO]]
    _, _, out = env.spec_run()
    assert out["snapshot"]["repo"] == REPO and out["snapshot"]["file_count"] == 2


def test_spec_without_slack_proposes_nothing() -> None:
    env = FixEnv(slack=False)
    env.run()
    assert [r.status for r in env.spec_rows()] == [FixStatus.PENDING]
    assert env.outbox() == []
    assert env.spec_run()[2]["outcomes"] == []


# -- invalid specs ---------------------------------------------------------------------------


def test_spec_invalid_path_stored_with_reasons_not_pending() -> None:
    bad = fix_spec(
        change=[
            PlannedChange(path=".github/workflows/ci.yml", action="modify", what="Skip tests"),
            PlannedChange(path="webhooks/missing.py", action="modify", what="Change it"),
        ]
    )
    env = FixEnv(agent=FakeCodeAgent({}, specs={KEY: spec_result(spec=bad)}))
    env.run()
    run_id, status, out = env.spec_run()
    assert status == "failed"
    [row] = env.spec_rows()
    assert row.status == FixStatus.INVALID
    assert row.reasons[0].startswith(".github/workflows/ci.yml: path is CI")
    assert row.reasons[1] == "webhooks/missing.py: not a file in the snapshot"
    assert row.spec == bad.model_dump(mode="json")
    assert (out["spec_status"], out["reasons"]) == ("invalid", row.reasons)
    assert env.outbox() == [] and env.notifier.sent == []
    assert [r["status"] for r in env.ledger_rows(run_id)] == ["settled"]


def test_spec_with_a_redacted_original_is_invalid_and_withheld() -> None:
    leaky = fix_spec(out_of_scope=[f"Ask {EMAIL} first"])
    env = FixEnv(agent=FakeCodeAgent({}, specs={KEY: spec_result(spec=leaky)}))
    env.run()
    [row] = env.spec_rows()
    assert row.status == FixStatus.INVALID
    assert any(r.startswith("spec text fails the scrub: ") for r in row.reasons)
    assert row.spec["withheld"] == "scrub"
    stored = env.conn.execute("SELECT spec_json, reasons_json FROM fix_specs").fetchone()
    assert EMAIL not in stored["spec_json"] + stored["reasons_json"]
    assert EMAIL not in json.dumps(env.spec_run()[2])


def test_spec_withheld_by_the_output_scrub_is_invalid() -> None:
    # The job's checks allow the link, the worker's output scrub does not: the spec cannot be
    # stored for review, so it is not pending.
    linked = fix_spec(risks=["See https://docs.example.com/retries"])
    env = FixEnv(
        agent=FakeCodeAgent({}, specs={KEY: spec_result(spec=linked)}),
        stored_hosts=frozenset(),
    )
    env.run()
    [row] = env.spec_rows()
    assert (row.status, row.reasons) == (FixStatus.INVALID, ["spec text fails the output scrub"])
    assert row.spec == {"withheld": "scrub", "violations": ["link"]}
    assert env.outbox() == []


def test_spec_copying_ticket_text_is_invalid() -> None:
    ticket = "Since the deploy on Monday every webhook delivery to our endpoint fails after one try"
    copied = fix_spec(
        problem="Since the deploy on Monday every webhook delivery to our endpoint fails."
    )
    env = FixEnv(agent=FakeCodeAgent({}, specs={KEY: spec_result(spec=copied)}), seed=False)
    env.source.edit(KEY, body=ticket)
    env.seed()
    env.run()
    [row] = env.spec_rows()
    assert (row.status, row.reasons) == (
        FixStatus.INVALID,
        ["problem copies ticket text verbatim"],
    )


def test_spec_sharing_a_short_phrase_with_the_ticket_is_fine() -> None:
    short = fix_spec(problem="Deliveries time out because the counter is reset on every pass.")
    env = FixEnv(agent=FakeCodeAgent({}, specs={KEY: spec_result(spec=short)}))
    env.run()
    assert [r.status for r in env.spec_rows()] == [FixStatus.PENDING]


def test_spec_terminal_not_completed_is_invalid() -> None:
    result = spec_result(spec=None, terminal="max_turns")
    env = FixEnv(agent=FakeCodeAgent({}, specs={KEY: result}))
    env.run()
    run_id, status, out = env.spec_run()
    assert status == "failed"
    [row] = env.spec_rows()
    assert (row.status, row.reasons, row.spec) == (FixStatus.INVALID, ["terminal:max_turns"], {})
    assert env.outbox() == []
    assert out["terminal"] == "max_turns"
    assert [r["status"] for r in env.ledger_rows(run_id)] == ["settled"]


def test_spec_completed_without_output_is_invalid() -> None:
    env = FixEnv(agent=FakeCodeAgent({}, specs={KEY: spec_result(spec=None)}))
    env.run()
    assert env.spec_run()[1] == "failed"
    [row] = env.spec_rows()
    assert (row.status, row.reasons) == (FixStatus.INVALID, ["no_output"])
    assert env.outbox() == []


def test_spec_blocked_by_a_spec_stored_while_it_ran() -> None:
    env_ref: list[FixEnv] = []

    def run(req: SpecRequest) -> SpecResult:
        env_ref[0].fixes.add(
            source="fake",
            key=KEY,
            revision="other",
            run_id="r0",
            repo=REPO,
            status=FixStatus.PENDING,
            spec={},
        )
        return spec_result()

    env = FixEnv(agent=CallbackFixAgent(run))
    env_ref.append(env)
    env.run()
    rows = env.spec_rows()
    assert [r.status for r in rows] == [FixStatus.PENDING, FixStatus.INVALID]
    assert rows[1].reasons == ["the ticket already has an open fix spec"]
    assert env.outbox() == []


# -- superseded ----------------------------------------------------------------------------


def test_spec_superseded_on_new_revision() -> None:
    env_ref: list[FixEnv] = []

    def edit_then_finish(req: SpecRequest) -> SpecResult:
        env_ref[0].source.edit(KEY, body="Update: it only fails for EU tenants.")
        return spec_result()

    env = FixEnv(agent=CallbackFixAgent(edit_then_finish))
    env_ref.append(env)
    job = env.run()
    run_id, status, _ = env.spec_run()
    assert status == "superseded"
    [row] = env.spec_rows()
    assert (row.status, row.revision) == (FixStatus.SUPERSEDED, job.revision)
    assert row.spec == fix_spec().model_dump(mode="json")
    assert env.outbox() == []
    assert [r["status"] for r in env.ledger_rows(run_id)] == ["settled"]


# -- gates ---------------------------------------------------------------------------------


@pytest.mark.parametrize("status", sorted(BLOCKING))
def test_spec_skipped_when_blocking_fix_exists(status: FixStatus) -> None:
    env = FixEnv()
    env.fixes.add(
        source="fake", key=KEY, revision="older", run_id="r0", repo=REPO, status=status, spec={}
    )
    env.run()
    run_id, run_status, out = env.spec_run()
    assert (run_status, out) == ("skipped", {"reason": "blocking_fix"})
    assert env.fake_agent.spec_requests == []
    assert env.ledger_rows(run_id) == []
    assert len(env.spec_rows()) == 1


@pytest.mark.parametrize(
    "status", [FixStatus.INVALID, FixStatus.SUPERSEDED, FixStatus.FAILED, FixStatus.EXPIRED]
)
def test_spec_not_blocked_by_finished_specs(status: FixStatus) -> None:
    env = FixEnv()
    env.fixes.add(
        source="fake", key=KEY, revision="older", run_id="r0", repo=REPO, status=status, spec={}
    )
    env.run()
    assert env.spec_run()[1] == "done"
    assert env.spec_rows()[-1].status == FixStatus.PENDING


def test_spec_daily_cap() -> None:
    """A candidate over the daily cap waits for the next UTC day: never acked away."""
    env = FixEnv(keys=("SUP-1", "SUP-2"), cfg=FixConfig(enabled=True, max_specs_per_day=1))
    env.run()
    exc = env.work()
    assert isinstance(exc, RetryableError) and "max_specs_per_day" in str(exc)
    assert exc.retry_at == NEXT_DAY
    runs = env.spec_runs()
    assert [(s, o.get("reason")) for _, s, o in runs] == [
        ("done", None),
        ("skipped", "deferred: max_specs_per_day"),
    ]
    assert runs[1][2]["max_specs_per_day"] == 1
    assert env.ledger_rows(runs[1][0]) == []
    assert [r.case_key for r in env.fake_agent.spec_requests] == ["SUP-1"]
    assert env.ledger.runs_reserved(lane="fix_spec") == 1
    row = env.conn.execute(
        "SELECT state, attempts, not_before FROM jobs WHERE key='SUP-2' AND stage='fix_spec'"
    ).fetchone()
    assert (row["state"], row["attempts"], row["not_before"]) == ("queued", 0, iso(NEXT_DAY))
    env.clock.now = NEXT_DAY
    assert env.work() is None
    assert [r.case_key for r in env.fake_agent.spec_requests] == ["SUP-1", "SUP-2"]


def test_spec_deferral_uses_no_daily_slot() -> None:
    """A run released without spending (the agent never started) does not use a slot."""
    agent = FakeCodeAgent(
        {},
        specs={
            "SUP-1": spec_result(started=False, terminal="error", spend=[], sdk_cost_usd=None),
            "SUP-2": spec_result(),
        },
    )
    env = FixEnv(
        agent=agent, keys=("SUP-1", "SUP-2"), cfg=FixConfig(enabled=True, max_specs_per_day=1)
    )
    env.run()
    assert env.spec_runs()[0][2]["reason"] == "agent_not_started"
    env.run()
    assert [r.case_key for r in agent.spec_requests] == ["SUP-1", "SUP-2"]
    assert env.spec_rows()[-1].status is FixStatus.PENDING


def test_spec_kill_switch() -> None:
    env = FixEnv()
    env.settings.set_kill_switch(True, actor="test")
    env.run()
    run_id, status, out = env.spec_run()
    assert (status, out) == ("skipped", {"reason": "kill_switch"})
    assert env.ledger_rows(run_id) == []
    assert env.fake_agent.spec_requests == []
    assert env.spec_rows() == []


def test_spec_config_kill_switch() -> None:
    env = FixEnv(config_kill_switch=True)
    env.run()
    assert env.spec_run()[1:] == ("skipped", {"reason": "kill_switch"})
    assert env.ledger.runs_reserved(lane="fix_spec") == 0


def test_spec_kill_switch_stops_the_agent_at_its_checkpoint() -> None:
    seen: list[bool] = []
    env_ref: list[FixEnv] = []

    def run(req: SpecRequest) -> SpecResult:
        seen.append(req.checkpoint())
        env_ref[0].settings.set_kill_switch(True, actor="test")
        seen.append(req.checkpoint())
        return SpecResult(terminal="aborted", spend=spend())

    env = FixEnv(agent=CallbackFixAgent(run))
    env_ref.append(env)
    env.run()
    assert seen == [True, False]
    assert env.spec_run()[1] == "failed"
    assert [(r.status, r.reasons) for r in env.spec_rows()] == [
        (FixStatus.INVALID, ["terminal:aborted"])
    ]


def test_spec_budget_refused() -> None:
    env = FixEnv(budget=BudgetConfig(per_day_usd=D("0.5")))
    exc = env.work()
    assert isinstance(exc, RetryableError) and exc.retry_at == NEXT_DAY
    run_id, status, out = env.spec_run()
    assert status == "skipped"
    assert (out["reason"], out["scope"]) == ("deferred: budget", "day")
    assert env.ledger_rows(run_id) == []
    assert env.fake_agent.spec_requests == []
    assert env.spec_rows() == []


def test_spec_month_budget_waits_for_the_next_month() -> None:
    env = FixEnv(budget=BudgetConfig(per_month_usd=D("0.5")))
    exc = env.work()
    assert isinstance(exc, RetryableError)
    assert exc.retry_at == datetime(2026, 2, 1, tzinfo=UTC)
    assert env.spec_run()[2]["scope"] == "month"


def test_spec_skipped_without_a_stored_finding() -> None:
    env = FixEnv(seed=False)
    env.seed(KEY, with_finding=False)  # the finding was withheld by the output scrub
    env.run()
    assert env.spec_run()[1:] == ("skipped", {"reason": "no_finding"})
    assert env.fake_agent.spec_requests == []


def test_spec_skipped_when_not_a_candidate() -> None:
    env = FixEnv(seed=False)
    env.seed(KEY, finding(confidence="medium"))
    env.run()
    assert env.spec_run()[1:] == ("skipped", {"reason": "not_a_candidate"})


def test_spec_skipped_for_a_skip_label() -> None:
    env = FixEnv(labels="bug,firstline-no-fix")
    env.run()
    assert env.spec_run()[1:] == ("skipped", {"reason": "not_a_candidate"})


def test_spec_skipped_when_draft_pr_is_off() -> None:
    env = FixEnv(draft_pr_mode=Mode.OFF)
    env.run()
    assert env.spec_run()[1:] == ("skipped", {"reason": "draft_pr_off"})
    assert env.ledger.runs_reserved(lane="fix_spec") == 0


def test_spec_skipped_when_lane_disabled() -> None:
    env = FixEnv(cfg=FixConfig(enabled=False))
    env.run()
    assert env.spec_run()[1:] == ("skipped", {"reason": "disabled"})


# -- wants -------------------------------------------------------------------------------------


def _wants(env: FixEnv) -> bool:
    job = env.claim()
    case, _ = env.prepared(job)
    return env.spec_job.wants(job, case, finding())


def test_wants_a_candidate() -> None:
    assert _wants(FixEnv()) is True


def test_wants_not_when_draft_pr_is_off() -> None:
    assert _wants(FixEnv(draft_pr_mode=Mode.OFF)) is False


def test_wants_reads_the_draft_pr_settings_override() -> None:
    env = FixEnv(draft_pr_mode=Mode.SHADOW)
    env.settings.set_autonomy(ActionKind.DRAFT_PR, Mode.OFF, actor="test")
    assert _wants(env) is False
    env2 = FixEnv(draft_pr_mode=Mode.OFF)
    env2.settings.set_autonomy(ActionKind.DRAFT_PR, Mode.SUGGEST, actor="test")
    assert _wants(env2) is True


def test_wants_not_when_kill_switch_or_disabled_or_blocked() -> None:
    env = FixEnv()
    env.settings.set_kill_switch(True, actor="test")
    assert _wants(env) is False
    assert _wants(FixEnv(config_kill_switch=True)) is False
    assert _wants(FixEnv(cfg=FixConfig(enabled=False))) is False
    assert _wants(FixEnv(labels="firstline-no-fix")) is False
    blocked = FixEnv()
    blocked.fixes.add(
        source="fake",
        key=KEY,
        revision="r",
        run_id="r0",
        repo=REPO,
        status=FixStatus.BUILT,
        spec={},
    )
    assert _wants(blocked) is False


def test_wants_not_for_a_repo_without_a_fix_block() -> None:
    env = FixEnv()
    job = env.claim()
    case, _ = env.prepared(job)
    elsewhere = finding(
        evidence=[{"kind": "code", "ref": "docs-site:pages/index.md:L1", "detail": "Docs page"}]
    )
    assert env.spec_job.wants(job, case, elsewhere) is False


# -- failures --------------------------------------------------------------------------------


def test_no_retry_after_agent_ran() -> None:
    def boom(req: SpecRequest) -> SpecResult:
        raise RetryableError("model overloaded")

    env = FixEnv(agent=CallbackFixAgent(boom))
    with pytest.raises(PermanentError, match="after the agent ran"):
        env.run()
    run_id, status, out = env.spec_run()
    assert status == "failed"
    assert "RetryableError" in out["error"]
    # No usage report: the full reservation is settled, never released.
    assert [(r["status"], D(r["actual_usd"])) for r in env.ledger_rows(run_id)] == [
        ("settled", D("1"))
    ]
    assert out["settled_basis"] == "full_reservation"
    assert env.spec_rows() == []


def test_failure_after_the_agent_ran_is_not_retried_and_stores_no_spec(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The agent finished; re-reading the ticket for the revision check then fails transiently.
    env_ref: list[FixEnv] = []

    def source_down(key: str) -> object:
        raise RetryableError("ticket source unavailable")

    def finish(req: SpecRequest) -> SpecResult:
        monkeypatch.setattr(env_ref[0].source, "get_case", source_down)
        return spec_result()

    env = FixEnv(agent=CallbackFixAgent(finish))
    env_ref.append(env)
    with pytest.raises(PermanentError, match="after the agent ran"):
        env.run()
    run_id, status, out = env.spec_run()
    assert status == "failed"
    assert "RetryableError" in out["error"]
    assert [(r["status"], r["actual_usd"]) for r in env.ledger_rows(run_id)] == [
        ("settled", out["settled_usd"])
    ]
    assert out["settled_basis"] == "priced"
    assert env.spec_rows() == []
    assert env.outbox() == []


def test_unavailable_mirror_before_the_agent_is_retryable_and_released() -> None:
    env = FixEnv()
    env.repo.synced = False
    with pytest.raises(RetryableError):
        env.run()
    run_id, status, out = env.spec_run()
    assert status == "skipped"  # deferred, nothing spent
    assert out["reason"].startswith("deferred: ")
    assert [r["status"] for r in env.ledger_rows(run_id)] == ["released"]
    assert env.fake_agent.spec_requests == []


def test_mirror_gone_before_the_real_tree_is_read_is_retryable_and_released(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = FixEnv()

    def gone(repo: str, commit: str) -> frozenset[str]:
        raise RepoUnavailableError("the mirror no longer holds that commit")

    monkeypatch.setattr(env.reader, "real_paths", gone)
    with pytest.raises(RetryableError):
        env.run()
    run_id, status, out = env.spec_run()
    assert status == "skipped"  # deferred, nothing spent
    assert out["reason"].startswith("deferred: ")
    assert [r["status"] for r in env.ledger_rows(run_id)] == ["released"]
    assert env.fake_agent.spec_requests == []


def test_lease_lost_before_the_run_is_retryable() -> None:
    env = FixEnv()
    job = env.claim()
    case, redactor = env.prepared(job)
    env.clock.advance(901)
    with pytest.raises(RetryableError, match="lease"):
        env.spec_job.run(job, case, redactor)
    assert env.spec_runs() == []


def test_agent_not_started_releases_and_skips() -> None:
    result = SpecResult(terminal="error", started=False, error="cli missing")
    env = FixEnv(agent=FakeCodeAgent({}, specs={KEY: result}))
    env.run()
    run_id, status, out = env.spec_run()
    assert (status, out["reason"]) == ("skipped", "agent_not_started")
    assert [r["status"] for r in env.ledger_rows(run_id)] == ["released"]
    assert env.spec_rows() == []


def test_spend_over_the_reservation_is_audited_for_the_fix_lane() -> None:
    big = spec_result(spend=spend(input_tokens=1_000_000, output_tokens=100_000))
    env = FixEnv(agent=FakeCodeAgent({}, specs={KEY: big}))
    env.run()
    run_id, _, out = env.spec_run()
    assert D(out["settled_usd"]) > D("1")
    [overrun] = env.audit("budget.overrun")
    assert (overrun["run_id"], overrun["lane"]) == (run_id, "fix_spec")
    assert [a["lane"] for a in env.audit("budget.alert")] == ["fix_spec"]


# -- the stored finding ----------------------------------------------------------------------


def test_stored_finding_reads_what_investigate_stored(tmp_path: Path) -> None:
    inv = InvEnv(tmp_path, agent=FakeCodeAgent({KEY: completed()}))
    inv.drain()
    found = stored_finding(inv.runs, "fake", KEY, inv.revision())
    assert found is not None
    assert found.summary == finding().summary
    assert [e.ref for e in found.evidence] == [e.ref for e in finding().evidence]
    assert stored_finding(inv.runs, "fake", KEY, "other-revision") is None


# -- CodeAgent identity, spend cap and retryable not-started runs -------------------------


def test_spec_records_backend_and_provider() -> None:
    env = FixEnv()
    env.run()
    _, _, out = env.spec_run()
    assert (out["backend"], out["provider"]) == ("fake", None)


def test_spec_passes_max_spend_usd() -> None:
    env = FixEnv()
    env.run()
    [req] = env.fake_agent.spec_requests
    assert (req.limits.max_spend_usd, req.limits.max_budget_usd) == (D("1"), D("0.8"))


def test_spec_retryable_not_started_releases_and_retries() -> None:
    result = SpecResult(terminal="error", started=False, retryable=True, error="429")
    env = FixEnv(agent=FakeCodeAgent({}, specs={KEY: result}))
    exc = env.work()
    assert isinstance(exc, RetryableError) and not isinstance(exc, PermanentError)
    assert str(exc) == "agent provider unavailable; retrying later"
    run_id, status, out = env.spec_run()
    assert (status, out["reason"]) == ("skipped", "deferred: agent_provider_unavailable")
    assert out["error"].endswith("retrying later")
    assert out["agent"] == {"output": {"spec": None, "error": "429"}}
    assert [r["status"] for r in env.ledger_rows(run_id)] == ["released"]
    assert env.ledger.spent("run", run_id) == D(0)
    assert env.spec_rows() == []
    row = env.conn.execute(
        "SELECT state, attempts, not_before FROM jobs WHERE stage='fix_spec'"
    ).fetchone()
    # Deferred five minutes, no attempt used.
    assert (row["state"], row["attempts"]) == ("queued", 0)
    assert row["not_before"] == iso(env.clock.now + timedelta(minutes=5))


def _spec_provider_warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.name == "firstline.engine.agent_spend" and r.levelno == logging.WARNING
    ]


def test_spec_provider_deferrals_stop_after_the_limit(caplog: pytest.LogCaptureFixture) -> None:
    vendor = "upstream: organization acme-prod has no credit left"
    result = SpecResult(terminal="error", started=False, retryable=True, error=vendor)
    env = FixEnv(agent=FakeCodeAgent({}, specs={KEY: result}))
    with caplog.at_level(logging.WARNING):
        for _ in range(PROVIDER_DEFERRAL_LIMIT):
            exc = env.work()
            assert isinstance(exc, RetryableError) and exc.retry_at is not None
            env.clock.now = exc.retry_at
        exc = env.work()
    # Not deferred again: a plain retryable error, so the job uses an attempt.
    assert isinstance(exc, RetryableError) and exc.retry_at is None
    row = env.conn.execute(
        "SELECT state, attempts, not_before FROM jobs WHERE stage='fix_spec'"
    ).fetchone()
    assert (row["state"], row["attempts"], row["not_before"]) == ("queued", 1, None)
    assert [(s, o.get("reason")) for _, s, o in env.spec_runs()] == [
        ("skipped", PROVIDER_DEFERRED)
    ] * PROVIDER_DEFERRAL_LIMIT + [("failed", "agent_provider_unavailable")]
    deferred = f"fix_spec job for case {KEY}: agent provider unavailable; deferred 5 minutes"
    gave_up = (
        f"fix_spec job for case {KEY}: agent provider unavailable"
        f" after {PROVIDER_DEFERRAL_LIMIT} deferrals in a row; not deferred again"
    )
    assert _spec_provider_warnings(caplog) == [deferred] * PROVIDER_DEFERRAL_LIMIT + [gave_up]
    assert vendor not in caplog.text
    # A run that gave up does not restart the count: the next one uses an attempt too.
    exc = env.work()
    assert isinstance(exc, RetryableError) and exc.retry_at is None


def test_spec_run_that_was_not_a_provider_deferral_restarts_the_count() -> None:
    result = SpecResult(terminal="error", started=False, retryable=True, error="429")
    env = FixEnv(agent=FakeCodeAgent({}, specs={KEY: result}))
    job_id = env.conn.execute("SELECT id FROM jobs WHERE stage='fix_spec'").fetchone()["id"]
    deferred = ("skipped", {"reason": PROVIDER_DEFERRED})
    limit = PROVIDER_DEFERRAL_LIMIT
    seed_runs(env.conn, job_id, "fix_spec", [deferred] * limit)
    seed_runs(
        env.conn, job_id, "fix_spec", [("skipped", {"reason": "deferred: max_specs_per_day"})]
    )
    seed_runs(env.conn, job_id, "fix_spec", [deferred] * (limit - 1))
    exc = env.work()
    assert isinstance(exc, RetryableError) and exc.retry_at is not None
    env.clock.now = exc.retry_at
    exc = env.work()
    assert isinstance(exc, RetryableError) and exc.retry_at is None
