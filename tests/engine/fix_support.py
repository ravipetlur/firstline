"""Shared test environment for the fix stages.

`FixEnv` wires a `FixSpecJob` over one in-memory database and one fake clock: a fake ticket
source, a `FakeCodeReader` holding one fix repo (it is both the snapshot exporter and the real
code reader), Writeback with a fake Slack notifier, and hooks that stand in for the worker's.
`seed` stores what the earlier stages leave behind for a ticket (a triage verdict and a checked
finding, both from DONE runs) and queues its `fix_spec` job.

`BuildEnv` adds a `FixBuildJob` on the same parts: a scripted test runner, a fake code host
behind Writeback (`draft_pr` in the given mode) and an approved spec with its `fix_build` job.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from investigate_support import FakeClock, FakeTools, SeqRunStore, spend

from firstline.actions.models import ActionProposal
from firstline.actions.writeback import Writeback, WriteOutcome
from firstline.agents.fake import FakeCodeAgent, ScriptedBuild, ScriptedEdit
from firstline.autonomy import ActionKind, Mode
from firstline.case import Case, Comment, case_revision
from firstline.config import BudgetConfig, FixConfig
from firstline.connectors.base import RetryableError
from firstline.connectors.code.catalog import FixRepoSpec, RepoSpec
from firstline.connectors.code.fake import FakeCodeReader, FakeRepo
from firstline.connectors.container_fake import FakeTestRunner
from firstline.connectors.fake import FAKE_BOT_ID, FakeNotifier, FakeTicketSource
from firstline.engine.fix_build_job import FixBuildJob
from firstline.engine.fix_spec_job import FixSpecJob
from firstline.engine.investigate_job import StageHooks
from firstline.engine.worker import retry_later
from firstline.lanes.investigate import CheckedFinding
from firstline.llm.ledger import Ledger
from firstline.llm.pricing import Pricing
from firstline.ports.agent import (
    AgentResult,
    BuildReport,
    BuildRequest,
    BuildResult,
    CodeAgent,
    Evidence,
    FixSpec,
    InvestigationRequest,
    PlannedChange,
    SpecRequest,
    SpecResult,
)
from firstline.ports.codehost import OpenedPr, PullRequestDraft
from firstline.ports.tests import TestRun, TestRunner
from firstline.safety.redact import Redactor
from firstline.safety.scrub import scrub
from firstline.store import Job, JobQueue, SettingsStore, open_db
from firstline.store.db import iso
from firstline.store.fixes import FixSpecRow, FixStatus, FixStore
from firstline.store.reviews import ReviewStore

BOTS = frozenset({FAKE_BOT_ID})
T0 = datetime(2026, 1, 1, 12, tzinfo=UTC)
KEY = "SUP-1"
REPO = "acme-api"
SHA = "c" * 40
EMAIL = "jane.doe@acme.example"
SECRET = b"s3cret"
ALLOWED_HOSTS = frozenset({"example.com"})
RETRY_PY = "".join(f"line {i} of the retry loop\n" for i in range(1, 41))
TEST_PY = "def test_retry():\n    assert True\n"
OWN_NOTE = "Firstline investigation: own-note-sentinel"


def fix_repo(name: str = REPO, *, fix: bool = True, branch: str = "main") -> RepoSpec:
    return RepoSpec(
        name=name,
        url=f"file:///fake/{name}.git",
        default_branch=branch,
        fix=FixRepoSpec(
            github=f"acme/{name}",
            fork=f"firstline-bot/{name}",
            image="registry.example.com/acme-api-test:1",
            test_command=("pytest", "-q"),
            paths=("webhooks/**", "tests/**"),
        )
        if fix
        else None,
    )


def make_case(key: str = KEY, *, labels: str | None = None) -> Case:
    fields = {"component": "webhooks"}
    if labels is not None:
        fields["labels"] = labels
    return Case(
        source="fake",
        key=key,
        title="Webhook retries fail after deploy",
        body=f"Deliveries time out. Contact {EMAIL} for details.",
        status="open",
        fields=fields,
        comments=[Comment(id="c1", author_id=FAKE_BOT_ID, body=OWN_NOTE, created=T0)],
        updated=T0,
    )


def finding(**over: Any) -> CheckedFinding:
    data: dict[str, Any] = {
        "summary": "Retry loop gives up after one attempt",
        "likely_cause": "The backoff counter is reset on every pass.",
        "confidence": "high",
        "evidence": [
            Evidence(kind="code", ref=f"{REPO}:webhooks/retry.py:L10-L12", detail="Counter reset")
        ],
        "what_to_check": ["Where the retry counter is declared"],
        "needs_engineering": True,
    }
    data.update(over)
    return CheckedFinding.model_validate(data)


def fix_spec(**over: Any) -> FixSpec:
    data: dict[str, Any] = {
        "title": "Keep the retry counter across passes",
        "problem": "The counter is reset inside the loop, so only one attempt runs.",
        "change": [
            PlannedChange(
                path="webhooks/retry.py", action="modify", what="Move the counter out of the loop"
            ),
            PlannedChange(
                path="tests/test_retry_attempts.py", action="create", what="Cover three attempts"
            ),
        ],
        "tests": ["tests/test_retry_attempts.py passes"],
    }
    data.update(over)
    return FixSpec.model_validate(data)


def spec_result(**over: Any) -> SpecResult:
    data: dict[str, Any] = {
        "spec": fix_spec(),
        "terminal": "completed",
        "sdk_cost_usd": Decimal("0.58"),
        "spend": spend(),
        "turns": 5,
    }
    data.update(over)
    return SpecResult.model_validate(data)


class CallbackFixAgent:
    """A CodeAgent whose spec run is a test function (it may call tools or the checkpoint)."""

    backend = "fake"
    provider: str | None = None

    def __init__(self, fn: Callable[[SpecRequest], SpecResult]) -> None:
        self.fn = fn
        self.spec_requests: list[SpecRequest] = []

    def investigate(self, req: InvestigationRequest) -> AgentResult:
        raise AssertionError("the spec stage never investigates")

    def draft_spec(self, req: SpecRequest) -> SpecResult:
        self.spec_requests.append(req)
        return self.fn(req)

    def build_fix(self, req: BuildRequest) -> BuildResult:
        raise AssertionError("the spec stage never builds")


def _leaves(value: Any) -> list[str]:
    if isinstance(value, dict):
        return [s for v in value.values() for s in _leaves(v)]  # pyright: ignore[reportUnknownVariableType]
    if isinstance(value, list):
        return [s for v in value for s in _leaves(v)]  # pyright: ignore[reportUnknownVariableType]
    return [] if value is None else [str(value)]


class FixEnv:
    def __init__(
        self,
        *,
        agent: CodeAgent | None = None,
        cfg: FixConfig | None = None,
        budget: BudgetConfig | None = None,
        draft_pr_mode: Mode = Mode.SHADOW,
        keys: Sequence[str] = (KEY,),
        labels: str | None = None,
        slack: bool = True,
        config_kill_switch: bool = False,
        seed: bool = True,
        stored_hosts: frozenset[str] = ALLOWED_HOSTS,
    ) -> None:
        """`stored_hosts`: the allowed hosts of the hooks' output scrub (the worker's)."""
        self.stored_hosts = stored_hosts
        self.clock = FakeClock(T0)
        self.conn: sqlite3.Connection = open_db(":memory:")
        self.queue = JobQueue(self.conn, clock=self.clock)
        self.runs = SeqRunStore(self.conn, clock=self.clock)
        self.ledger = Ledger(self.conn, budget or BudgetConfig(), clock=self.clock)
        self.settings = SettingsStore(self.conn, clock=self.clock)
        self.fixes = FixStore(self.conn, clock=self.clock)
        self.source = FakeTicketSource([make_case(k, labels=labels) for k in keys])
        self.repo = FakeRepo(
            spec=fix_repo(),
            files={"webhooks/retry.py": RETRY_PY, "tests/test_retry.py": TEST_PY},
            commit=SHA,
        )
        self.reader = FakeCodeReader([self.repo])
        self.fake_agent = FakeCodeAgent({}, specs={k: spec_result() for k in keys})
        self.agent: CodeAgent = agent if agent is not None else self.fake_agent
        self.notifier = FakeNotifier()
        self.tools = FakeTools()
        self.tool_cases: list[Case] = []
        self.held: dict[str, Redactor] = {}
        self.cfg = cfg or FixConfig(enabled=True)

        def tools_factory(case: Case, redactor: Redactor) -> FakeTools:
            self.tool_cases.append(case)
            return self.tools

        self.wb = Writeback(
            self.conn,
            settings=self.settings,
            queue=self.queue,
            autonomy={k: Mode.AUTO for k in ActionKind},
            readers={"fake": self.source},
            note_writers={"fake": self.source},
            notifier=self.notifier if slack else None,
            slack_channel="#eng" if slack else None,
            bot_account_ids=BOTS,
            originals=self._originals,
            allowed_hosts=ALLOWED_HOSTS,
            clock=self.clock,
            config_kill_switch=config_kill_switch,
        )
        self.spec_job = FixSpecJob(
            queue=self.queue,
            runs=self.runs,
            ledger=self.ledger,
            pricing=Pricing.load(),
            agent=self.agent,
            exporter=self.reader,
            real=self.reader,
            tools_factory=tools_factory,
            repos={REPO: fix_repo(), "docs-site": fix_repo("docs-site", fix=False)},
            cfg=self.cfg,
            fixes=self.fixes,
            settings_conn=self.conn,
            draft_pr_mode=draft_pr_mode,
            clock=self.clock,
            log_query_names=["api-errors"],
            allowed_hosts=ALLOWED_HOSTS,
            config_kill_switch=config_kill_switch,
            bot_account_ids=BOTS,
            slack_configured=slack,
        )
        self.spec_job.attach(
            StageHooks(
                hold=self._hold,
                submit=self._submit,
                revision=self._revision,
                stored=self._stored,
                safe_error=lambda exc, r: f"{type(exc).__name__}: {exc}"[:200],
            )
        )
        if seed:
            for k in keys:
                self.seed(k)

    # -- hooks (the worker's, in miniature) --------------------------------------------------

    def _originals(self, ref: str) -> frozenset[str]:
        r = self.held.get(ref)
        return r.originals if r is not None else frozenset()

    def _hold(self, run_id: str, redactor: Redactor) -> None:
        self.held[run_id] = redactor

    def _submit(self, proposal: ActionProposal, job: Job) -> WriteOutcome:
        bound = proposal.model_copy(
            update={
                "source": job.source,
                "key": job.key,
                "revision": job.revision,
                "stage": job.stage,
            }
        )
        return self.wb.submit(bound, job=job)

    def _revision(self, job: Job) -> str:
        return case_revision(self.source.get_case(job.key), bot_account_ids=BOTS)

    def _stored(self, value: Any, redactor: Redactor) -> dict[str, Any]:
        leaves = _leaves(value)
        found: list[str] = []
        for text in [*leaves, "\n".join(leaves)]:
            result = scrub(text, originals=redactor.originals, allowed_hosts=self.stored_hosts)
            for v in result.violations:
                category = "link" if v.startswith("link:") else v
                if category not in found:
                    found.append(category)
        return {"withheld": "scrub", "violations": found} if found else {"output": value}

    # -- setup -------------------------------------------------------------------------------

    def revision(self, key: str = KEY) -> str:
        return case_revision(self.source.get_case(key), bot_account_ids=BOTS)

    def _done_run(self, key: str, stage: str, output: dict[str, Any]) -> None:
        self.queue.enqueue("fake", key, self.revision(key), stage=stage)
        job_id = self.conn.execute(
            "SELECT id FROM jobs WHERE source='fake' AND key=? AND revision=? AND stage=?",
            (key, self.revision(key), stage),
        ).fetchone()["id"]
        self.conn.execute("UPDATE jobs SET state='done' WHERE id=?", (job_id,))
        self.conn.execute(
            "INSERT INTO runs (run_id, job_id, lane, status, output_json, started_at, finished_at)"
            " VALUES (?, ?, ?, 'done', ?, ?, ?)",
            (
                f"{stage}-{key}",
                job_id,
                stage,
                json.dumps(output),
                iso(self.clock()),
                iso(self.clock()),
            ),
        )

    def seed(
        self, key: str = KEY, found: CheckedFinding | None = None, *, with_finding: bool = True
    ) -> None:
        """What triage and investigate leave for `key`, then its queued fix_spec job."""
        verdict = {
            "route": "bug",
            "priority": "p2",
            "labels": ["webhooks"],
            "confidence": 0.9,
            "rationale": "Retries fail after the deploy.",
            "source": "model",
        }
        self._done_run(key, "triage", {"output": verdict, "outcomes": []})
        agent: dict[str, Any] = (
            {"output": {"finding": (found or finding()).model_dump(mode="json"), "dropped": []}}
            if with_finding
            else {"withheld": "scrub", "violations": ["leak:EMAIL"]}
        )
        self._done_run(key, "investigate", {"agent": agent, "outcomes": ["written"]})
        self.queue.enqueue("fake", key, self.revision(key), stage="fix_spec")

    # -- running -----------------------------------------------------------------------------

    def claim(self) -> Job:
        job = self.queue.claim("w1", lease_seconds=900)
        assert job is not None and job.stage == "fix_spec", job
        return job

    def prepared(self, job: Job) -> tuple[Case, Redactor]:
        """As the worker's _prepare leaves it: the raw case and a Redactor that redacted it."""
        case = self.source.get_case(job.key)
        redactor = Redactor(case.key, SECRET)
        redactor.redact_case(case)
        return case, redactor

    def run(self) -> Job:
        job = self.claim()
        case, redactor = self.prepared(job)
        self.spec_job.run(job, case, redactor)
        self.queue.ack(job)
        return job

    def work(self) -> BaseException | None:
        """Claim the next fix_spec job and finish it as the worker does: acked when the run
        returns, a retryable error deferred (or retried). Returns the error, if any."""
        job = self.claim()
        case, redactor = self.prepared(job)
        try:
            self.spec_job.run(job, case, redactor)
        except RetryableError as exc:
            retry_later(self.queue, job, exc, str(exc))
            return exc
        self.queue.ack(job)
        return None

    # -- reading -----------------------------------------------------------------------------

    def spec_runs(self) -> list[tuple[str, str, dict[str, Any]]]:
        rows = self.conn.execute(
            "SELECT run_id, status, output_json FROM runs WHERE lane='fix_spec' ORDER BY rowid"
        ).fetchall()
        return [
            (r["run_id"], r["status"], json.loads(r["output_json"] or "null") or {}) for r in rows
        ]

    def spec_run(self) -> tuple[str, str, dict[str, Any]]:
        runs = self.spec_runs()
        assert len(runs) == 1, runs
        return runs[0]

    def spec_rows(self) -> list[FixSpecRow]:
        ids = [r["id"] for r in self.conn.execute("SELECT id FROM fix_specs ORDER BY id")]
        rows = [self.fixes.get(i) for i in ids]
        return [r for r in rows if r is not None]

    def ledger_rows(self, run_id: str) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT status, est_usd, actual_usd FROM ledger WHERE run_id=? ORDER BY id", (run_id,)
        ).fetchall()

    def audit(self, event: str) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT detail_json FROM audit WHERE event=? ORDER BY id", (event,)
        ).fetchall()
        return [json.loads(r["detail_json"]) for r in rows]

    def outbox(self) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT kind, stage, outcome FROM outbox WHERE stage != ? ORDER BY id", (EVIDENCE,)
        ).fetchall()


