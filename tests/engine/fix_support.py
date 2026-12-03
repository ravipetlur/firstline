"""Shared test environment for the fix stages.

`FixEnv` wires a `FixSpecJob` over one in-memory database and one fake clock: a fake ticket
source, a `FakeCodeReader` holding one fix repo (it is both the snapshot exporter and the real
code reader), Writeback with a fake Slack notifier, and hooks that stand in for the worker's.
`seed` stores what the earlier stages leave behind for a ticket (a triage verdict and a checked
finding, both from DONE runs) and queues its `fix_spec` job.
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
from firstline.agents.fake import FakeCodeAgent
from firstline.autonomy import ActionKind, Mode
from firstline.case import Case, Comment, case_revision
from firstline.config import BudgetConfig, FixConfig
from firstline.connectors.code.catalog import FixRepoSpec, RepoSpec
from firstline.connectors.code.fake import FakeCodeReader, FakeRepo
from firstline.connectors.fake import FAKE_BOT_ID, FakeNotifier, FakeTicketSource
from firstline.engine.fix_spec_job import FixSpecJob
from firstline.engine.investigate_job import StageHooks
from firstline.lanes.investigate import CheckedFinding
from firstline.llm.ledger import Ledger
from firstline.llm.pricing import Pricing
from firstline.ports.agent import (
    BuildRequest,
    BuildResult,
    Evidence,
    FixAgent,
    FixSpec,
    PlannedChange,
    SpecRequest,
    SpecResult,
)
from firstline.safety.redact import Redactor
from firstline.safety.scrub import scrub
from firstline.store import Job, JobQueue, SettingsStore, open_db
from firstline.store.db import iso
from firstline.store.fixes import FixSpecRow, FixStore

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


def fix_repo(name: str = REPO, *, fix: bool = True) -> RepoSpec:
    return RepoSpec(
        name=name,
        url=f"file:///fake/{name}.git",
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
    """A FixAgent whose spec run is a test function (it may call tools or the checkpoint)."""

    def __init__(self, fn: Callable[[SpecRequest], SpecResult]) -> None:
        self.fn = fn
        self.spec_requests: list[SpecRequest] = []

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
        agent: FixAgent | None = None,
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
        self.agent: FixAgent = agent if agent is not None else self.fake_agent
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
        return self.conn.execute("SELECT kind, stage, outcome FROM outbox ORDER BY id").fetchall()
