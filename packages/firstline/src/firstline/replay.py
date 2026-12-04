"""Deterministic replay of fixture tickets through the full pipeline (Phase 0 exit test).

The report holds routes, priorities and write outcomes only: never ticket text. As a final
guard, the report and table are checked against every value the redactor would remove from
the fixtures; if one appears, `ReplayLeakError` is raised and nothing is emitted.
"""

from __future__ import annotations

import json
import os
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

import yaml

from firstline.agents.fake import FakeCodeAgent
from firstline.agents.local.agent import LocalAgent
from firstline.app import build_app
from firstline.config import FirstlineConfig
from firstline.connectors.base import SOURCES_WITHOUT_INTERNAL_NOTES
from firstline.connectors.code.catalog import REPOS_FILE, RepoCatalog
from firstline.connectors.code.fake import FakeCodeReader, FakeRepo
from firstline.connectors.container_fake import FakeTestRunner
from firstline.connectors.fake import FAKE_BOT_ID, FakeNotifier, FakeTicketSource
from firstline.llm.fake import FakeProvider
from firstline.llm.pricing import Pricing
from firstline.ports.agent import CodeAgent
from firstline.ports.tests import TestRun
from firstline.safety.redact import RedactionError, Redactor
from firstline.store import open_db

NONE = "-"
# Per-regex routing-rule timeout for replay. Live runs use 50 ms and treat a timeout as "no
# match"; replay is offline and meant to be deterministic, so a busy machine must not change
# its verdicts.
REPLAY_MATCH_TIMEOUT_S = 5.0


class ReplayLeakError(Exception):
    """The replay output would contain an unredacted fixture value."""


@dataclass
class ReplayResult:
    report: dict[str, Any]
    table: str
    sources: dict[str, FakeTicketSource]
    notifier: FakeNotifier
    # (tool, path, message) for every scripted build edit a tool refused. Only the scripted
    # agent (FakeCodeAgent, the fix replay) fills it: empty under LocalAgent.
    fix_tool_errors: list[tuple[str, str, str]] = field(default_factory=lambda: [])

    @property
    def source(self) -> FakeTicketSource:
        if len(self.sources) != 1:
            raise ValueError(f"replay used {len(self.sources)} sources: use .sources")
        return next(iter(self.sources.values()))

    @property
    def ok(self) -> bool:
        return not self.report["summary"]["mismatched"]


FIXTURE_REPOS_DIR = "repos"


def fixture_code_reader(pack: Path, *, redaction_secret: bytes) -> FakeCodeReader | None:
    """The code reader replay uses: the pack's catalog over files on disk, not git mirrors.

    Each catalog repo's files are read from `<pack>/../repos/<name>/` (the fixture layout); a
    symlink there stays a symlink (the reader refuses it). A repo without that directory is
    "not synced", as a missing mirror would be. None when the pack has no repos.yaml.
    """
    path = Path(pack) / REPOS_FILE
    if not path.is_file():
        return None
    catalog = RepoCatalog.load(path)
    repos: list[FakeRepo] = []
    for spec in catalog.repos:
        root = Path(pack).parent / FIXTURE_REPOS_DIR / spec.name
        files: dict[str, bytes | str] = {}
        links: dict[str, str] = {}
        if root.is_dir():
            for item in sorted(root.rglob("*")):
                rel = item.relative_to(root).as_posix()
                if item.is_symlink():
                    links[rel] = os.readlink(item)
                elif item.is_file():
                    files[rel] = item.read_bytes()
        repos.append(FakeRepo(spec=spec, files=files, symlinks=links, synced=root.is_dir()))
    return FakeCodeReader(repos, redaction_secret=redaction_secret)


REPLAY_APPROVER = "replay"


def fixture_test_runner(script: Path) -> FakeTestRunner:
    """The scripted test runner: the script's `fix_tests:` (repo -> runs, in order)."""
    data: Any = yaml.safe_load(Path(script).read_text(encoding="utf-8")) or {}
    raw: Any = cast(dict[str, Any], data).get("fix_tests") if isinstance(data, dict) else None
    section = cast(dict[str, Any], raw) if isinstance(raw, dict) else {}
    return FakeTestRunner(
        {
            str(repo): [TestRun(**cast(dict[str, Any], run)) for run in cast(list[Any], runs)]
            for repo, runs in section.items()
        }
    )


def replay_agent(cfg: FirstlineConfig, script: Path) -> CodeAgent:
    """The agent replay injects for the agent lanes: an explicit choice, never the default's.

    Only a config file that itself sets `code_agent.backend: local` runs Firstline's own loop
    (`LocalAgent` over the script's `agent_turns:`); every other config keeps the scripted
    `FakeCodeAgent`, so the four older replays do not change when the default backend does.
    """
    if "code_agent" in cfg.model_fields_set and cfg.code_agent.backend == "local":
        return LocalAgent(FakeProvider.from_yaml(script), Pricing.load(cfg.llm.pricing))
    return FakeCodeAgent.from_yaml(script)


