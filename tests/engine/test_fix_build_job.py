"""FixBuildJob: the fix_build stage (gates, workspace, agent, checks, draft PR) and fix_pr."""

from __future__ import annotations

import base64
import json
import logging
import random
import re
import sqlite3
import tempfile
import threading
from datetime import UTC, datetime, timedelta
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
    T0,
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
from firstline.engine.agent_spend import PROVIDER_DEFERRAL_LIMIT, PROVIDER_DEFERRED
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
from firstline.safety.dumps import WITHHELD
from firstline.store.db import iso
from firstline.store.fixes import FixStatus

D = Decimal
SENTINEL = "ticket-sentinel-7f3a"
NEXT_DAY = datetime(2026, 1, 2, tzinfo=UTC)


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


def test_build_agent_not_started_is_released_and_deferred() -> None:
    # Nothing was spent: the spec goes back to approved and the job waits a few minutes.
    result = build_result(started=False, terminal="error", spend=[], sdk_cost_usd=None)
    env = BuildEnv(builds={KEY: ScriptedBuild(edits=[], test_runs=0, result=result)})
    exc = env.work("fix_build")
    assert isinstance(exc, RetryableError) and "agent_not_started" in str(exc)
    assert exc.retry_at == T0 + timedelta(minutes=5)
    run_id, status, out = env.build_run()
    assert (status, out["reason"]) == ("skipped", "deferred: agent_not_started")
    assert [r["status"] for r in env.ledger_rows(run_id)] == ["released"]
    assert env.spec().status is FixStatus.APPROVED
    assert env.outbox_rows() == []
    row = env.job_row("fix_build")
    assert (row["state"], row["attempts"]) == ("queued", 0)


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
    # The agent was called (and paid for), then a retryable error: the job is never retried,
    # the spec fails, and a requeued job builds nothing and charges nothing.
    def overloaded(req: BuildRequest) -> BuildResult:
        req.tools.edit_file(GOOD_EDIT.path, GOOD_EDIT.old_text, GOOD_EDIT.new_text)
        raise RetryableError("model overloaded")

    agent = CallbackBuildAgent(overloaded)
    env = BuildEnv(agent=agent)
    exc = env.work("fix_build")
    assert isinstance(exc, PermanentError) and "after the agent ran" in str(exc)
    assert env.job_row("fix_build")["state"] == "dead"
    assert (env.spec().status, env.spec().reasons) == (FixStatus.FAILED, ["error:RetryableError"])
    # An operator requeues the dead job: nothing runs or is charged a second time.
    assert env.queue.requeue_dead() == 1
    env.run_build()
    runs = env.lane_runs("fix_build")
    assert [(s, o.get("reason")) for _, s, o in runs] == [
        ("failed", None),
        ("skipped", "not_approved"),
    ]
    assert len(agent.build_requests) == 1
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
    [
        FixStatus.PENDING,
        FixStatus.REJECTED,
        FixStatus.BUILT,  # with its draft_pr row: a finished build
        FixStatus.OPENED,
        FixStatus.FAILED,
        None,
    ],
)
def test_build_not_approved_skipped(status: FixStatus | None) -> None:
    env = BuildEnv(spec_status=status)
    if status is FixStatus.BUILT:
        row = env.conn.execute(
            "INSERT INTO outbox (kind, source, key, outcome, payload_json)"
            " VALUES ('draft_pr', 'fake', ?, 'shadowed', '{}')",
            (KEY,),
        )
        assert row.lastrowid is not None and env.spec_id is not None
        env.fixes.set_outbox(env.spec_id, row.lastrowid)
    env.run_build()
    run_id, run_status, out = env.build_run()
    assert (run_status, out["reason"]) == ("skipped", "not_approved")
    assert env.build_agent.build_requests == []
    assert env.ledger_rows(run_id) == []
    if status is not None:
        assert env.spec().status is status


def _refused(
    env: BuildEnv, reason: str, until: datetime, ledger: tuple[str, ...] = ()
) -> dict[str, Any]:
    """A refusal before the build starts: the spec stays approved, nothing ran, and the job is
    deferred to `until` without using an attempt (claimable again from then on)."""
    exc = env.work("fix_build")
    assert isinstance(exc, RetryableError) and reason in str(exc)
    assert exc.retry_at == until
    run_id, status, out = env.build_run()
    # A deferral where nothing was spent is a skip, not a failure.
    assert (status, out["reason"]) == ("skipped", f"deferred: {reason}")
    assert env.spec().status is FixStatus.APPROVED
    assert env.build_agent.build_requests == []
    assert tuple(r["status"] for r in env.ledger_rows(run_id)) == ledger
    row = env.job_row("fix_build")
    assert (row["state"], row["attempts"]) == ("queued", 0)
    assert env.queue.claim("w1", lease_seconds=900) is None  # not before `until`
    env.clock.now = until
    assert env.claim_stage("fix_build").attempts == 1
    return out


