"""FixBuildJob: the fix_build stage (gates, workspace, agent, checks, draft PR) and fix_pr."""

from __future__ import annotations

import json
import re
import threading
from decimal import Decimal
from typing import Any, cast

import pytest
from fix_support import (
    APPROVER,
    EMAIL,
    GOOD_EDIT,
    KEY,
    REPO,
    SHA,
    BuildEnv,
    CallbackBuildAgent,
    build_report,
    build_result,
    finding,
    fix_spec,
)

from firstline.agents.claude_sdk import build_user_message
from firstline.agents.fake import ScriptedBuild, ScriptedEdit
from firstline.autonomy import Mode
from firstline.config import BudgetConfig, FixConfig
from firstline.connectors.base import PermanentError, RetryableError
from firstline.connectors.container_fake import FakeTestRunner
from firstline.engine import fix_build_job
from firstline.engine.fix_build_job import (
    BUILD_STAGE,
    LANE,
    LEASE_SECONDS,
    PR_STAGE,
    PROMPT_TAG,
)
from firstline.engine.fix_tools import BuildTools
from firstline.lanes.fix import WORD_JOINER
from firstline.ports.agent import BuildRequest, BuildResult, Evidence, ToolError
from firstline.ports.codehost import NotSentError
from firstline.ports.tests import TestRun
from firstline.store.fixes import FixStatus

D = Decimal
SENTINEL = "ticket-sentinel-7f3a"


def test_stage_constants() -> None:
    assert (BUILD_STAGE, PR_STAGE, LANE, PROMPT_TAG, LEASE_SECONDS) == (
        "fix_build",
        "fix_pr",
        "fix_build",
        "fix_build@1",
        900,
    )


# -- the happy path ------------------------------------------------------------------------


def test_build_happy_path_proposes_draft_pr_shadowed() -> None:
    env = BuildEnv()
    env.run_build()
    run_id, status, out = env.build_run()
    assert status == "done"
    spec = env.spec()
    [row] = env.outbox_rows()
    assert (spec.status, spec.build_run_id, spec.outbox_id) == (FixStatus.BUILT, run_id, row["id"])
    assert (row["kind"], row["stage"], row["outcome"]) == ("draft_pr", "fix_build", "shadowed")
    assert out["outcomes"] == ["shadowed"]
    assert env.host.opened == []
    # The redacted diff, the test runs and the report are on the build run (R3).
    diff = out["diff"]["output"]
    assert "--- a/webhooks/retry.py" in diff
    assert "+line 10 of the retry loop, counter kept across passes" in diff
    assert "-line 10 of the retry loop" in diff
    assert "+++ b/tests/test_retry_attempts.py" in diff
    assert out["test_runs"]["output"] == [
        {
            "exit_code": 0,
            "duration_s": 1.5,
            "timed_out": False,
            "stopped": False,
            "error": None,
            "passed": True,
            "output_tail": "3 passed in 1.50s",
        }
    ]
    assert out["report"]["output"] == build_report().model_dump(mode="json")
    assert (out["spec_id"], out["spec_status"]) == (spec.id, "built")
    # The build's own cap is reserved and settled at the priced spend.
    assert [r["status"] for r in env.ledger_rows(run_id)] == ["settled"]
    assert out["reserved_usd"] == "5" and out["settled_basis"] == "priced"


def test_build_draft_pr_is_built_from_the_change_the_spec_and_the_config() -> None:
    env = BuildEnv(branch="release")
    env.run_build()
    run_id, _, _ = env.build_run()
    proposal = env.proposal(env.outbox_rows()[0])
    pr = proposal.pr
    assert pr is not None
    assert (proposal.run_id, proposal.stage, proposal.key) == (run_id, "fix_build", KEY)
    assert (pr.repo, pr.upstream, pr.fork, pr.base_branch) == (
        REPO,
        "acme/acme-api",
        "firstline-bot/acme-api",
        "release",  # the branch the catalog's RepoSpec tracks
    )
    assert pr.branch == f"firstline/sup-1-{run_id[:8]}"
    assert pr.title == fix_spec().title
    assert pr.marker == f"firstline:run={run_id}"
    assert pr.change.base_commit == SHA and pr.change.repo == REPO
    assert [(f.path, f.action) for f in pr.change.files] == [
        ("tests/test_retry_attempts.py", "create"),
        ("webhooks/retry.py", "modify"),
    ]
    body = pr.body
    assert f"approved by {APPROVER}" in body
    assert f"Ticket: {KEY}" in body
    assert "- Run 1: passed (1.5 s)" in body
    assert body.endswith(pr.marker)
    assert "Moved the retry counter out of the loop." in body