def run_replay(
    cfg: FirstlineConfig,
    fixtures: Path,
    script: Path,
    *,
    db_path: Path,
    redaction_secret: bytes,
) -> ReplayResult:
    """Run every fixture ticket to idle against a fresh SQLite file at `db_path`.

    With `lanes.investigate.enabled`, the investigate stage runs a scripted agent (the script's
    `investigate:` section) over `fixture_code_reader`: the pack's catalog, with each repo's
    files read from the fixture directory next to the pack. No git, no network. The agent is
    chosen by `replay_agent`: scripted results, or Firstline's own loop over scripted turns.
    """
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if db_path.exists():
        raise FileExistsError(f"replay needs a fresh database, {db_path} exists")
    sources = FakeTicketSource.load_sources(fixtures)
    notifier = FakeNotifier()
    owner = {k: src for src in sources.values() for k in (*src.expected, *_all_keys(src))}
    keys = sorted(owner, key=_key_order)
    cases = [owner[k].get_case(k) for k in keys]
    investigate = cfg.lanes.investigate.enabled
    fix = cfg.lanes.fix.enabled
    agent = replay_agent(cfg, script) if investigate or fix else None
    app = build_app(
        cfg.model_copy(update={"store_path": db_path}),
        provider=FakeProvider.from_yaml(script),
        sources={
            name: (src, None if name in SOURCES_WITHOUT_INTERNAL_NOTES else src)
            for name, src in sources.items()
        },
        notifier=notifier,
        corpus=cases,
        extra_bot_ids=frozenset({FAKE_BOT_ID}),
        redaction_secret=redaction_secret,
        backfill=True,  # fixtures are historical: replay is the offline backfill path
        rule_timeout_s=REPLAY_MATCH_TIMEOUT_S,
        code_agent=agent if investigate else None,
        code_reader=(
            fixture_code_reader(cfg.context_pack, redaction_secret=redaction_secret)
            if investigate
            else None
        ),
        # Fix lane: the scripted agent (spec and build) and scripted test runs. No code host is
        # passed: it is built lazily on the first PR write, and `draft_pr: shadow` never gets there.
        fix_agent=agent if fix else None,
        test_runner=fixture_test_runner(script) if fix else None,
    )
    try:
        app.run_until_idle()
        if fix:
            # The replay approves every pending spec itself (audited as `replay`), then builds.
            if app.fixes is None:  # never skipped, unlike an assert under `python -O`
                raise RuntimeError("replay: the fix lane is on but the app has no fix store")
            for spec_id in _pending_specs(app.conn):
                app.fixes.approve(spec_id, REPLAY_APPROVER, app.queue, actor=REPLAY_APPROVER)
            app.run_until_idle()
    finally:
        app.close()

    report = _report(db_path, sources, notifier, keys, fix=fix)
    table = _table(report, investigate=investigate, fix=fix)
    _guard(json.dumps(report) + "\n" + table, cases, redaction_secret)
    return ReplayResult(
        report=report,
        table=table,
        sources=sources,
        notifier=notifier,
        fix_tool_errors=(
            list(agent.tool_errors) if fix and isinstance(agent, FakeCodeAgent) else []
        ),
    )


def _pending_specs(conn: Any) -> list[int]:
    return [
        int(r["id"])
        for r in conn.execute("SELECT id FROM fix_specs WHERE status='pending' ORDER BY id")
    ]


def _all_keys(source: FakeTicketSource) -> list[str]:
    return source.poll(datetime(1970, 1, 1, tzinfo=UTC))


def _key_order(key: str) -> tuple[str, int, str]:
    for sep in ("-", "#"):
        prefix, _, num = key.rpartition(sep)
        if num.isdigit():
            return (prefix, int(num), key)
    return (key, 0, key)


def _report(
    db_path: Path,
    sources: dict[str, FakeTicketSource],
    notifier: FakeNotifier,
    keys: list[str],
    *,
    fix: bool = False,
) -> dict[str, Any]:
    expected = {k: v for src in sources.values() for k, v in src.expected.items()}
    conn = open_db(db_path)
    try:
        tickets = [_ticket_row(conn, expected, key, fix=fix) for key in keys]
        outcomes = Counter(str(r["outcome"]) for r in conn.execute("SELECT outcome FROM outbox"))
        settled = conn.execute("SELECT actual_usd FROM ledger WHERE status='settled'").fetchall()
        open_res = conn.execute(
            "SELECT COUNT(*) AS n FROM ledger WHERE status='reserved'"
        ).fetchone()["n"]
    finally:
        conn.close()
    total = sum((Decimal(r["actual_usd"]) for r in settled), Decimal(0))
    mismatched = [t["key"] for t in tickets if not t["route_match"]]
    return {
        "tickets": tickets,
        "outbox": dict(sorted(outcomes.items())),
        "ledger": {
            "calls": len(settled),
            "settled_usd": str(total),
            "open_reservations": int(open_res),
        },
        "summary": {
            "tickets": len(tickets),
            "matched": len(tickets) - len(mismatched),
            "mismatched": mismatched,
            "notes_posted": sum(len(src.posted) for src in sources.values()),
            "messages_sent": len(notifier.sent),
        },
    }