# -- the build stage ------------------------------------------------------------------------

APPROVER = "maya"
GOOD_EDIT = ScriptedEdit(
    tool="edit_file",
    path="webhooks/retry.py",
    old_text="line 10 of the retry loop\n",
    new_text="line 10 of the retry loop, counter kept across passes\n",
)
NEW_TEST = ScriptedEdit(
    tool="create_file",
    path="tests/test_retry_attempts.py",
    content="def test_three_attempts():\n    assert 3 == 3\n",
)


def build_report(**over: Any) -> BuildReport:
    data: dict[str, Any] = {
        "summary": "Moved the retry counter out of the loop.",
        "tests_added": ["tests/test_retry_attempts.py"],
    }
    data.update(over)
    return BuildReport.model_validate(data)


def build_result(**over: Any) -> BuildResult:
    data: dict[str, Any] = {
        "report": build_report(),
        "terminal": "completed",
        "sdk_cost_usd": Decimal("2.10"),
        "spend": spend(),
        "turns": 12,
    }
    data.update(over)
    return BuildResult.model_validate(data)


def passing_run() -> TestRun:
    return TestRun(exit_code=0, duration_s=1.5, output_tail="3 passed in 1.50s")


EVIDENCE = "evidence"  # the stage of the rows `clear_bar` seeds (left out of outbox reads)