def test_build_auto_opens_the_draft_pr() -> None:
    env = BuildEnv(draft_pr_mode=Mode.AUTO)
    env.run_build()
    assert [(r["stage"], r["outcome"]) for r in env.outbox_rows()] == [("fix_build", "written")]
    assert len(env.host.opened) == 1
    assert env.spec().status is FixStatus.OPENED
    assert env.build_run()[2]["outcomes"] == ["written"]


def test_build_pr_title_and_commit_message_ping_nobody() -> None:
    # The code host uses the title as the commit message: it is neutralized like the body.
    prefix = "Stop @octocat retry storms from acme/acme-api#12 "
    title = prefix + "x" * (72 - len(prefix))
    spec = fix_spec(title=title)
    env = BuildEnv()
    env.conn.execute(
        "UPDATE fix_specs SET spec_json=? WHERE id=?",
        (json.dumps(spec.model_dump(mode="json")), env.spec_id),
    )
    env.run_build()
    pr = env.proposal(env.outbox_rows()[0]).pr
    assert pr is not None
    assert len(pr.title) <= 72
    assert f"@{WORD_JOINER}octocat" in pr.title
    assert f"{WORD_JOINER}#12" in pr.title
    assert not re.search(r"(?<![\w.+\-])@[A-Za-z0-9]", pr.title)
    assert not re.search(r"(?<!⁠)#\d", pr.title)


# -- what the agent is given ---------------------------------------------------------------


def test_build_agent_never_sees_ticket_text() -> None:
    seen: dict[str, Any] = {}

    def run(req: BuildRequest) -> BuildResult:
        req.tools.edit_file(GOOD_EDIT.path, GOOD_EDIT.old_text, GOOD_EDIT.new_text)
        files = [p for p in req.scratch_root.rglob("*") if p.is_file()]
        seen["files"] = {p.relative_to(req.scratch_root).as_posix(): p.read_bytes() for p in files}
        seen["message"] = build_user_message(req)
        return build_result()

    # The investigate agent's free-text detail read the ticket: only refs reach the build.
    found = finding(
        evidence=[
            Evidence(
                kind="code",
                ref=f"{REPO}:webhooks/retry.py:L10-L12",
                detail=f"Counter reset {SENTINEL}",
            ),
            Evidence(kind="ticket", ref=KEY, detail=f"Customer says {SENTINEL}"),
        ]
    )
    agent = CallbackBuildAgent(run)
    env = BuildEnv(agent=agent, found=found)
    # The ticket changes after approval (a new revision does not cancel the build).
    env.source.edit(KEY, title=f"Retries fail {SENTINEL}", body=f"Please fix {SENTINEL}, {EMAIL}")
    env.run_build()
    [req] = agent.build_requests
    fields = [req.run_id, req.case_key, req.spec_text, req.evidence_text, req.repo]
    fields.append(str(req.scratch_root))
    assert all(SENTINEL not in f and EMAIL not in f for f in fields)
    assert SENTINEL not in seen["message"] and EMAIL not in seen["message"]
    assert seen["files"] and all(SENTINEL.encode() not in b for b in seen["files"].values())
    # What it does get: the approved spec and the code evidence refs.
    assert fix_spec().title in req.spec_text
    assert req.evidence_text == f"- {REPO}:webhooks/retry.py:L10-L12"
    assert (req.case_key, req.repo) == (KEY, REPO)
    assert env.spec().status is FixStatus.BUILT


def test_build_request_limits() -> None:
    cfg = FixConfig(enabled=True, max_test_output_chars=50_000, max_wall_seconds=1800)
    env = BuildEnv(cfg=cfg)
    env.run_build()
    [req] = env.build_agent.build_requests
    limits = req.limits
    assert limits.max_budget_usd == D("4.0")  # 0.8 x the build's $5 reservation
    assert (limits.model, limits.effort) == ("claude-opus-5-5", "high")
    assert (limits.max_turns, limits.max_tool_calls) == (60, 150)
    assert limits.max_wall_seconds == 1800
    # The end of a test tail (the failure summary) survives the adapter's head-keeping cap.
    assert limits.max_tool_result_chars >= 50_000 + 2000
    default = BuildEnv()
    default.run_build()
    [plain] = default.build_agent.build_requests
    assert plain.limits.max_tool_result_chars >= 20_000 + 2000


