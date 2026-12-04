"""Shared test environment for the investigate stage (worker stages and InvestigateJob).

`InvEnv` wires the real Worker, TriageLane (scripted FakeProvider), Writeback and an
InvestigateJob over one in-memory database and one fake clock. A stub "assist" lane posts the
triage-stage internal note, so tests can check that triage outcomes survive investigate failures.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from firstline.actions.models import ActionProposal, Note, NoteSection
from firstline.actions.writeback import Writeback
from firstline.agents.fake import FakeCodeAgent
from firstline.autonomy import ActionKind, Mode
from firstline.case import Case, Comment, case_revision
from firstline.config import BudgetConfig, InvestigateConfig
from firstline.connectors.base import SOURCES_WITHOUT_INTERNAL_NOTES
from firstline.connectors.fake import FAKE_BOT_ID, FakeNotifier, FakeTicketSource
from firstline.engine.investigate_job import InvestigateJob
from firstline.engine.worker import Worker
from firstline.lanes.base import ContextPack, LaneContext, LaneResult
from firstline.lanes.investigate import RepoEntry, RepoMatch
from firstline.lanes.rules import RuleSet
from firstline.lanes.triage import TriageLane, TriageModelOutput
from firstline.llm.fake import FakeProvider
from firstline.llm.gateway import LLMGateway
from firstline.llm.ledger import Ledger
from firstline.llm.pricing import Pricing
from firstline.llm.types import LLMRequest, LLMResponse, Usage
from firstline.ports.agent import (
    AgentResult,
    BuildRequest,
    BuildResult,
    CodeAgent,
    Evidence,
    Finding,
    InvestigationRequest,
    ModelSpend,
    SpecRequest,
    SpecResult,
    ToolError,
)
from firstline.ports.code import InvalidRequestError, RepoUnavailableError, SnapshotInfo
from firstline.store import Job, JobQueue, RunStore, SettingsStore, open_db
from firstline.store.db import iso
from firstline.tools.similar import SimilarIndex

BOTS = frozenset({FAKE_BOT_ID})
T0 = datetime(2026, 1, 1, 12, tzinfo=UTC)
KEY = "SUP-1"
EMAIL = "jane.doe@acme.example"
MODEL = "claude-opus-5-5"
REPO = "acme-api"
SHA = "0123456789abcdef0123456789abcdef01234567"
RETRY_PY = "".join(f"line {i} of the retry loop\n" for i in range(1, 41))
# claude-opus-5-5 at 4 / 20 USD per Mtok: 100k in + 10k out = 0.40 + 0.20.
SPEND_USD = Decimal("0.6")


class FakeClock:
    def __init__(self, now: datetime = T0) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


def seed_runs(
    conn: sqlite3.Connection, job_id: int, lane: str, runs: Sequence[tuple[str, dict[str, Any]]]
) -> None:
    """Store finished runs (status, output) of a job, oldest first, as earlier runs left them."""
    for status, output in runs:
        conn.execute(
            "INSERT INTO runs (run_id, job_id, lane, status, output_json, started_at, finished_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                f"seed{conn.execute('SELECT COUNT(*) FROM runs').fetchone()[0]:04d}",
                job_id,
                lane,
                status,
                json.dumps(output),
                iso(T0),
                iso(T0),
            ),
        )


class SeqRunStore(RunStore):
    """RunStore with sequential run ids, so these tests are deterministic.

    RunStore's random uuid4-hex run ids end up in each note's run marker, and about one marker in
    150 holds a Luhn-valid digit run that the scrub reports as `pii:CARD` (Writeback then refuses
    the note). That is existing behaviour, reported separately; it must not make tests flaky.
    """

    def __init__(self, conn: sqlite3.Connection, *, clock: Callable[[], datetime]) -> None:
        super().__init__(conn, clock=clock)
        self._db = conn
        self._now = clock
        self._n = 0

    def start(self, job: Job, lane: str) -> str:
        self._n += 1
        run_id = f"run-{self._n}"
        self._db.execute(
            "INSERT INTO runs (run_id, job_id, lane, status, started_at) VALUES (?, ?, ?, ?, ?)",
            (run_id, job.id, lane, "running", iso(self._now())),
        )
        return run_id


class CountingProvider:
    """FakeProvider that counts model calls."""

    name = "fake"

    def __init__(self, inner: FakeProvider) -> None:
        self.inner = inner
        self.calls = 0

    def count_tokens(self, req: LLMRequest) -> int:
        return self.inner.count_tokens(req)

    def complete(self, req: LLMRequest) -> LLMResponse:
        self.calls += 1
        return self.inner.complete(req)


def triage_response(route: str = "bug", priority: str = "p2") -> LLMResponse:
    out = TriageModelOutput.model_validate(
        {
            "route": route,
            "priority": priority,
            "labels": ["webhooks"],
            "confidence": 0.9,
            "rationale": "Retries fail after the deploy.",
        }
    )
    return LLMResponse(
        text=out.model_dump_json(),
        parsed=out,
        usage=Usage(100, 50),
        stop_reason="end_turn",
        model=MODEL,
    )


class NoteOut(BaseModel):
    note: str


class NoteLane:
    """Stands in for the assist lane: one internal note per triage-stage job."""

    name = "assist"

    def applies(self, case: Case, prior: dict[str, BaseModel]) -> bool:
        return True

    def run(self, ctx: LaneContext) -> LaneResult:
        note = Note(
            run_id=ctx.run_id,
            title="Firstline: support assist",
            sections=[NoteSection(heading="Next steps", lines=["Check the retry settings."])],
        )
        proposal = ActionProposal(
            kind=ActionKind.INTERNAL_NOTE,
            run_id=ctx.run_id,
            source="",
            key="",
            revision="",
            note=note,
        )
        return LaneResult(NoteOut(note="drafted"), [proposal])


class FakeExporter:
    """A `SnapshotExporter` that writes a tiny snapshot under the run root, as the code reader
    does: `<root>/<repo>/`, refused when that directory already exists."""

    def __init__(
        self,
        files: dict[str, str] | None = None,
        fail: Exception | None = None,
        read_only: bool = False,
        unavailable: Sequence[str] = (),
        fail_once: Exception | None = None,
        after_export: Callable[[str], None] | None = None,
    ) -> None:
        self.files = files if files is not None else {"webhooks/retry.py": RETRY_PY}
        self.fail = fail
        self.fail_once = fail_once
        self.after_export = after_export  # called with the repo name once it is written
        self.read_only = read_only
        self.unavailable = set(unavailable)
        self.roots: list[Path] = []

    def export_snapshot(
        self,
        repo: str,
        root: Path,
        *,
        ref: str | None = None,
        max_total_bytes: int = 256 * 1024 * 1024,
    ) -> SnapshotInfo:
        self.roots.append(root)
        if self.fail is not None:
            raise self.fail
        if self.fail_once is not None:
            exc, self.fail_once = self.fail_once, None
            raise exc
        if repo in self.unavailable:
            raise RepoUnavailableError(
                f"repo {repo!r} is not synced yet; run `firstline code sync`"
            )
        repo_dir = root / repo
        if repo_dir.exists():
            raise InvalidRequestError(f"snapshot directory for repo {repo!r} already exists")
        total = 0
        for rel, text in self.files.items():
            path = repo_dir / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
            total += len(text.encode("utf-8"))
        if self.read_only:  # as the real exporter leaves it: files 0444, directories 0555
            for path in sorted(repo_dir.rglob("*"), reverse=True):
                path.chmod(0o555 if path.is_dir() else 0o444)
            repo_dir.chmod(0o555)
        if self.after_export is not None:
            self.after_export(repo)
        return SnapshotInfo(
            repo=repo,
            commit=SHA,
            repo_dir=repo_dir,
            files=tuple(sorted(self.files)),
            file_count=len(self.files),
            total_bytes=total,
            skipped=(),
            skipped_total=0,
            truncated=False,
            truncated_reason=None,
        )


class FakeTools:
    def __init__(self, refuse: bool = False) -> None:
        self.calls: list[tuple[str, str]] = []
        self.refuse = refuse  # every logs and changes call fails as a real port might

    def summarize_logs(self, query_name: str, args: dict[str, str], window_hours: int) -> str:
        self.calls.append(("logs", query_name))
        if self.refuse:
            raise ToolError("logs unavailable (temporary)", retryable=True)
        return f"{query_name}: 12 timeouts in {window_hours}h"

    def recent_changes(
        self, repo: str, path: str | None, since_days: int
    ) -> list[tuple[str, str, str]]:
        self.calls.append(("changes", repo))
        if self.refuse:
            raise ToolError("repo not available (mirror not synced)")
        return [(SHA, "2026-01-01T00:00:00+00:00", "Tune retry backoff")]

    def kb_search(self, query: str) -> str:
        return "no hits"

    def similar_tickets(self) -> str:
        return "none"


class CallbackAgent:
    """A CodeAgent whose behaviour is a test function (it may call tools or the checkpoint)."""

    backend = "fake"
    provider: str | None = None

    def __init__(self, fn: Callable[[InvestigationRequest], AgentResult]) -> None:
        self.fn = fn
        self.requests: list[InvestigationRequest] = []

    def investigate(self, req: InvestigationRequest) -> AgentResult:
        self.requests.append(req)
        return self.fn(req)

    def draft_spec(self, req: SpecRequest) -> SpecResult:
        raise AssertionError("the investigate stage never drafts a spec")

    def build_fix(self, req: BuildRequest) -> BuildResult:
        raise AssertionError("the investigate stage never builds")


def finding(**over: Any) -> Finding:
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
    return Finding.model_validate(data)


def spend(input_tokens: int = 100_000, output_tokens: int = 10_000) -> list[ModelSpend]:
    return [ModelSpend(model=MODEL, input_tokens=input_tokens, output_tokens=output_tokens)]


def completed(**over: Any) -> AgentResult:
    data: dict[str, Any] = {
        "finding": finding(),
        "terminal": "completed",
        "sdk_cost_usd": Decimal("0.58"),
        "spend": spend(),
        "turns": 6,
    }
    data.update(over)
    return AgentResult.model_validate(data)


def make_case(
    key: str = KEY,
    title: str = "Webhook retries <fail> after deploy",
    comments: Sequence[Comment] = (),
    source: str = "fake",
) -> Case:
    return Case(
        source=source,
        key=key,
        title=title,
        body=f"Deliveries time out. Contact {EMAIL} for details.",
        status="open",
        fields={"component": "webhooks"},
        comments=list(comments),
        updated=T0,
    )


def default_repos() -> list[RepoEntry]:
    return [RepoEntry(name=REPO, match=RepoMatch(routes=["bug"]))]


class InvEnv:
    def __init__(
        self,
        tmp_path: Path,
        *,
        route: str = "bug",
        agent: CodeAgent | None = None,
        cfg: InvestigateConfig | None = None,
        budget: BudgetConfig | None = None,
        autonomy: Mode = Mode.AUTO,
        exporter: FakeExporter | None = None,
        repos: list[RepoEntry] | None = None,
        keys: Sequence[str] = (KEY,),
        with_investigate: bool = True,
        tools: FakeTools | None = None,
        config_kill_switch: bool = False,
        comments: Sequence[Comment] = (),
        source_name: str = "fake",
        slack: bool = True,
    ) -> None:
        """`source_name` "github" stands in for a source without internal notes (no note
        writer); `slack=False` wires no notifier and no channel."""
        self.source_name = source_name
        self.clock = FakeClock()
        self.conn: sqlite3.Connection = open_db(":memory:")
        self.queue = JobQueue(self.conn, clock=self.clock)
        self.runs = SeqRunStore(self.conn, clock=self.clock)
        self.ledger = Ledger(self.conn, budget or BudgetConfig(), clock=self.clock)
        self.settings = SettingsStore(self.conn, clock=self.clock)
        self.source = FakeTicketSource(
            [make_case(k, comments=comments, source=source_name) for k in keys],
            source=source_name,
        )
        self.provider = CountingProvider(
            FakeProvider({("triage", k): triage_response(route) for k in keys})
        )
        self.notifier = FakeNotifier()
        self.cfg = cfg or InvestigateConfig(enabled=True)
        self.agent: CodeAgent = agent if agent is not None else FakeCodeAgent({})
        self.exporter = exporter or FakeExporter()
        self.tools = tools or FakeTools()
        self.tool_cases: list[Case] = []

        def tools_factory(case: Case, redactor: Any) -> FakeTools:
            self.tool_cases.append(case)
            return self.tools

        pricing = Pricing.load()
        self.investigate = InvestigateJob(
            queue=self.queue,
            runs=self.runs,
            ledger=self.ledger,
            pricing=pricing,
            agent=self.agent,
            exporter=self.exporter,
            tools_factory=tools_factory,
            repos=repos if repos is not None else default_repos(),
            cfg=self.cfg,
            settings_conn=self.conn,
            clock=self.clock,
            log_query_names=["api-errors"],
            config_kill_switch=config_kill_switch,
            bot_account_ids=BOTS,
            slack_configured=slack,
        )
        lanes = [TriageLane(RuleSet(), SimilarIndex([]), model=MODEL, effort="low"), NoteLane()]
        self.worker = Worker(
            queue=self.queue,
            runs=self.runs,
            readers={source_name: self.source},
            lanes=lanes,
            writeback=None,
            gateway=LLMGateway(self.provider, self.ledger, pricing),
            pack=ContextPack(tmp_path),
            redactor_secret=b"s3cret",
            worker_id="w1",
            bot_account_ids=BOTS,
            ledger=self.ledger,
            conn=self.conn,
            allowed_hosts=frozenset({"example.com"}),
            investigate=self.investigate if with_investigate else None,
            **self._worker_extra(),
        )
        self.wb = Writeback(
            self.conn,
            settings=self.settings,
            queue=self.queue,
            autonomy=self._autonomy(autonomy),
            readers={source_name: self.source},
            note_writers={}
            if source_name in SOURCES_WITHOUT_INTERNAL_NOTES
            else {source_name: self.source},
            notifier=self.notifier if slack else None,
            slack_channel="#eng" if slack else None,
            bot_account_ids=BOTS,
            originals=self.worker.originals,
            allowed_hosts=frozenset({"example.com"}),
            clock=self.clock,
            config_kill_switch=config_kill_switch,
            **self._writeback_extra(),
        )
        self.worker.writeback = self.wb
        for k in keys:
            self.queue.enqueue(source_name, k, self.revision(k))

    # -- hooks for a subclass that wires more stages ---------------------------------------

    def _autonomy(self, mode: Mode) -> dict[ActionKind, Mode]:
        return {k: mode for k in ActionKind}

    def _worker_extra(self) -> dict[str, Any]:
        """More Worker arguments; called once the shared parts (conn, queue, runs, ledger,
        source, tools) exist."""
        return {}

    def _writeback_extra(self) -> dict[str, Any]:
        """More Writeback arguments; called after `_worker_extra`."""
        return {}

    # -- helpers -----------------------------------------------------------------------

    def revision(self, key: str = KEY) -> str:
        return case_revision(self.source.get_case(key), bot_account_ids=BOTS)

    def drain(self) -> int:
        n = 0
        while self.worker.run_once():
            n += 1
        return n

    def jobs(self, stage: str | None = None) -> list[sqlite3.Row]:
        sql = "SELECT id, key, stage, state, attempts, lease_expires_at FROM jobs"
        if stage is None:
            return self.conn.execute(sql + " ORDER BY id").fetchall()
        return self.conn.execute(sql + " WHERE stage=? ORDER BY id", (stage,)).fetchall()

    def runs_of(self, lane: str) -> list[tuple[str, str, dict[str, Any]]]:
        rows = self.conn.execute(
            "SELECT run_id, status, output_json FROM runs WHERE lane=? ORDER BY rowid", (lane,)
        ).fetchall()
        return [
            (r["run_id"], r["status"], json.loads(r["output_json"] or "null") or {}) for r in rows
        ]

    def inv_run(self) -> tuple[str, str, dict[str, Any]]:
        runs = self.runs_of("investigate")
        assert len(runs) == 1, runs
        return runs[0]

    def ledger_rows(self, run_id: str) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT status, est_usd, actual_usd FROM ledger WHERE run_id=? ORDER BY id", (run_id,)
        ).fetchall()

    def audit(self, event: str) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT detail_json FROM audit WHERE event=? ORDER BY id", (event,)
        ).fetchall()
        return [json.loads(r["detail_json"]) for r in rows]

    def outbox(self, stage: str | None = None) -> list[sqlite3.Row]:
        sql = "SELECT kind, stage, outcome, run_id FROM outbox"
        if stage is None:
            return self.conn.execute(sql + " ORDER BY id").fetchall()
        return self.conn.execute(sql + " WHERE stage=? ORDER BY id", (stage,)).fetchall()

    def investigation_notes(self) -> list[Note]:
        return [n for _, n in self.source.posted if n.title.startswith("Firstline investigation")]