def test_build_daily_cap() -> None:
    env = BuildEnv(cfg=FixConfig(enabled=True, max_builds_per_day=0))
    out = _refused(env, "max_builds_per_day", NEXT_DAY)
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
    exc = env.work("fix_build")
    assert isinstance(exc, RetryableError) and "max_builds_per_day" in str(exc)
    assert exc.retry_at == NEXT_DAY
    assert env.spec().status is FixStatus.APPROVED
    assert len(env.build_agent.build_requests) == 1
    env.clock.now = NEXT_DAY  # a new day: the build runs
    env.run_build()
    assert env.spec().status is FixStatus.BUILT
    assert len(env.build_agent.build_requests) == 2


def test_build_kill_switch_refused_before_building() -> None:
    env = BuildEnv()
    env.settings.set_kill_switch(True, actor="test")
    _refused(env, "kill_switch", T0 + timedelta(minutes=5))


def test_build_config_kill_switch_refused_before_building() -> None:
    _refused(BuildEnv(config_kill_switch=True), "kill_switch", T0 + timedelta(minutes=5))


def test_build_kill_switch_during_the_export_defers(monkeypatch: pytest.MonkeyPatch) -> None:
    env = BuildEnv()
    export = env.reader.export_snapshot

    def export_then_kill(*args: Any, **kwargs: Any) -> Any:
        info = export(*args, **kwargs)
        env.settings.set_kill_switch(True, actor="test")
        return info

    monkeypatch.setattr(env.reader, "export_snapshot", export_then_kill)
    _refused(env, "kill_switch", T0 + timedelta(minutes=5), ("released",))


def test_build_day_budget_refused_until_the_next_day() -> None:
    out = _refused(BuildEnv(budget=BudgetConfig(per_day_usd=D("2"))), "budget", NEXT_DAY)
    assert out["scope"] == "day"


def test_build_month_budget_refused_until_the_next_month() -> None:
    env = BuildEnv(budget=BudgetConfig(per_month_usd=D("2")))
    out = _refused(env, "budget", datetime(2026, 2, 1, tzinfo=UTC))
    assert out["scope"] == "month"


def test_build_mirror_unavailable_is_deferred_and_released() -> None:
    env = BuildEnv()
    env.repo.synced = False
    exc = env.work("fix_build")
    assert isinstance(exc, RetryableError) and "not available" in str(exc)
    assert exc.retry_at == T0 + timedelta(minutes=3)
    run_id, status, out = env.build_run()
    assert status == "skipped"
    assert out["reason"].startswith("deferred: ") and "not available" in out["reason"]
    assert env.spec().status is FixStatus.APPROVED
    assert [r["status"] for r in env.ledger_rows(run_id)] == ["released"]
    assert env.build_agent.build_requests == []
    assert env.job_row("fix_build")["attempts"] == 0


def test_build_transition_failure_releases_the_reservation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = BuildEnv()
    transition = env.fixes.transition

    def broken(spec_id: int, to: FixStatus, **kw: Any) -> bool:
        if to is FixStatus.BUILDING:
            raise sqlite3.OperationalError("database is locked")
        return transition(spec_id, to, **kw)

    monkeypatch.setattr(env.fixes, "transition", broken)
    exc = env.work("fix_build")
    assert isinstance(exc, sqlite3.OperationalError)
    run_id, _, _ = env.build_run()
    assert [r["status"] for r in env.ledger_rows(run_id)] == ["released"]
    assert env.spec().status is FixStatus.APPROVED
    assert env.build_agent.build_requests == []


# -- a build that was interrupted ------------------------------------------------------------


@pytest.mark.parametrize("left", [FixStatus.BUILDING, FixStatus.BUILT])
def test_build_interrupted_by_a_crash_fails_the_spec(left: FixStatus) -> None:
    # The previous holder died after `building` (or after `built`, before its draft_pr row):
    # the job comes back, and the spec is failed without a second agent run or charge.
    env = BuildEnv()
    assert env.spec_id is not None
    env.conn.execute("UPDATE fix_specs SET status=? WHERE id=?", (left.value, env.spec_id))
    env.run_build()
    run_id, status, out = env.build_run()
    assert (status, out["reason"]) == ("skipped", "interrupted")
    assert (env.spec().status, env.spec().reasons) == (FixStatus.FAILED, ["interrupted"])
    assert env.build_agent.build_requests == []
    assert env.ledger_rows(run_id) == []
    assert env.fixes.blocking("fake", KEY) is None