def test_build_scratch_tree_and_test_tree_are_separate_and_removed() -> None:
    env = BuildEnv()
    env.run_build()
    [req] = env.build_agent.build_requests
    [tree] = env.fake_runner.trees
    scratch = req.scratch_root
    assert not tree.is_relative_to(scratch)
    assert not scratch.exists() and not tree.exists()


def test_build_sets_stop_when_the_agent_returns() -> None:
    env = BuildEnv()
    env.run_build()
    [req] = env.build_agent.build_requests
    assert cast(BuildTools, req.tools).stop.is_set()


# -- failed builds -------------------------------------------------------------------------


def _failed(env: BuildEnv, reasons: list[str]) -> dict[str, Any]:
    run_id, status, out = env.build_run()
    assert status == "failed"
    spec = env.spec()
    assert (spec.status, spec.reasons) == (FixStatus.FAILED, reasons)
    assert env.outbox_rows() == [] and env.host.opened == []
    assert env.fixes.blocking("fake", KEY) is None  # the ticket is free again
    assert [r["status"] for r in env.ledger_rows(run_id)] == ["settled"]
    return out


def test_build_empty_change_fails() -> None:
    env = BuildEnv(builds={KEY: ScriptedBuild(edits=[], result=build_result())})
    env.run_build()
    out = _failed(env, ["no_change"])
    assert out["spec_status"] == "failed"


def test_build_undone_edit_is_an_empty_change() -> None:
    undo = ScriptedEdit(
        tool="edit_file",
        path=GOOD_EDIT.path,
        old_text=GOOD_EDIT.new_text,
        new_text=GOOD_EDIT.old_text,
    )
    env = BuildEnv(builds={KEY: ScriptedBuild(edits=[GOOD_EDIT, undo], result=build_result())})
    env.run_build()
    _failed(env, ["no_change"])


def test_build_refused_edit_does_not_reach_change() -> None:
    edits = [
        ScriptedEdit(tool="create_file", path=".github/workflows/ci.yml", content="on: push\n"),
        ScriptedEdit(
            tool="edit_file",
            path="webhooks/config.py",
            old_text="ADMIN = ",
            new_text="OWNER = ",
        ),
        ScriptedEdit(
            tool="edit_file",
            path=GOOD_EDIT.path,
            old_text="line 20 of the retry loop\n",
            new_text="line 20 mails ops@acme.example\n",
        ),
        GOOD_EDIT,
    ]
    env = BuildEnv(builds={KEY: ScriptedBuild(edits=edits, result=build_result())})
    env.repo.files["webhooks/config.py"] = 'ADMIN = "ops@acme.example"\nRETRIES = 3\n'
    env.run_build()
    errors = env.build_agent.tool_errors
    assert [(tool, path) for tool, path, _ in errors] == [
        ("create_file", ".github/workflows/ci.yml"),
        ("edit_file", "webhooks/config.py"),
        ("edit_file", "webhooks/retry.py"),
    ]
    assert "protected" in errors[1][2] and "email" in errors[2][2]
    pr = env.proposal(env.outbox_rows()[0]).pr
    assert pr is not None
    [change] = pr.change.files
    assert change.path == "webhooks/retry.py"
    assert [(h.old, h.new) for h in change.hunks] == [
        (["line 10 of the retry loop"], ["line 10 of the retry loop, counter kept across passes"])
    ]
    assert env.spec().status is FixStatus.BUILT


def test_build_final_check_catches_a_change_the_tools_never_saw() -> None:
    # Whatever reached the scratch tree, the whole change is checked again after the run.
    def run(req: BuildRequest) -> BuildResult:
        req.tools.edit_file(GOOD_EDIT.path, GOOD_EDIT.old_text, GOOD_EDIT.new_text)
        target = req.scratch_root / REPO / GOOD_EDIT.path
        target.write_text(target.read_text() + "# mail ops@acme.example\n")
        return build_result()

    env = BuildEnv(agent=CallbackBuildAgent(run))
    env.run_build()
    reasons = ["webhooks/retry.py: added text contains email-like data"]
    out = _failed(env, reasons)
    assert out["reasons"] == {"output": reasons}
    assert "ops@acme.example" not in json.dumps(out)