def clear_bar(conn: sqlite3.Connection, clock: Callable[[], datetime], useful: int = 80) -> None:
    """Reviewed `draft_pr` proposals for other tickets: 80 useful of 80 clears the default
    0.95 bar, which `draft_pr: auto` needs (below it Writeback acts as suggest)."""
    store = ReviewStore(conn, clock=clock)
    for i in range(useful):
        cur = conn.execute(
            "INSERT INTO outbox (run_id, kind, source, key, stage, outcome, payload_json,"
            " created_at, updated_at) VALUES ('ev', 'draft_pr', 'fake', ?, ?, 'suggested',"
            ' \'{"revision": "ev"}\', ?, ?)',
            (f"EV-{i}", EVIDENCE, iso(clock()), iso(clock())),
        )
        assert cur.lastrowid is not None
        store.add(cur.lastrowid, "useful", reviewer=APPROVER)


class FakeCodeHost:
    def __init__(self) -> None:
        self.found: OpenedPr | None = None
        self.fail: BaseException | None = None
        self.opened: list[PullRequestDraft] = []

    def find_pr(self, draft: PullRequestDraft) -> OpenedPr | None:
        return self.found

    def open_draft_pr(self, draft: PullRequestDraft) -> OpenedPr:
        if self.fail is not None:
            raise self.fail
        self.opened.append(draft)
        return OpenedPr(number=7, url="https://github.example.com/acme/acme-api/pull/7", head="h")