def _ticket_row(
    conn: Any, all_expected: dict[str, dict[str, str]], key: str, *, fix: bool = False
) -> dict[str, Any]:
    expected = all_expected.get(key, {})
    verdict: dict[str, Any] = {}
    status = NONE
    row = conn.execute(
        "SELECT r.status, r.output_json FROM runs r JOIN jobs j ON j.id = r.job_id"
        " WHERE j.key=? AND r.lane IN ('triage', 'engine') ORDER BY r.rowid DESC LIMIT 1",
        (key,),
    ).fetchone()
    if row is not None:
        status = str(row["status"])
        if row["output_json"]:
            verdict = json.loads(row["output_json"]).get("output") or {}

    def outcome(kind: str, stage: str = "triage") -> str:
        r = conn.execute(
            "SELECT outcome FROM outbox WHERE key=? AND kind=? AND stage=?"
            " ORDER BY id DESC LIMIT 1",
            (key, kind, stage),
        ).fetchone()
        return NONE if r is None else str(r["outcome"])

    exp_route = expected.get("route")
    route = verdict.get("route")
    exp_prio = expected.get("priority")
    prio = verdict.get("priority")
    result: dict[str, Any] = {
        "key": key,
        "expected_route": exp_route or NONE,
        "route": route or NONE,
        "route_match": exp_route is None or route == exp_route,
        "expected_priority": exp_prio.lower() if exp_prio else NONE,
        "priority": prio or NONE,
        "priority_match": exp_prio is None or (prio or "").lower() == exp_prio.lower(),
        "verdict_source": verdict.get("source") or NONE,
        "duplicate_of": verdict.get("duplicate_of") or NONE,
        "needs_review": bool(verdict.get("needs_review", False)),
        "run": status,
        "field_suggestion": outcome("field_suggestion"),
        "note": outcome("internal_note"),
        "slack": outcome("slack_message"),
        "investigation": outcome("investigation_note", "investigate"),
        "inv_slack": outcome("slack_message", "investigate"),
    }
    if fix:
        spec = conn.execute(
            "SELECT status FROM fix_specs WHERE key=? ORDER BY id DESC LIMIT 1", (key,)
        ).fetchone()
        build = conn.execute(
            "SELECT r.status FROM runs r JOIN jobs j ON j.id = r.job_id"
            " WHERE j.key=? AND r.lane='fix_build' ORDER BY r.rowid DESC LIMIT 1",
            (key,),
        ).fetchone()
        result["fix_spec"] = NONE if spec is None else str(spec["status"])
        result["fix_build"] = NONE if build is None else str(build["status"])
        result["fix_pr"] = outcome("draft_pr", "fix_build")
    return result


_COLUMNS = (
    ("key", "key"),
    ("expected", "expected_route"),
    ("route", "route"),
    ("ok", "route_match"),
    ("priority", "priority"),
    ("note", "note"),
    ("slack", "slack"),
)


_INVESTIGATE_COLUMNS = (("investigation", "investigation"), ("inv_slack", "inv_slack"))


_FIX_COLUMNS = (("spec", "fix_spec"), ("build", "fix_build"), ("pr", "fix_pr"))


def _table(report: dict[str, Any], *, investigate: bool = False, fix: bool = False) -> str:
    columns = _COLUMNS + _INVESTIGATE_COLUMNS if investigate else _COLUMNS
    if fix:
        columns = columns + _FIX_COLUMNS
    rows: list[list[str]] = [[h for h, _ in columns]]
    for t in report["tickets"]:
        rows.append(
            [("yes" if t[f] else "NO") if f == "route_match" else str(t[f]) for _, f in columns]
        )
    widths = [max(len(r[i]) for r in rows) for i in range(len(columns))]
    lines = ["  ".join(c.ljust(w) for c, w in zip(r, widths, strict=True)).rstrip() for r in rows]
    s, ledger = report["summary"], report["ledger"]
    lines.append("")
    lines.append(
        f"replay: {s['matched']}/{s['tickets']} routes matched; "
        f"{s['notes_posted']} notes posted, {s['messages_sent']} messages sent; "
        f"ledger ${ledger['settled_usd']} over {ledger['calls']} calls, "
        f"{ledger['open_reservations']} open reservations"
    )
    if s["mismatched"]:
        lines.append(f"route mismatches: {', '.join(s['mismatched'])}")
    return "\n".join(lines)


def _guard(text: str, cases: list[Any], secret: bytes) -> None:
    folded = text.casefold()
    for case in cases:
        redactor = Redactor(case.key, secret)
        try:
            redactor.redact_case(case)
        except RedactionError:
            pass  # still check whatever the redactor recorded before it refused
        for original in redactor.originals:
            if original and original.casefold() in folded:
                raise ReplayLeakError(f"replay output contains a redacted value from {case.key}")