def test_build_reasons_failing_the_output_scrub_are_withheld(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        fix_build_job, "check_change", lambda *a, **k: [f"src/{EMAIL}.py: not allowed"]
    )
    env = BuildEnv()
    env.run_build()
    out = _failed(env, ["the change fails the final checks (reasons withheld by the scrub)"])
    assert out["reasons"]["withheld"] == "scrub"
    stored = env.conn.execute("SELECT reasons_json FROM fix_specs").fetchone()[0]
    assert EMAIL not in stored + json.dumps(out)


@pytest.mark.parametrize(
    ("result", "reason"),
    [
        (build_result(terminal="max_turns", report=None), "terminal:max_turns"),
        (build_result(terminal="aborted"), "terminal:aborted"),
        (build_result(report=None), "no_output"),
    ],
)
def test_build_terminal_or_missing_report_fails(result: BuildResult, reason: str) -> None:
    env = BuildEnv(builds={KEY: ScriptedBuild(edits=[GOOD_EDIT], result=result)})
    env.run_build()
    out = _failed(env, [reason])
    assert out["terminal"] == result.terminal
    assert out["test_runs"]["output"][0]["passed"] is True  # what ran is still recorded


def test_build_agent_not_started_is_released_and_fails_the_spec() -> None:
    result = build_result(started=False, terminal="error", spend=[], sdk_cost_usd=None)
    env = BuildEnv(builds={KEY: ScriptedBuild(edits=[], test_runs=0, result=result)})
    env.run_build()
    run_id, status, out = env.build_run()
    assert (status, out["reason"]) == ("skipped", "agent_not_started")
    assert [r["status"] for r in env.ledger_rows(run_id)] == ["released"]
    assert (env.spec().status, env.spec().reasons) == (FixStatus.FAILED, ["agent_not_started"])
    assert env.outbox_rows() == []


def test_build_exception_from_the_agent_fails_the_spec() -> None:
    def boom(req: BuildRequest) -> BuildResult:
        raise RuntimeError("adapter crashed")

    env = BuildEnv(agent=CallbackBuildAgent(boom))
    with pytest.raises(RuntimeError):
        env.run_build()
    run_id, status, out = env.build_run()
    assert status == "failed"
    assert (env.spec().status, env.spec().reasons) == (FixStatus.FAILED, ["error:RuntimeError"])
    # No usage report: the full reservation is settled.
    assert [(r["status"], D(r["actual_usd"])) for r in env.ledger_rows(run_id)] == [
        ("settled", D("5"))
    ]
    assert out["settled_basis"] == "full_reservation"


def test_no_retry_after_the_build_agent_ran() -> None:
    # Auto mode; the code host refuses before sending (retryable). The agent was paid for, so
    # the job is never retried: the spec fails and a requeued job builds nothing.
    env = BuildEnv(draft_pr_mode=Mode.AUTO)
    env.host.fail = NotSentError("rate limited", retryable=True)
    job = env.claim_stage("fix_build")
    case, redactor = env.prepared(job)
    with pytest.raises(PermanentError, match="after the agent ran"):
        env.build_job.run(job, case, redactor)
    env.queue.fail(job, "failed after the agent ran", retryable=False)
    spec = env.spec()
    assert spec.status is FixStatus.FAILED
    assert spec.reasons and spec.reasons[0].startswith("draft PR not sent")
    assert [r["outcome"] for r in env.outbox_rows()] == ["error"]
    # An operator requeues the dead job: nothing runs or is charged a second time.
    assert env.queue.requeue_dead() == 1
    env.run_build()
    runs = env.lane_runs("fix_build")
    assert [(s, o.get("reason")) for _, s, o in runs] == [
        ("failed", None),
        ("skipped", "not_approved"),
    ]
    assert len(env.build_agent.build_requests) == 1
    assert env.ledger.runs_reserved(lane=LANE) == 1
    assert len(env.conn.execute("SELECT * FROM ledger").fetchall()) == 1


# -- gates ---------------------------------------------------------------------------------


def test_build_closed_ticket_skipped() -> None:
    env = BuildEnv()
    env.source.edit(KEY, status="Resolved")
    env.run_build()
    run_id, status, out = env.build_run()
    assert (status, out["reason"]) == ("skipped", "ticket_closed")
    assert (env.spec().status, env.spec().reasons) == (FixStatus.FAILED, ["ticket_closed"])
    assert env.build_agent.build_requests == []
    assert env.ledger_rows(run_id) == []