class CallbackBuildAgent:
    """A CodeAgent whose build is a test function (it may call the tools or the checkpoint)."""

    backend = "fake"
    provider: str | None = None

    def __init__(self, fn: Callable[[BuildRequest], BuildResult]) -> None:
        self.fn = fn
        self.build_requests: list[BuildRequest] = []

    def investigate(self, req: InvestigationRequest) -> AgentResult:
        raise AssertionError("the build stage never investigates")

    def draft_spec(self, req: SpecRequest) -> SpecResult:
        raise AssertionError("the build stage never drafts a spec")

    def build_fix(self, req: BuildRequest) -> BuildResult:
        self.build_requests.append(req)
        return self.fn(req)


class BuildEnv(FixEnv):
    def __init__(
        self,
        *,
        agent: CodeAgent | None = None,
        builds: dict[str, ScriptedBuild] | None = None,
        runner: TestRunner | None = None,
        cfg: FixConfig | None = None,
        budget: BudgetConfig | None = None,
        draft_pr_mode: Mode = Mode.SHADOW,
        approvers: frozenset[str] = frozenset({APPROVER}),
        config_kill_switch: bool = False,
        spec_status: FixStatus | None = FixStatus.APPROVED,
        found: CheckedFinding | None = None,
        stored_hosts: frozenset[str] = ALLOWED_HOSTS,
        branch: str = "main",
    ) -> None:
        """`branch`: the branch the catalog tracks for the repo.
        `spec_status`: the spec row the build finds (APPROVED through `FixStore.approve`,
        which queues the job; any other status gets a queued job by hand; None: no row)."""
        scripted = (
            builds
            if builds is not None
            else {KEY: ScriptedBuild(edits=[GOOD_EDIT, NEW_TEST], result=build_result())}
        )
        self.build_agent = FakeCodeAgent({}, builds=scripted)
        super().__init__(
            agent=agent if agent is not None else self.build_agent,
            cfg=cfg,
            budget=budget,
            draft_pr_mode=draft_pr_mode,
            slack=False,
            config_kill_switch=config_kill_switch,
            seed=False,
            stored_hosts=stored_hosts,
        )
        if draft_pr_mode is Mode.AUTO:
            clear_bar(self.conn, self.clock)
        self.host = FakeCodeHost()
        self.fake_runner = FakeTestRunner({REPO: [passing_run()]})
        self.runner: TestRunner = runner if runner is not None else self.fake_runner
        spec = fix_repo().fix
        assert spec is not None
        self.wb = Writeback(
            self.conn,
            settings=self.settings,
            queue=self.queue,
            autonomy={**{k: Mode.AUTO for k in ActionKind}, ActionKind.DRAFT_PR: draft_pr_mode},
            readers={"fake": self.source},
            note_writers={"fake": self.source},
            notifier=None,
            slack_channel=None,
            bot_account_ids=BOTS,
            originals=self._originals,
            allowed_hosts=ALLOWED_HOSTS,
            clock=self.clock,
            config_kill_switch=config_kill_switch,
            code_host=self.host,
            fix_repos={REPO: spec},
            fixes=self.fixes,
            approvers=approvers,
        )
        self.build_job = FixBuildJob(
            queue=self.queue,
            runs=self.runs,
            ledger=self.ledger,
            pricing=Pricing.load(),
            agent=self.agent,
            exporter=self.reader,
            real=self.reader,
            runner=self.runner,
            repos={
                REPO: fix_repo(branch=branch),
                "docs-site": fix_repo("docs-site", fix=False),
            },
            cfg=self.cfg,
            fixes=self.fixes,
            settings_conn=self.conn,
            draft_pr_mode=draft_pr_mode,
            clock=self.clock,
            config_kill_switch=config_kill_switch,
        )
        self.build_job.attach(
            StageHooks(
                hold=self._hold,
                submit=self._submit,
                revision=self._revision,
                stored=self._stored,
                safe_error=lambda exc, r: f"{type(exc).__name__}: {exc}"[:200],
            )
        )
        self.spec_id: int | None = None
        self.seed_build(found, spec_status)

    def seed_build(self, found: CheckedFinding | None, status: FixStatus | None) -> None:
        """What the earlier stages leave: the verdict, the finding and (unless None) the
        spec row in `status`, with its fix_build job queued."""
        self._done_run(KEY, "triage", {"output": {"route": "bug"}, "outcomes": []})
        agent = {"output": {"finding": (found or finding()).model_dump(mode="json")}}
        self._done_run(KEY, "investigate", {"agent": agent, "outcomes": ["written"]})
        if status is None:
            self.queue.enqueue("fake", KEY, self.revision(), stage="fix_build")
            return
        self.spec_id = self.fixes.add(
            source="fake",
            key=KEY,
            revision=self.revision(),
            run_id="fix_spec-SUP-1",
            repo=REPO,
            status=FixStatus.PENDING,
            spec=fix_spec().model_dump(mode="json"),
        )
        if status is FixStatus.APPROVED:
            self.fixes.approve(self.spec_id, APPROVER, self.queue)
            return
        self.conn.execute("UPDATE fix_specs SET status=? WHERE id=?", (status.value, self.spec_id))
        self.queue.enqueue("fake", KEY, self.revision(), stage="fix_build")

    # -- running -----------------------------------------------------------------------------

    def claim_stage(self, stage: str) -> Job:
        job = self.queue.claim("w1", lease_seconds=900)
        assert job is not None and job.stage == stage, job
        return job

    def run_build(self) -> Job:
        """Claim and run the fix_build job; acked when it returns (as the worker does)."""
        job = self.claim_stage("fix_build")
        case, redactor = self.prepared(job)
        self.build_job.run(job, case, redactor)
        self.queue.ack(job)
        return job

    def work(self, stage: str) -> BaseException | None:
        """Claim the next job (it must be `stage`) and finish it as the worker does: acked when
        the run returns, a retryable error retried (deferred when it names a time), anything
        else dead. Returns the error, if any."""
        job = self.claim_stage(stage)
        case, redactor = self.prepared(job)
        run = self.build_job.run if stage == "fix_build" else self.build_job.run_pr
        try:
            run(job, case, redactor)
        except RetryableError as exc:
            retry_later(self.queue, job, exc, str(exc))
            return exc
        except Exception as exc:
            self.queue.fail(job, str(exc), retryable=False)
            return exc
        self.queue.ack(job)
        return None

    def run_pr(self) -> Job:
        job = self.claim_stage("fix_pr")
        case, redactor = self.prepared(job)
        self.build_job.run_pr(job, case, redactor)
        self.queue.ack(job)
        return job

    def approve_pr(self, approver: str = APPROVER) -> int:
        """Click "Open draft PR" on the spec's suggested row; its outbox id."""
        oid = self.spec().outbox_id
        assert oid is not None
        self.fixes.approve_pr(oid, approver, self.queue)
        return oid

    # -- reading -----------------------------------------------------------------------------

    def lane_runs(self, lane: str) -> list[tuple[str, str, dict[str, Any]]]:
        rows = self.conn.execute(
            "SELECT run_id, status, output_json FROM runs WHERE lane=? ORDER BY rowid", (lane,)
        ).fetchall()
        return [
            (r["run_id"], r["status"], json.loads(r["output_json"] or "null") or {}) for r in rows
        ]

    def build_run(self) -> tuple[str, str, dict[str, Any]]:
        runs = self.lane_runs("fix_build")
        assert len(runs) == 1, runs
        return runs[0]

    def spec(self) -> FixSpecRow:
        assert self.spec_id is not None
        row = self.fixes.get(self.spec_id)
        assert row is not None
        return row

    def outbox_rows(self) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM outbox WHERE stage != ? ORDER BY id", (EVIDENCE,)
        ).fetchall()

    def job_row(self, stage: str) -> sqlite3.Row:
        row = self.conn.execute(
            "SELECT state, attempts, not_before, last_error FROM jobs WHERE stage=?", (stage,)
        ).fetchone()
        assert row is not None, stage
        return row

    def proposal(self, row: sqlite3.Row) -> ActionProposal:
        return ActionProposal.model_validate_json(row["payload_json"])