def test_build_crash_then_the_job_comes_back() -> None:
    class Crash(BaseException):
        """The process dies (not an Exception: nothing handles it)."""

    def die(req: BuildRequest) -> BuildResult:
        req.tools.edit_file(GOOD_EDIT.path, GOOD_EDIT.old_text, GOOD_EDIT.new_text)
        raise Crash()

    agent = CallbackBuildAgent(die)
    env = BuildEnv(agent=agent)
    # As if the process died before the spec could be marked: undo what the handler did.
    job = env.claim_stage("fix_build")
    case, redactor = env.prepared(job)
    with pytest.raises(Crash):
        env.build_job.run(job, case, redactor)
    assert env.spec_id is not None
    env.conn.execute("UPDATE fix_specs SET status='building' WHERE id=?", (env.spec_id,))
    env.clock.advance(LEASE_SECONDS + 1)  # the lease lapses; another worker takes the job
    env.run_build()
    assert (env.spec().status, env.spec().reasons) == (FixStatus.FAILED, ["interrupted"])
    assert len(agent.build_requests) == 1
    assert len(env.conn.execute("SELECT * FROM ledger").fetchall()) == 1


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


# -- the draft PR after the build --------------------------------------------------------------


def test_build_pr_text_failing_the_scrub_fails_the_spec_before_submitting() -> None:
    # A link to a host outside allowed_hosts in the summary: Writeback would refuse the PR
    # before linking the spec, so the text is checked while the spec is still building.
    report = build_report(summary="Details at https://evil.example.net/retries")
    env = BuildEnv(
        builds={KEY: ScriptedBuild(edits=[GOOD_EDIT], result=build_result(report=report))},
        draft_pr_mode=Mode.AUTO,
    )
    env.run_build()
    out = _failed(env, ["draft PR text fails the scrub"])
    assert out["pr_text"] == {"withheld": "scrub", "violations": ["link"]}
    assert "evil.example.net" not in json.dumps(out)


def test_build_pr_refused_by_writeback_before_the_link_fails_the_spec() -> None:
    # The output scrub allows the host but Writeback's does not: Writeback refuses before it
    # links the spec, which would leave a built spec no click can reach.
    report = build_report(summary="Details at https://docs.acme.example/retries")
    env = BuildEnv(
        builds={KEY: ScriptedBuild(edits=[GOOD_EDIT], result=build_result(report=report))},
        stored_hosts=frozenset({"example.com", "docs.acme.example"}),
    )
    env.run_build()
    run_id, status, out = env.build_run()
    assert (status, out["outcomes"]) == ("failed", ["refused_scrub"])
    assert [r["outcome"] for r in env.outbox_rows()] == ["refused_scrub"]
    spec = env.spec()
    assert (spec.status, spec.reasons, spec.outbox_id) == (
        FixStatus.FAILED,
        ["draft PR refused_scrub"],
        None,
    )
    assert env.fixes.blocking("fake", KEY) is None


def test_build_auto_pr_over_the_daily_cap_waits_for_fix_pr() -> None:
    # Defaults (3 PRs a day per repo): three PRs went out today, so this is the fourth build of
    # the day on the repo. The paid-for change is kept; a fix_pr job retries it tomorrow.
    env = BuildEnv(draft_pr_mode=Mode.AUTO)
    _three_prs_today(env)
    assert env.work("fix_build") is None
    _, status, out = env.build_run()
    assert (status, out["outcomes"]) == ("done", ["refused_cap"])
    assert out["pr_retry_at"] == iso(NEXT_DAY)
    [mine] = [r for r in env.outbox_rows() if r["key"] == KEY]
    spec = env.spec()
    assert (spec.status, spec.outbox_id) == (FixStatus.BUILT, mine["id"])
    row = env.job_row("fix_pr")
    assert (row["state"], row["not_before"]) == ("queued", iso(NEXT_DAY))
    assert env.queue.claim("w1", lease_seconds=900) is None
    env.clock.now = NEXT_DAY
    env.run_pr()
    assert env.spec().status is FixStatus.OPENED
    assert len(env.host.opened) == 1
    assert len(env.build_agent.build_requests) == 1  # built once, opened the next day