@pytest.mark.parametrize(
    "status",
    [FixStatus.PENDING, FixStatus.REJECTED, FixStatus.BUILT, FixStatus.FAILED, None],
)
def test_build_not_approved_skipped(status: FixStatus | None) -> None:
    env = BuildEnv(spec_status=status)
    env.run_build()
    run_id, run_status, out = env.build_run()
    assert (run_status, out["reason"]) == ("skipped", "not_approved")
    assert env.build_agent.build_requests == []
    assert env.ledger_rows(run_id) == []
    if status is not None:
        assert env.spec().status is status


def _refused(env: BuildEnv, reason: str) -> dict[str, Any]:
    """A refusal before the build starts: retryable, the spec stays approved, nothing ran."""
    job = env.claim_stage("fix_build")
    case, redactor = env.prepared(job)
    with pytest.raises(RetryableError, match=reason):
        env.build_job.run(job, case, redactor)
    run_id, status, out = env.build_run()
    assert (status, out["reason"]) == ("failed", reason)
    assert env.spec().status is FixStatus.APPROVED
    assert env.build_agent.build_requests == []
    assert env.ledger_rows(run_id) == []
    return out


def test_build_daily_cap() -> None:
    env = BuildEnv(cfg=FixConfig(enabled=True, max_builds_per_day=0))
    out = _refused(env, "max_builds_per_day")
    assert out["max_builds_per_day"] == 0


def test_build_daily_cap_counts_earlier_builds() -> None:
    env = BuildEnv(cfg=FixConfig(enabled=True, max_builds_per_day=1))
    env.run_build()
    assert env.ledger.runs_reserved(lane=LANE) == 1
    # Another approved spec (a later revision of the ticket) waits for tomorrow.
    env.spec_id = env.fixes.add(
        source="fake",
        key=KEY,
        revision="r2",
        run_id="r-other",
        repo=REPO,
        status=FixStatus.PENDING,
        spec=fix_spec().model_dump(mode="json"),
    )
    env.fixes.approve(env.spec_id, APPROVER, env.queue)
    job = env.claim_stage("fix_build")
    case, redactor = env.prepared(job)
    with pytest.raises(RetryableError, match="max_builds_per_day"):
        env.build_job.run(job, case, redactor)
    assert env.spec().status is FixStatus.APPROVED
    assert len(env.build_agent.build_requests) == 1


def test_build_kill_switch_refused_before_building() -> None:
    env = BuildEnv()
    env.settings.set_kill_switch(True, actor="test")
    _refused(env, "kill_switch")


def test_build_config_kill_switch_refused_before_building() -> None:
    _refused(BuildEnv(config_kill_switch=True), "kill_switch")


def test_build_budget_refused_before_building() -> None:
    out = _refused(BuildEnv(budget=BudgetConfig(per_day_usd=D("2"))), "budget")
    assert out["scope"] == "day"


def test_build_mirror_unavailable_is_retryable_and_released() -> None:
    env = BuildEnv()
    env.repo.synced = False
    job = env.claim_stage("fix_build")
    case, redactor = env.prepared(job)
    with pytest.raises(RetryableError, match="not available"):
        env.build_job.run(job, case, redactor)
    run_id, status, _ = env.build_run()
    assert status == "failed"
    assert env.spec().status is FixStatus.APPROVED
    assert [r["status"] for r in env.ledger_rows(run_id)] == ["released"]
    assert env.build_agent.build_requests == []


def test_build_kill_switch_stops_test_run() -> None:
    runner = FakeTestRunner({}, block_until_stopped=True)
    answers: list[str] = []
    env_ref: list[BuildEnv] = []

    def run(req: BuildRequest) -> BuildResult:
        # As the adapter does: the tool runs on a worker thread while the watchdog keeps
        # calling the checkpoint on this one.
        req.tools.edit_file(GOOD_EDIT.path, GOOD_EDIT.old_text, GOOD_EDIT.new_text)
        worker = threading.Thread(target=lambda: answers.append(req.tools.run_tests()))
        worker.start()
        assert runner.started.wait(5)
        env_ref[0].settings.set_kill_switch(True, actor="test")
        assert req.checkpoint() is False
        worker.join(5)
        assert not worker.is_alive()
        return build_result(terminal="aborted")

    env = BuildEnv(agent=CallbackBuildAgent(run), runner=runner)
    env_ref.append(env)
    env.run_build()
    assert answers[0].startswith("exit=none") and answers[0].endswith("(stopped)")
    out = _failed(env, ["terminal:aborted"])
    assert out["test_runs"]["output"][0]["stopped"] is True


