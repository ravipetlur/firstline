"""The worker records a redacted, leak-checked case snapshot per (source, key, revision)."""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel

from firstline.actions.writeback import Writeback
from firstline.app import resolve_paths
from firstline.autonomy import ActionKind, Mode
from firstline.case import Case, case_revision
from firstline.config import BudgetConfig, load_config
from firstline.connectors.fake import FAKE_BOT_ID, FakeTicketSource
from firstline.engine.worker import Worker
from firstline.lanes.base import ContextPack, LaneContext, LaneResult
from firstline.llm.fake import FakeProvider
from firstline.llm.gateway import LLMGateway
from firstline.llm.ledger import Ledger
from firstline.llm.pricing import Pricing
from firstline.replay import run_replay
from firstline.safety.scrub import scrub as real_scrub
from firstline.store import JobQueue, RunStore, SettingsStore, open_db

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "evals" / "fixtures" / "tickets"
SCRIPT = ROOT / "evals" / "fixtures" / "fake_responses.yaml"
EXAMPLE = ROOT / "firstline.example.yaml"

BOTS = frozenset({FAKE_BOT_ID})
KEY = "SNAP-1"
EMAIL = "jane@acme.example"
PHONE = "+1 415 555 0134"
T0 = datetime(2026, 1, 1, tzinfo=UTC)

_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_KEY = re.compile(r"(?:sk-|ghp_|github_pat_|xox[bp]-|AKIA)[\w-]+")
_PHONE = re.compile(r"\+\d[\d ()-]{6,}\d|\(?\d{3}\)?[ .-]\d{3}[ .-]\d{4}")


def sensitive_values() -> set[str]:
    text = "\n".join(p.read_text() for p in sorted(FIXTURES.glob("*.json")))
    return set(_EMAIL.findall(text)) | set(_KEY.findall(text)) | set(_PHONE.findall(text))


class Out(BaseModel):
    ok: bool = True


class OneLane:
    name = "a"

    def applies(self, case: Case, prior: dict[str, BaseModel]) -> bool:
        return True

    def run(self, ctx: LaneContext) -> LaneResult:
        return LaneResult(Out(), [])


class Env:
    def __init__(self, tmp_path: Path, *, title: str, body: str) -> None:
        self.conn: sqlite3.Connection = open_db(":memory:")
        self.queue = JobQueue(self.conn)
        self.source = FakeTicketSource(
            [Case(source="fake", key=KEY, title=title, body=body, status="open", updated=T0)]
        )
        self.revision = case_revision(self.source.get_case(KEY), bot_account_ids=BOTS)
        self.queue.enqueue("fake", KEY, self.revision)
        ledger = Ledger(self.conn, BudgetConfig())
        self.worker = Worker(
            queue=self.queue,
            runs=RunStore(self.conn),
            readers={"fake": self.source},
            lanes=[OneLane()],
            writeback=None,
            gateway=LLMGateway(FakeProvider({}), ledger, Pricing.load()),
            pack=ContextPack(tmp_path),
            redactor_secret=b"s3cret",
            worker_id="w1",
            bot_account_ids=BOTS,
            ledger=ledger,
            conn=self.conn,
            allowed_hosts=frozenset({"example.com"}),
        )
        self.worker.writeback = Writeback(
            self.conn,
            settings=SettingsStore(self.conn),
            queue=self.queue,
            autonomy={k: Mode.SHADOW for k in ActionKind},
            readers={"fake": self.source},
            note_writers={"fake": self.source},
            notifier=None,
            slack_channel=None,
            bot_account_ids=BOTS,
            originals=self.worker.originals,
            allowed_hosts=frozenset({"example.com"}),
        )

    def snapshots(self) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM case_snapshots").fetchall()


def test_snapshot_is_redacted(tmp_path: Path) -> None:
    env = Env(tmp_path, title="Printer jammed", body=f"Mail {EMAIL} or call {PHONE} please")
    env.worker.run_once()
    (row,) = env.snapshots()
    assert (row["source"], row["key"], row["revision"]) == ("fake", KEY, env.revision)
    assert row["title"] == "Printer jammed"
    assert row["withheld"] is None
    assert EMAIL not in row["excerpt"]
    assert "555 0134" not in row["excerpt"]
    assert "<EMAIL_" in row["excerpt"]
    assert "<PHONE_" in row["excerpt"]


def test_snapshot_truncates(tmp_path: Path) -> None:
    env = Env(tmp_path, title="t" * 500, body="b" * 5000)
    env.worker.run_once()
    (row,) = env.snapshots()
    assert len(row["title"]) == 200
    assert len(row["excerpt"]) == 600


def test_snapshot_withheld_on_leak(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = Env(tmp_path, title="Printer", body="plain body")

    class Result:
        ok = False
        violations = ["leak:EMAIL"]

    def fake_scrub(text: str, **kw: Any) -> Any:
        return Result() if text.startswith("Printer\n") else real_scrub(text, **kw)

    monkeypatch.setattr("firstline.engine.worker.scrub", fake_scrub)
    env.worker.run_once()
    (row,) = env.snapshots()
    assert (row["title"], row["excerpt"], row["withheld"]) == ("", "", "scrub")


def test_value_straddling_the_cut_is_still_caught(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The scrub runs on the whole redacted text, then the snapshot is cut."""
    secret = "SENSITIVE-VALUE"
    env = Env(tmp_path, title="Printer", body="x" * 595 + secret + " tail")

    class Result:
        ok = False
        violations = ["leak:EMAIL"]

    def fake_scrub(text: str, **kw: Any) -> Any:
        return Result() if secret in text else real_scrub(text, **kw)

    monkeypatch.setattr("firstline.engine.worker.scrub", fake_scrub)
    env.worker.run_once()
    (row,) = env.snapshots()
    assert (row["title"], row["excerpt"], row["withheld"]) == ("", "", "scrub")


def test_snapshot_failure_does_not_fail_job(tmp_path: Path) -> None:
    env = Env(tmp_path, title="Printer", body="plain body")
    env.conn.execute("DROP TABLE case_snapshots")
    env.worker.run_once()
    assert env.conn.execute("SELECT state FROM jobs").fetchone()["state"] == "done"
    assert [r["status"] for r in env.conn.execute("SELECT status FROM runs")] == ["done"]


def test_replay_db_has_a_snapshot_per_job(tmp_path: Path) -> None:
    cfg = resolve_paths(load_config(EXAMPLE), EXAMPLE.parent)
    cfg = cfg.model_copy(update={"context_pack": ROOT / "context-packs" / "example-saas"})
    db = tmp_path / "r.db"
    run_replay(cfg, FIXTURES, SCRIPT, db_path=db, redaction_secret=b"replay-test-secret")
    conn = open_db(db)
    try:
        jobs = conn.execute("SELECT source, key, revision FROM jobs").fetchall()
        snaps = {
            (r["source"], r["key"], r["revision"]): r
            for r in conn.execute("SELECT * FROM case_snapshots")
        }
    finally:
        conn.close()
    assert jobs
    for j in jobs:
        assert (j["source"], j["key"], j["revision"]) in snaps
    blob = json.dumps([dict(r) for r in snaps.values()])
    for value in sensitive_values():
        assert value not in blob
