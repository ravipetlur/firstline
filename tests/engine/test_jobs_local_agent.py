"""The investigate, fix_spec and fix_build jobs with `LocalAgent` over a scripted FakeProvider:
the build agent never sees ticket text, the stored outputs match a scripted agent's, and the
ledger settles at the exact local spend."""

from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fix_support import (
    APPROVER,
    GOOD_EDIT,
    KEY,
    NEW_TEST,
    REPO,
    T0,
    BuildEnv,
    FixEnv,
    build_report,
    fix_spec,
)
from investigate_support import InvEnv, completed
from investigate_support import finding as inv_finding

from firstline.agents.fake import FakeCodeAgent
from firstline.agents.local import LocalAgent
from firstline.agents.local.loop import ANSWER_TOOL
from firstline.case import Comment
from firstline.lanes.investigate import CheckedFinding
from firstline.llm.converse import ModelUsage
from firstline.llm.fake import FakeCall, FakeProvider, FakeTurn
from firstline.llm.pricing import Pricing
from firstline.llm.types import Usage
from firstline.ports.agent import CodeAgent
from firstline.store.fixes import FixStatus

MODEL = "claude-opus-5-5"  # every stage's default model
SENTINEL = "ticket-sentinel-5c9e"
READ = f"{REPO}/webhooks/retry.py"
STAGES = ("investigate", "fix_spec", "fix_build")
# What the engine records about the run rather than what it produced: these differ between a
# scripted agent and the local loop by design.
IGNORED = frozenset(
    {
        "backend",
        "provider",
        "spend",
        "turns",
        "tool_calls",
        "settled_usd",
        "settled_basis",
        "sdk_cost_usd",
    }
)
RESERVED = {"investigate": Decimal(2), "fix_spec": Decimal(1), "fix_build": Decimal(5)}
# What each stage's run produced, stored behind the output scrub.
PRODUCED = {
    "investigate": ("agent",),
    "fix_spec": ("agent",),
    "fix_build": ("diff", "test_runs", "report"),
}


def call(name: str, **args: object) -> FakeCall:
    return FakeCall(name, args)


def answer_turns(
    stage: str, usage: tuple[tuple[ModelUsage, ...] | None, ...] = (None, None, None)
) -> list[FakeTurn]:
    """The scripted conversation that gives the same answer as the stage's scripted agent:
    a Read, then the answer (the build makes the scripted build's edits and one test run)."""
    if stage == "investigate":
        calls = [(call("Read", file_path=READ),), (call(ANSWER_TOOL, **_dump(inv_finding())),)]
    elif stage == "fix_spec":
        calls = [(call("Read", file_path=READ),), (call(ANSWER_TOOL, **_dump(fix_spec())),)]
    else:
        calls = [
            (
                call(
                    "edit_file",
                    path=GOOD_EDIT.path,
                    old_text=GOOD_EDIT.old_text,
                    new_text=GOOD_EDIT.new_text,
                ),
                call("create_file", path=NEW_TEST.path, content=NEW_TEST.content),
            ),
            (call("run_tests"),),
            (call(ANSWER_TOOL, **_dump(build_report())),),
        ]
    return [FakeTurn(calls=c, usage=u) for c, u in zip(calls, usage, strict=False)]


def _dump(model: Any) -> dict[str, Any]:
    return model.model_dump(mode="json")


def local_agent(stage: str, turns: list[FakeTurn]) -> tuple[LocalAgent, FakeProvider]:
    provider = FakeProvider({}, turns={(stage, KEY): turns})
    return LocalAgent(provider, Pricing.load()), provider


def run_stage(
    stage: str, agent: CodeAgent | None, tmp_path: Path
) -> tuple[str, dict[str, Any], Callable[[], list[Any]]]:
    """Run `stage`'s real job once with `agent` (None: the env's scripted FakeCodeAgent);
    the run's status, its stored output, and a reader of its ledger rows."""
    if stage == "investigate":
        inv = InvEnv(
            tmp_path, agent=agent if agent is not None else FakeCodeAgent({KEY: completed()})
        )
        inv.drain()
        run_id, status, out = inv.inv_run()
        return status, out, lambda: inv.ledger_rows(run_id)
    if stage == "fix_spec":
        spec_env = FixEnv(agent=agent)
        spec_env.run()
        run_id, status, out = spec_env.spec_run()
        return status, out, lambda: spec_env.ledger_rows(run_id)
    build_env = BuildEnv(agent=agent)
    build_env.run_build()
    run_id, status, out = build_env.build_run()
    return status, out, lambda: build_env.ledger_rows(run_id)


def kept(out: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in out.items() if k not in IGNORED}


# --- the build never sees ticket text --------------------------------------------------------


class SpecThenBuildEnv(BuildEnv):
    """A BuildEnv whose spec comes from the real fix_spec job: the ticket's body and a
    customer comment carry SENTINEL, the earlier stages' runs are stored and fix_spec is
    queued; approving the spec queues fix_build."""

    def seed_build(self, found: CheckedFinding | None, status: FixStatus | None) -> None:
        case = self.source.get_case(KEY)
        comment = Comment(
            id="c2", author_id="customer-7", body=f"Still failing {SENTINEL}", created=T0
        )
        self.source.edit(
            KEY,
            body=f"{case.body} Customer note: {SENTINEL}",
            comments=[*case.comments, comment],
        )
        self.seed(KEY, found)