def test_build_auto_retryable_not_sent_waits_for_fix_pr() -> None:
    env = BuildEnv(draft_pr_mode=Mode.AUTO)
    env.host.fail = NotSentError("rate limited", retryable=True)
    assert env.work("fix_build") is None  # the build itself is done and acked
    _, status, out = env.build_run()
    assert (status, out["outcomes"]) == ("done", ["error"])
    assert env.spec().status is FixStatus.BUILT
    assert env.job_row("fix_pr")["not_before"] == iso(T0 + timedelta(minutes=2))
    env.host.fail = None
    env.clock.advance(120)
    env.run_pr()
    assert env.spec().status is FixStatus.OPENED
    assert len(env.build_agent.build_requests) == 1


@pytest.mark.parametrize("status", [401, 403, 422])
def test_build_auto_refused_at_pr_creation_keeps_the_paid_build(status: int) -> None:
    """A definite refusal at creation (a token, a permission, drafts turned off) is not sent
    and waits an hour: the paid-for build stays built, never failed or uncertain."""
    env = BuildEnv(draft_pr_mode=Mode.AUTO)
    later = T0 + timedelta(hours=1)
    env.host.fail = NotSentError(
        f"github create pull request: status {status}", retryable=True, retry_at=later
    )
    assert env.work("fix_build") is None
    _, run_status, out = env.build_run()
    assert (run_status, out["outcomes"]) == ("done", ["error"])
    assert env.spec().status is FixStatus.BUILT
    assert [r["outcome"] for r in env.outbox_rows() if r["key"] == KEY] == ["error"]
    assert env.job_row("fix_pr")["not_before"] == iso(later)
    env.host.fail = None
    env.clock.now = later
    env.run_pr()
    assert env.spec().status is FixStatus.OPENED


def test_fix_pr_refused_at_creation_waits_and_keeps_the_spec_built() -> None:
    env = _suggested()
    env.approve_pr()
    later = T0 + timedelta(hours=1)
    env.host.fail = NotSentError(
        "github create pull request: status 403", retryable=True, retry_at=later
    )
    exc = env.work("fix_pr")
    assert isinstance(exc, RetryableError) and exc.retry_at == later
    assert env.spec().status is FixStatus.BUILT
    row = env.job_row("fix_pr")
    assert (row["state"], row["attempts"], row["not_before"]) == ("queued", 0, iso(later))


def test_build_auto_stale_fence_waits_for_fix_pr() -> None:
    env_ref: list[BuildEnv] = []

    def reclaimed(req: BuildRequest) -> BuildResult:
        req.tools.edit_file(GOOD_EDIT.path, GOOD_EDIT.old_text, GOOD_EDIT.new_text)
        env_ref[0].conn.execute("UPDATE jobs SET fence=fence+1 WHERE stage='fix_build'")
        return build_result()

    env = BuildEnv(agent=CallbackBuildAgent(reclaimed), draft_pr_mode=Mode.AUTO)
    env_ref.append(env)
    env.run_build()
    _, status, out = env.build_run()
    assert (status, out["outcomes"]) == ("done", ["refused_stale_fence"])
    assert env.spec().status is FixStatus.BUILT
    assert env.job_row("fix_pr")["not_before"] == iso(T0 + timedelta(minutes=2))
    assert env.host.opened == []


def test_build_survives_a_test_tree_it_cannot_remove(monkeypatch: pytest.MonkeyPatch) -> None:
    # On Linux a container user's files can resist removal; the build must not fail for that.
    real = tempfile.TemporaryDirectory._rmtree  # pyright: ignore[reportPrivateUsage]
    seen: list[bool] = []

    def stubborn(cls: type, name: str, ignore_errors: bool = False, **kw: Any) -> None:
        seen.append(ignore_errors)
        if not ignore_errors:
            raise PermissionError(13, "Permission denied")
        real(name, ignore_errors=True, **kw)

    monkeypatch.setattr(tempfile.TemporaryDirectory, "_rmtree", classmethod(stubborn))
    env = BuildEnv()
    env.run_build()
    assert env.build_run()[1] == "done"
    assert env.spec().status is FixStatus.BUILT
    assert seen and all(seen)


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


def _three_prs_today(env: BuildEnv) -> None:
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


