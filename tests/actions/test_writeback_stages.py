from test_writeback import Env, slack

from firstline.actions.models import ActionProposal
from firstline.actions.writeback import WriteOutcome
from firstline.autonomy import ActionKind, Mode
from firstline.connectors.base import NoteCapability
from firstline.store import Job


def inv_job(env: Env) -> Job:
    assert env.queue.enqueue("fake", "SUP-1", env.revision, "investigate")
    job = env.queue.claim("w2")
    assert job is not None and job.stage == "investigate"
    return job


def inv_note(env: Env, run_id: str = "r2") -> ActionProposal:
    return env.note(run_id=run_id, line="Likely cause is in the config loader").model_copy(
        update={"kind": ActionKind.INVESTIGATION_NOTE, "stage": "investigate"}
    )


def test_assist_and_investigation_note_same_revision_both_written() -> None:
    env = Env()
    job = inv_job(env)
    assert env.wb.submit(env.note(), job=env.job) == WriteOutcome.WRITTEN
    assert env.wb.submit(inv_note(env), job=job) == WriteOutcome.WRITTEN
    assert len(env.source.posted) == 2
    assert [r["stage"] for r in env.outbox()] == ["triage", "investigate"]


def test_investigation_note_dedupes_within_stage() -> None:
    env = Env()
    job = inv_job(env)
    assert env.wb.submit(inv_note(env), job=job) == WriteOutcome.WRITTEN
    assert env.wb.submit(inv_note(env), job=job) == WriteOutcome.ALREADY_WRITTEN
    assert len(env.source.posted) == 1


def test_investigation_note_respects_its_own_mode() -> None:
    env = Env(
        autonomy={ActionKind.INTERNAL_NOTE: Mode.AUTO, ActionKind.INVESTIGATION_NOTE: Mode.SHADOW}
    )
    job = inv_job(env)
    assert env.wb.submit(inv_note(env), job=job) == WriteOutcome.SHADOWED
    assert env.source.posted == []
    assert env.wb.submit(env.note(), job=env.job) == WriteOutcome.WRITTEN


def test_investigation_note_unsupported_capability_refused() -> None:
    env = Env(capability=NoteCapability.UNSUPPORTED)
    job = inv_job(env)
    assert env.wb.submit(inv_note(env), job=job) == WriteOutcome.REFUSED_UNSUPPORTED
    assert env.source.posted == []


def test_investigation_note_has_no_mode_cap() -> None:
    from firstline.autonomy import MODE_CAPS

    assert ActionKind.INVESTIGATION_NOTE not in MODE_CAPS


def test_slack_dedupe_by_stage() -> None:
    env = Env()
    job = inv_job(env)
    first = slack(env)
    later = slack(env).model_copy(update={"stage": "investigate", "run_id": "r2"})
    assert env.wb.submit(first, job=env.job) == WriteOutcome.WRITTEN
    assert env.wb.submit(later, job=job) == WriteOutcome.WRITTEN
    assert len(env.notifier.sent) == 2
    again = later.model_copy(update={"run_id": "r3"})
    assert env.wb.submit(again, job=job) == WriteOutcome.ALREADY_WRITTEN
    assert len(env.notifier.sent) == 2


def test_stage_mismatch_refused() -> None:
    env = Env()
    proposal = slack(env).model_copy(update={"stage": "investigate"})
    assert env.job.stage == "triage"
    assert env.wb.submit(proposal, job=env.job) == WriteOutcome.REFUSED_STALE_FENCE
    assert env.notifier.sent == []
    rows = env.outbox()
    assert [(r["stage"], r["outcome"]) for r in rows] == [("investigate", "refused_stale_fence")]
    # An investigation note under the triage job is refused too.
    assert env.wb.submit(inv_note(env), job=env.job) == WriteOutcome.REFUSED_STALE_FENCE
    assert env.source.posted == []