def test_build_job_never_sends_ticket_text() -> None:
    provider = FakeProvider(
        {},
        turns={
            ("fix_spec", KEY): answer_turns("fix_spec"),
            ("fix_build", KEY): [
                FakeTurn(calls=(call("Read", file_path=READ),)),
                *answer_turns("fix_build")[:2],
                FakeTurn(calls=(call("view_diff"),)),
                answer_turns("fix_build")[2],
            ],
        },
    )
    env = SpecThenBuildEnv(agent=LocalAgent(provider, Pricing.load()))
    env.run()  # the fix_spec job
    [row] = env.spec_rows()
    assert row.status is FixStatus.PENDING
    env.spec_id = row.id
    env.fixes.approve(row.id, APPROVER, env.queue)
    env.run_build()  # the fix_build job
    assert env.spec().status is FixStatus.BUILT

    spec_requests = [r for r in provider.converse_requests if r.prompt_tag == "fix_spec@1"]
    build_requests = [r for r in provider.converse_requests if r.prompt_tag == "fix_build@1"]
    assert len(spec_requests) == 2 and len(build_requests) == 5
    # The spec agent was shown the ticket, body and comment...
    shown = repr(spec_requests[0])
    assert f"Customer note: {SENTINEL}" in shown and f"Still failing {SENTINEL}" in shown
    # ...the build agent never, in any request (first message, file reads, tool results).
    for request in build_requests:
        assert SENTINEL not in repr(request)


# --- the same stored outputs as a scripted agent ---------------------------------------------


@pytest.mark.parametrize("stage", STAGES)
def test_jobs_store_same_output_as_scripted_agent(stage: str, tmp_path: Path) -> None:
    fake_status, fake_out, _ = run_stage(stage, None, tmp_path / "fake")
    agent, _ = local_agent(stage, answer_turns(stage))
    local_status, local_out, _ = run_stage(stage, agent, tmp_path / "local")

    assert fake_status == local_status == "done"
    assert kept(local_out) == kept(fake_out)
    # What the run produced is there, past the output scrub.
    assert all("output" in local_out[k] for k in PRODUCED[stage])
    # The comparison leaves out only what records the run itself.
    assert (fake_out["backend"], local_out["backend"]) == ("fake", "local")
    assert (fake_out["provider"], local_out["provider"]) == (None, "fake")
    assert local_out["settled_basis"] == "complete"
    # Every left-out key is one both runs record, so none hides an output only one produced.
    assert IGNORED <= set(local_out) and IGNORED <= set(fake_out)


# --- the ledger settles at the exact local spend ---------------------------------------------


@pytest.mark.parametrize("stage", STAGES)
def test_jobs_settle_exact_local_spend(stage: str, tmp_path: Path) -> None:
    pricing = Pricing.load()
    reserved = RESERVED[stage]

    # Priced exactly: every call's reported usage at the price table's rates.
    usages = (
        Usage(1200, 300, cache_read_tokens=400, cache_write_tokens=100),
        Usage(900, 200),
        Usage(700, 150, cache_read_tokens=50),
    )
    scripted = tuple((ModelUsage(MODEL, u),) for u in usages)
    agent, _ = local_agent(stage, answer_turns(stage, scripted))
    status, out, rows = run_stage(stage, agent, tmp_path / "priced")
    calls = 3 if stage == "fix_build" else 2
    exact = sum((pricing.cost(MODEL, u) for u in usages[:calls]), Decimal(0))
    assert status == "done"
    assert (Decimal(out["settled_usd"]), out["settled_basis"]) == (exact, "complete")
    assert [(r["status"], Decimal(r["actual_usd"])) for r in rows()] == [("settled", exact)]
    assert 0 < exact < reserved

    # Zero when no call was billed: the provider refused the first request.
    agent, _ = local_agent(stage, [FakeTurn(error="rejected")])
    status, out, rows = run_stage(stage, agent, tmp_path / "unbilled")
    assert status == "failed" and out["terminal"] == "error"
    assert (out["settled_usd"], out["settled_basis"], out["spend"]) == ("0", "complete", [])
    assert [(r["status"], Decimal(r["actual_usd"])) for r in rows()] == [("settled", Decimal(0))]

    # A serving model without a price (a fallback the provider chose): the full reservation.
    fallback = (
        ModelUsage(MODEL, Usage(1000, 100)),
        ModelUsage("unpriced-fallback-model", Usage(500, 50)),
    )
    agent, _ = local_agent(stage, answer_turns(stage, (fallback,)))
    status, out, rows = run_stage(stage, agent, tmp_path / "unpriced")
    assert status == "failed" and out["terminal"] == "error"
    assert (Decimal(out["settled_usd"]), out["settled_basis"]) == (reserved, "unpriced")
    assert {s["model"] for s in out["spend"]} == {MODEL, "unpriced-fallback-model"}
    assert [(r["status"], Decimal(r["actual_usd"])) for r in rows()] == [("settled", reserved)]