def test_fix_pr_daily_cap_is_retryable_and_keeps_the_spec_built() -> None:
    env = _suggested()
    env.approve_pr()
    _three_prs_today(env)
    exc = env.work("fix_pr")
    assert isinstance(exc, RetryableError) and "daily cap" in str(exc)
    assert "2026-01-02T00:00:00Z" in str(exc)
    assert exc.retry_at == NEXT_DAY
    assert env.spec().status is FixStatus.BUILT
    assert env.host.opened == []
    # Deferred, not dead, no attempt used; tomorrow the PR opens.
    row = env.job_row("fix_pr")
    assert (row["state"], row["attempts"]) == ("queued", 0)
    assert env.queue.claim("w1", lease_seconds=900) is None
    env.clock.now = NEXT_DAY
    env.run_pr()
    assert env.spec().status is FixStatus.OPENED
    assert len(env.host.opened) == 1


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
    exc = env.work("fix_pr")
    assert isinstance(exc, RetryableError) and "rate limited" in str(exc)
    assert exc.retry_at == T0 + timedelta(minutes=2)  # shortly, not at once
    assert env.spec().status is FixStatus.BUILT
    row = env.job_row("fix_pr")
    assert (row["state"], row["attempts"]) == ("queued", 0)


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


def test_stored_output_tail_withholds_dumps() -> None:
    # Held back on the whole tail, then cut to max_test_output_chars, then redacted. Cut
    # first, the dump's last 43 characters (30 bytes and padding) would pass as a fragment.
    dump = base64.b64encode(random.Random(7).randbytes(64)).decode()
    tail = f"{EMAIL}\n{dump}"
    assert len(f"{EMAIL}\n{WITHHELD}") == 43
    loud = FakeTestRunner({REPO: [TestRun(exit_code=1, duration_s=2.0, output_tail=tail)]})
    env = BuildEnv(runner=loud, cfg=FixConfig(enabled=True, max_test_output_chars=43))
    env.run_build()
    _, _, out = env.build_run()
    stored = out["test_runs"]["output"][0]["output_tail"]
    assert stored.startswith("<EMAIL_") and stored.endswith(f"\n{WITHHELD}")
    assert not [dump[i : i + 16] for i in range(len(dump) - 15) if dump[i : i + 16] in stored]


def test_stored_output_tail_holds_back_hidden_labelled_and_dashed_dumps() -> None:
    data = random.Random(7).randbytes(64)
    hidden = "\u200b".join(f"{b:02x}" for b in data)
    labelled = "\n".join(
        f"chunk {n}: {data[i : i + 16].hex()}" for n, i in enumerate(range(0, 64, 16))
    )
    tail = f"{hidden}\nok\n{labelled}\nok\n{data.hex('-')}\n1 failed"
    loud = FakeTestRunner({REPO: [TestRun(exit_code=1, duration_s=2.0, output_tail=tail)]})
    env = BuildEnv(runner=loud)
    env.run_build()
    _, _, out = env.build_run()
    stored = out["test_runs"]["output"][0]["output_tail"]
    rows = "\n".join(f"chunk {n}: {WITHHELD}" for n in range(4))  # labels kept
    assert stored == f"{WITHHELD}\nok\n{rows}\nok\n{WITHHELD}\n1 failed"


def test_stored_output_tail_keeps_format_characters_for_the_redactor() -> None:
    # A key glued to a letter by a zero-width space: the redactor's view B reads that as a
    # space and catches the key, so holding the dump back must keep the format character.
    hidden = "\u200b".join(f"{b:02x}" for b in random.Random(7).randbytes(64))
    tail = f"env: AKIAABCDEFGHIJKLMNOP\u200bX\n{hidden}\n1 failed"
    loud = FakeTestRunner({REPO: [TestRun(exit_code=1, duration_s=2.0, output_tail=tail)]})
    env = BuildEnv(runner=loud)
    env.run_build()
    _, _, out = env.build_run()
    stored = out["test_runs"]["output"][0]["output_tail"]
    assert "ABCDEFGHIJKLMNOP" not in stored
    assert stored.startswith("env: <SECRET_") and stored.endswith(f"X\n{WITHHELD}\n1 failed")