def test_build_lost_lease_stops_the_checkpoint() -> None:
    seen: list[bool] = []
    env_ref: list[BuildEnv] = []

    def run(req: BuildRequest) -> BuildResult:
        env_ref[0].conn.execute("UPDATE jobs SET lease_expires_at='2000-01-01T00:00:00.000000Z'")
        seen.append(req.checkpoint())
        with pytest.raises(ToolError, match="stopping"):
            req.tools.run_tests()
        return build_result(terminal="aborted")

    env = BuildEnv(agent=CallbackBuildAgent(run))
    env_ref.append(env)
    env.run_build()
    assert seen == [False]
    _failed(env, ["terminal:aborted"])


# -- fix_pr: the suggest-mode resubmission ---------------------------------------------------


def _suggested(**kw: Any) -> BuildEnv:
    env = BuildEnv(draft_pr_mode=Mode.SUGGEST, **kw)
    env.run_build()
    assert [r["outcome"] for r in env.outbox_rows()] == ["suggested"]
    assert env.spec().status is FixStatus.BUILT
    return env


def test_fix_pr_resubmits_with_approval() -> None:
    env = _suggested()
    oid = env.approve_pr()
    env.run_pr()
    pr_run_id, status, out = env.lane_runs("fix_pr")[0]
    assert (status, out["outcomes"]) == ("done", ["written"])
    rows = env.outbox_rows()
    assert [(r["stage"], r["outcome"]) for r in rows] == [
        ("fix_build", "suggested"),
        ("fix_pr", "written"),
    ]
    resubmitted = env.proposal(rows[1])
    approved = env.proposal(rows[0])
    assert resubmitted.payload["suggested_outbox_id"] == str(oid)
    assert (resubmitted.run_id, resubmitted.stage) == (pr_run_id, "fix_pr")
    assert resubmitted.pr == approved.pr  # exactly what was approved
    assert env.host.opened == [approved.pr]
    spec = env.spec()
    assert spec.status is FixStatus.OPENED
    # The build run still names the built change.
    assert spec.build_run_id == env.build_run()[0]


def test_fix_pr_missing_base_commit_permanent() -> None:
    env = _suggested()
    env.approve_pr()
    env.repo.commit = "d" * 40  # the mirror moved on and no longer holds the snapshot commit
    job = env.claim_stage("fix_pr")
    case, redactor = env.prepared(job)
    with pytest.raises(PermanentError, match="base commit not in mirror"):
        env.build_job.run_pr(job, case, redactor)
    assert env.spec().status is FixStatus.BUILT
    assert env.host.opened == []
    assert len(env.outbox_rows()) == 1  # nothing was submitted


def test_fix_pr_second_click_after_a_failed_run_opens() -> None:
    env = _suggested()
    oid = env.approve_pr()
    real = env.repo.commit
    env.repo.commit = "d" * 40
    job = env.claim_stage("fix_pr")
    case, redactor = env.prepared(job)
    with pytest.raises(PermanentError):
        env.build_job.run_pr(job, case, redactor)
    env.queue.fail(job, "base commit not in mirror", retryable=False)  # as the worker does
    env.repo.commit = real  # the mirror holds it again
    assert env.approve_pr() == oid
    env.run_pr()
    assert env.spec().status is FixStatus.OPENED
    assert len(env.host.opened) == 1


def test_fix_pr_second_click_after_an_unopened_run_opens() -> None:
    # The first approver was removed from the config before the job ran: Writeback suggests
    # again and the spec stays built. A current approver's click then opens the PR.
    env = _suggested(approvers=frozenset({"omar"}))
    env.approve_pr(APPROVER)
    env.run_pr()
    assert env.lane_runs("fix_pr")[0][2]["outcomes"] == ["suggested"]
    assert env.spec().status is FixStatus.BUILT
    assert env.host.opened == []
    env.approve_pr("omar")
    env.run_pr()
    assert env.lane_runs("fix_pr")[1][2]["outcomes"] == ["written"]
    assert env.spec().status is FixStatus.OPENED
    assert len(env.host.opened) == 1