def test_auto_moved_to_suggest_before_a_deferred_pr_opens_by_a_click() -> None:
    # Built in auto over the daily cap, so a fix_pr job waits for the next day. The mode
    # moves to suggest first: that job leaves a fresh suggested row, which becomes the spec's
    # row (the one the inbox shows). An approver's click on it (the UI command) opens the PR.
    from pathlib import Path

    from firstline.autonomy import ActionKind
    from firstline.config import load_config
    from firstline.store.settings import SettingsStore
    from firstline.ui.commands import approve_draft_pr

    base = load_config(Path(__file__).resolve().parents[2] / "firstline.example.yaml")
    fix = base.lanes.fix.model_copy(update={"approvers": [APPROVER]})
    cfg = base.model_copy(update={"lanes": base.lanes.model_copy(update={"fix": fix})})

    env = BuildEnv(draft_pr_mode=Mode.AUTO)
    _three_prs_today(env)
    assert env.work("fix_build") is None
    [capped] = [r for r in env.outbox_rows() if r["key"] == KEY]
    assert capped["outcome"] == "refused_cap"
    SettingsStore(env.conn).set_autonomy(ActionKind.DRAFT_PR, Mode.SUGGEST, actor="test")
    env.clock.now = NEXT_DAY
    assert env.work("fix_pr") is None
    mine = [r for r in env.outbox_rows() if r["key"] == KEY]
    assert [(r["stage"], r["outcome"]) for r in mine] == [
        ("fix_build", "refused_cap"),
        ("fix_pr", "suggested"),
    ]
    assert (env.spec().status, env.spec().outbox_id) == (FixStatus.BUILT, mine[1]["id"])
    assert env.host.opened == []

    approve_draft_pr(env.conn, cfg, outbox_id=mine[1]["id"], user=APPROVER, clock=env.clock)
    env.run_pr()
    assert env.spec().status is FixStatus.OPENED
    assert len(env.host.opened) == 1
    assert len(env.build_agent.build_requests) == 1  # built once


# -- minors: deferrals spend no cap slot, are skips, and back off; the lease survives prep ----


def test_build_deferral_uses_no_daily_slot() -> None:
    """A deferral released its reservation: it must not count toward max_builds_per_day."""
    env = BuildEnv(cfg=FixConfig(enabled=True, max_builds_per_day=1))
    env.repo.synced = False  # the mirror is mid-sync: deferred, the reservation released
    exc = env.work("fix_build")
    assert isinstance(exc, RetryableError) and exc.retry_at is not None
    env.repo.synced = True
    env.clock.now = exc.retry_at
    assert env.work("fix_build") is None
    assert env.spec().status is FixStatus.BUILT
    assert len(env.build_agent.build_requests) == 1


def test_kill_switch_deferral_backs_off_to_an_hour() -> None:
    env = BuildEnv()
    env.settings.set_kill_switch(True, actor="test")
    waits: list[timedelta] = []
    for _ in range(7):
        start = env.clock()
        exc = env.work("fix_build")
        assert isinstance(exc, RetryableError) and exc.retry_at is not None
        waits.append(exc.retry_at - start)
        env.clock.now = exc.retry_at
    minutes = [int(w.total_seconds() // 60) for w in waits]
    assert minutes == [5, 10, 20, 40, 60, 60, 60]
    assert [s for _, s, _ in env.lane_runs("fix_build")] == ["skipped"] * 7
    assert env.job_row("fix_build")["attempts"] == 0
    env.settings.set_kill_switch(False, actor="test")
    assert env.work("fix_build") is None
    assert env.spec().status is FixStatus.BUILT


def test_lease_renewed_after_the_workspace_is_prepared(monkeypatch: pytest.MonkeyPatch) -> None:
    """A big repo's clean-line map can take minutes: the agent still starts with a full
    lease."""
    import firstline.engine.fix_build_job as fb

    env_ref: list[BuildEnv] = []
    real = fb.CleanMap.build
    seen: list[str] = []

    def slow(*args: Any, **kwargs: Any) -> Any:
        env_ref[0].clock.advance(800)
        return real(*args, **kwargs)

    def started(req: BuildRequest) -> BuildResult:
        env = env_ref[0]
        row = env.conn.execute("SELECT lease_expires_at FROM jobs WHERE stage='fix_build'")
        seen.append(row.fetchone()["lease_expires_at"])
        seen.append(iso(env.clock() + timedelta(seconds=900)))
        req.tools.edit_file(GOOD_EDIT.path, GOOD_EDIT.old_text, GOOD_EDIT.new_text)
        return build_result()

    monkeypatch.setattr(fb.CleanMap, "build", staticmethod(slow))
    env = BuildEnv(agent=CallbackBuildAgent(started))
    env_ref.append(env)
    env.run_build()
    assert seen[0] == seen[1]
    assert env.spec().status is FixStatus.BUILT


def test_lease_lost_while_preparing_defers_and_releases(monkeypatch: pytest.MonkeyPatch) -> None:
    import firstline.engine.fix_build_job as fb

    env_ref: list[BuildEnv] = []
    real = fb.CleanMap.build

    def too_slow(*args: Any, **kwargs: Any) -> Any:
        env_ref[0].clock.advance(901)
        return real(*args, **kwargs)

    monkeypatch.setattr(fb.CleanMap, "build", staticmethod(too_slow))
    env = BuildEnv()
    env_ref.append(env)
    exc = env.work("fix_build")
    assert isinstance(exc, RetryableError) and "lease" in str(exc)
    run_id, _, _ = env.build_run()
    assert [r["status"] for r in env.ledger_rows(run_id)] == ["released"]
    assert env.spec().status is FixStatus.APPROVED
    assert env.build_agent.build_requests == []


def test_withdraw_refused_while_the_build_opens_its_pr(monkeypatch: pytest.MonkeyPatch) -> None:
    """In auto the build moves the spec to built and opens the PR under its own lease. A
    withdrawal in between is refused: the PR opens and the spec is opened, never an open PR
    behind a withdrawn (non-blocking) spec."""
    from firstline.store.fixes import FixStateError

    env = BuildEnv(draft_pr_mode=Mode.AUTO)
    real = env.host.open_draft_pr
    refused: list[str] = []

    def open_while_someone_withdraws(draft: Any) -> Any:
        assert env.spec().status is FixStatus.BUILT
        try:
            env.fixes.withdraw(env.spec().id, APPROVER)
        except FixStateError as exc:
            refused.append(str(exc))
        return real(draft)

    monkeypatch.setattr(env.host, "open_draft_pr", open_while_someone_withdraws)
    env.run_build()
    assert refused and "build is running" in refused[0]
    assert len(env.host.opened) == 1
    assert env.spec().status is FixStatus.OPENED
    assert env.fixes.blocking("fake", KEY) is not None


# -- fix_pr waits while nothing may be written (it is deferred, never acked away) -----------


def _mine(env: BuildEnv) -> list[tuple[str, str]]:
    return [(r["stage"], r["outcome"]) for r in env.outbox_rows() if r["key"] == KEY]


def test_fix_pr_waits_out_the_kill_switch_on_a_capped_change() -> None:
    """Auto over the daily cap: the change waits for tomorrow's fix_pr job. The kill switch is
    on when it runs: deferred (not shadowed and acked, which left the spec on its capped row
    with nothing to click), and the PR opens once the switch is off."""
    env = BuildEnv(draft_pr_mode=Mode.AUTO)
    _three_prs_today(env)
    assert env.work("fix_build") is None
    assert _mine(env) == [("fix_build", "refused_cap")]
    env.settings.set_kill_switch(True, actor="test")
    env.clock.now = NEXT_DAY
    exc = env.work("fix_pr")
    assert isinstance(exc, RetryableError) and "kill_switch" in str(exc)
    assert exc.retry_at == NEXT_DAY + timedelta(minutes=5)
    row = env.job_row("fix_pr")
    assert (row["state"], row["attempts"], row["not_before"]) == (
        "queued",
        0,
        iso(NEXT_DAY + timedelta(minutes=5)),
    )
    _, status, out = env.lane_runs("fix_pr")[-1]
    assert (status, out["reason"]) == ("skipped", "deferred: kill_switch")
    assert _mine(env) == [("fix_build", "refused_cap")]  # nothing submitted, nothing shadowed
    env.clock.now = NEXT_DAY + timedelta(minutes=5)
    exc = env.work("fix_pr")  # still on: it backs off
    assert isinstance(exc, RetryableError)
    assert exc.retry_at == NEXT_DAY + timedelta(minutes=15)
    env.settings.set_kill_switch(False, actor="test")
    env.clock.now = NEXT_DAY + timedelta(minutes=15)
    assert env.work("fix_pr") is None
    assert len(env.host.opened) == 1
    assert env.spec().status is FixStatus.OPENED


def test_fix_pr_waits_out_the_kill_switch_then_find_pr_settles_an_uncertain_change() -> None:
    from firstline.ports.codehost import OpenedPr

    env = BuildEnv(draft_pr_mode=Mode.AUTO)
    env.host.fail = RetryableError("github create pull request: status 502")  # maybe sent
    assert env.work("fix_build") is None
    assert _mine(env) == [("fix_build", "uncertain")]
    env.host.fail = None
    env.settings.set_kill_switch(True, actor="test")
    env.clock.advance(120)  # the fix_pr job's time
    exc = env.work("fix_pr")
    assert isinstance(exc, RetryableError) and "kill_switch" in str(exc)
    assert env.job_row("fix_pr")["state"] == "queued"
    assert _mine(env) == [("fix_build", "uncertain")]
    env.settings.set_kill_switch(False, actor="test")
    env.clock.now = exc.retry_at  # type: ignore[assignment]
    env.host.found = OpenedPr(
        number=5, url="https://github.example.com/acme/acme-api/pull/5", head="h"
    )
    assert env.work("fix_pr") is None
    assert env.host.opened == []  # the earlier attempt had opened it: found, never re-sent
    assert env.spec().status is FixStatus.OPENED
    assert _mine(env)[-1] == ("fix_pr", "already_written")


@pytest.mark.parametrize("mode", [Mode.SHADOW, Mode.OFF])
def test_fix_pr_waits_while_draft_pr_is_shadow_or_off(mode: Mode) -> None:
    from firstline.autonomy import ActionKind
    from firstline.store.settings import SettingsStore

    env = BuildEnv(draft_pr_mode=Mode.AUTO)
    _three_prs_today(env)
    assert env.work("fix_build") is None
    SettingsStore(env.conn).set_autonomy(ActionKind.DRAFT_PR, mode, actor="test")
    env.clock.now = NEXT_DAY
    waits: list[timedelta] = []
    for _ in range(3):
        start = env.clock()
        exc = env.work("fix_pr")
        assert isinstance(exc, RetryableError) and exc.retry_at is not None
        waits.append(exc.retry_at - start)
        env.clock.now = exc.retry_at
    assert [int(w.total_seconds() // 60) for w in waits] == [5, 10, 20]  # the same backoff
    _, status, out = env.lane_runs("fix_pr")[-1]
    assert (status, out["reason"]) == ("skipped", f"deferred: draft_pr_{mode.value}")
    assert _mine(env) == [("fix_build", "refused_cap")]
    SettingsStore(env.conn).set_autonomy(ActionKind.DRAFT_PR, Mode.AUTO, actor="test")
    assert env.work("fix_pr") is None
    assert env.spec().status is FixStatus.OPENED


# -- CodeAgent identity, spend cap and retryable not-started runs -------------------------


def test_build_records_backend_and_provider() -> None:
    env = BuildEnv()
    env.run_build()
    _, _, out = env.build_run()
    assert (out["backend"], out["provider"]) == ("fake", None)


def test_build_passes_max_spend_usd() -> None:
    env = BuildEnv()
    env.run_build()
    [req] = env.build_agent.build_requests
    assert (req.limits.max_spend_usd, req.limits.max_budget_usd) == (D("5"), D("4.0"))


def test_build_provider_deferrals_never_use_attempts(caplog: pytest.LogCaptureFixture) -> None:
    """An approved build keeps waiting out a provider outage, past the limit the other agent
    stages stop at, without using an attempt; each deferral logs one fixed warning."""
    result = build_result(started=False, retryable=True, terminal="error", spend=[])
    env = BuildEnv(builds={KEY: ScriptedBuild(edits=[], test_runs=0, result=result)})
    rounds = PROVIDER_DEFERRAL_LIMIT + 3
    with caplog.at_level(logging.WARNING):
        for _ in range(rounds):
            exc = env.work("fix_build")
            assert isinstance(exc, RetryableError) and exc.retry_at is not None
            row = env.job_row("fix_build")
            assert (row["state"], row["attempts"]) == ("queued", 0)
            env.clock.now = exc.retry_at
    runs = env.lane_runs("fix_build")
    assert [(s, o.get("reason")) for _, s, o in runs] == [("skipped", PROVIDER_DEFERRED)] * rounds
    warnings = [
        r.getMessage()
        for r in caplog.records
        if r.name == "firstline.engine.agent_spend" and r.levelno == logging.WARNING
    ]
    assert (
        warnings
        == [f"fix_build job for case {KEY}: agent provider unavailable; deferred 5 minutes"]
        * rounds
    )
    assert env.spec().status is FixStatus.APPROVED


def test_build_retryable_not_started_releases_and_retries() -> None:
    result = build_result(started=False, retryable=True, terminal="error", spend=[])
    env = BuildEnv(builds={KEY: ScriptedBuild(edits=[], test_runs=0, result=result)})
    exc = env.work("fix_build")
    assert isinstance(exc, RetryableError) and not isinstance(exc, PermanentError)
    assert str(exc) == "agent provider unavailable; retrying later"
    run_id, status, out = env.build_run()
    assert (status, out["reason"]) == ("skipped", "deferred: agent_provider_unavailable")
    assert out["error"].endswith("retrying later")
    assert out["agent"] == {"output": {"report": None, "error": None}}
    assert [r["status"] for r in env.ledger_rows(run_id)] == ["released"]
    assert env.ledger.spent("run", run_id) == D(0)
    assert env.spec().status is FixStatus.APPROVED
    row = env.job_row("fix_build")
    assert (row["state"], row["attempts"]) == ("queued", 0)  # deferred, no attempt used
    assert row["not_before"] == iso(T0 + timedelta(minutes=5))