def test_fix_pr_daily_cap_is_retryable_and_keeps_the_spec_built() -> None:
    env = _suggested()
    env.approve_pr()
    for i in range(3):
        env.conn.execute(
            "INSERT INTO outbox (kind, source, key, outcome, payload_json, created_at, updated_at)"
            " VALUES ('draft_pr', 'fake', ?, 'written', ?, ?, ?)",
            (
                f"OLD-{i}",
                json.dumps({"pr": {"repo": REPO}}),
                "2026-01-01T01:00:00.000000Z",
                "2026-01-01T01:00:00.000000Z",
            ),
        )
    job = env.claim_stage("fix_pr")
    case, redactor = env.prepared(job)
    with pytest.raises(RetryableError, match="daily cap") as refused:
        env.build_job.run_pr(job, case, redactor)
    assert "2026-01-02T00:00:00Z" in str(refused.value)
    assert env.spec().status is FixStatus.BUILT
    assert env.host.opened == []


def test_fix_pr_permanent_error_fails_the_spec() -> None:
    env = _suggested()
    env.approve_pr()
    env.host.fail = NotSentError("fork missing")
    job = env.claim_stage("fix_pr")
    case, redactor = env.prepared(job)
    with pytest.raises(PermanentError, match="fork missing"):
        env.build_job.run_pr(job, case, redactor)
    spec = env.spec()
    assert spec.status is FixStatus.FAILED
    assert spec.reasons == ["draft PR not sent: PermanentError: fork missing"]
    assert env.fixes.blocking("fake", KEY) is None


def test_fix_pr_retryable_error_keeps_the_spec_built() -> None:
    env = _suggested()
    env.approve_pr()
    env.host.fail = NotSentError("rate limited", retryable=True)
    job = env.claim_stage("fix_pr")
    case, redactor = env.prepared(job)
    with pytest.raises(RetryableError, match="rate limited"):
        env.build_job.run_pr(job, case, redactor)
    assert env.spec().status is FixStatus.BUILT


@pytest.mark.parametrize("status", [FixStatus.APPROVED, FixStatus.OPENED, FixStatus.FAILED])
def test_fix_pr_skipped_unless_the_spec_is_built(status: FixStatus) -> None:
    env = _suggested()
    env.approve_pr()
    env.conn.execute("UPDATE fix_specs SET status=? WHERE id=?", (status.value, env.spec_id))
    env.run_pr()
    _, run_status, out = env.lane_runs("fix_pr")[0]
    assert (run_status, out["reason"]) == ("skipped", "not_built")
    assert env.host.opened == []
    assert len(env.outbox_rows()) == 1


def test_fix_pr_runs_with_its_own_run_id_and_no_ledger_rows() -> None:
    env = _suggested()
    env.approve_pr()
    env.run_pr()
    [(pr_run, _, _)] = env.lane_runs("fix_pr")
    assert env.ledger_rows(pr_run) == []
    assert pr_run != env.build_run()[0]


def test_build_stored_durations_are_rounded() -> None:
    # A raw float's digits can pass the card check: unrounded, the scrub would withhold every
    # stored run now and then.
    flaky = TestRun(exit_code=0, duration_s=0.04151307433150511, output_tail="ok")
    env = BuildEnv(runner=FakeTestRunner({REPO: [flaky]}))
    env.run_build()
    _, _, out = env.build_run()
    assert out["test_runs"]["output"][0]["duration_s"] == 0.04


def test_build_test_runs_are_redacted_when_stored() -> None:
    # The runner never redacts; the stored run is redacted on the job's own thread.
    tail = f"FAILED test_retry - {EMAIL}\n1 failed"
    loud = FakeTestRunner({REPO: [TestRun(exit_code=1, duration_s=2.0, output_tail=tail)]})
    env = BuildEnv(runner=loud)
    env.run_build()
    _, _, out = env.build_run()
    stored = out["test_runs"]["output"][0]["output_tail"]
    assert EMAIL not in stored and "1 failed" in stored
    assert "<EMAIL_" in stored
    pr = env.proposal(env.outbox_rows()[0]).pr
    assert pr is not None and "- Run 1: failed (2.0 s)" in pr.body
    assert EMAIL not in pr.body
