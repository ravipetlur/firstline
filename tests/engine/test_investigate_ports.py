"""The investigate tools over the real ports: code reader (recent changes, snapshots) and logs.

Every tool failure is a `ToolError` with a fixed message (or one built from config values):
nothing the model passed in is echoed back, and nothing raises past the agent adapter.
"""

from __future__ import annotations

import json
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml
from contract.code_repo import REPO as GIT_REPO
from contract.code_repo import build_git_repo, final_files
from investigate_support import CallbackAgent, completed, finding, triage_response

from firstline.app import build_app, repo_entries, resolve_paths
from firstline.case import Case, case_revision
from firstline.config import LogsConfig, load_config
from firstline.connectors.code.admin import open_code_reader, sync_repos
from firstline.connectors.code.catalog import RepoCatalog, RepoSpec
from firstline.connectors.code.fake import FakeCodeReader, FakeRepo
from firstline.connectors.code.guarded import RawCommit
from firstline.connectors.fake import FAKE_BOT_ID, FakeTicketSource
from firstline.connectors.logs import FakeLogSource, LogRecord
from firstline.connectors.logs.base import LogsPermanentError, LogsRetryableError
from firstline.engine.investigate_job import LEASE_SECONDS, RecordingTools
from firstline.engine.investigate_tools import InvestigateTools, tools_factory
from firstline.lanes.investigate import validate_finding
from firstline.llm.fake import FakeProvider
from firstline.ports.agent import AgentResult, Evidence, InvestigationRequest, ToolError
from firstline.ports.code import RepoMatch
from firstline.safety.redact import Redactor
from firstline.tools.kb import MarkdownKB

ROOT = Path(__file__).resolve().parents[2]
EXAMPLE = ROOT / "firstline.example.yaml"
NOW = datetime(2026, 12, 1, 12, tzinfo=UTC)
ORG = "Acme Example"
TENANT = "acme"
REPO = "acme-api"
SHA_NEW = "a" * 40
SHA_OLD = "b" * 40


def _clock() -> datetime:
    return NOW


def logs_cfg() -> LogsConfig:
    return LogsConfig.model_validate(
        {
            "max_window_hours": 24,
            "tenants": {ORG: TENANT},
            "backends": {"main": {"type": "loki", "url": "http://logs.invalid"}},
            "queries": {
                "api_errors": {
                    "backend": "main",
                    "description": "API errors by status",
                    "template": '{app="api", status="${status}"}',
                    "params": {"status": {"type": "int", "minimum": 100, "maximum": 599}},
                },
                "tenant_lines": {
                    "backend": "main",
                    "description": "One tenant's lines",
                    "template": '{tenant="${tenant}"}',
                },
            },
        }
    )


def records() -> dict[str, list[LogRecord]]:
    lines = [
        LogRecord(NOW - timedelta(minutes=50), "timeout calling billing after 30s", "error"),
        LogRecord(NOW - timedelta(minutes=40), "timeout calling billing after 31s", "error"),
        LogRecord(NOW - timedelta(minutes=10), "retry scheduled for job 4411", "info"),
    ]
    return {"api_errors": lines, "tenant_lines": lines}


def make_case(reporter_org: str | None = ORG) -> Case:
    return Case(
        source="fake",
        key="SUP-1",
        title="Exports time out",
        body="Big exports fail with a 504.",
        status="open",
        reporter_org=reporter_org,
        updated=NOW,
    )


def code_reader(*, synced: bool = True) -> FakeCodeReader:
    spec = RepoSpec(name=REPO, url="https://git.example.com/acme/acme-api.git")
    commits = [
        RawCommit(SHA_NEW, NOW - timedelta(days=2), "Tune export timeout", ("export/job.py",)),
        RawCommit(SHA_OLD, NOW - timedelta(days=40), "Initial import", ("export/job.py",)),
    ]
    repo = FakeRepo(
        spec=spec,
        files={"export/job.py": "TIMEOUT = 30\n", ".env": "TOKEN=x\n"},
        commits=commits,
        synced=synced,
    )
    return FakeCodeReader([repo])


def make_tools(
    tmp_path: Path,
    *,
    logs: FakeLogSource | None = None,
    cfg: LogsConfig | None = None,
    code: FakeCodeReader | None = None,
    case: Case | None = None,
) -> InvestigateTools:
    factory = tools_factory(
        kb=MarkdownKB(tmp_path / "kb"),
        index=None,
        code=code,
        logs=logs,
        logs_cfg=cfg if logs is not None else None,
        clock=_clock,
    )
    tools = factory(case or make_case(), Redactor("SUP-1", b"k"))
    assert isinstance(tools, InvestigateTools)
    return tools


def fake_logs(**kw: Any) -> FakeLogSource:
    return FakeLogSource(records(), config=logs_cfg(), clock=_clock, **kw)


# -- logs --------------------------------------------------------------------------------


def test_tools_factory_rejects_unknown_query_name(tmp_path: Path) -> None:
    logs = fake_logs()
    tools = make_tools(tmp_path, logs=logs, cfg=logs_cfg())
    with pytest.raises(ToolError) as info:
        tools.summarize_logs("drop_tables_now", {}, 24)
    message = str(info.value)
    assert "drop_tables_now" not in message  # never echoes the model's input
    assert "api_errors" in message and "tenant_lines" in message  # names from config
    assert logs.calls == [] and logs.backend.fetches == 0


def test_tools_factory_tenant_from_case_not_args(tmp_path: Path) -> None:
    logs = fake_logs()
    tools = make_tools(tmp_path, logs=logs, cfg=logs_cfg())
    with pytest.raises(ToolError) as info:
        tools.summarize_logs("tenant_lines", {"tenant": "other-corp"}, 24)
    assert "other-corp" not in str(info.value)
    assert logs.calls == [] and logs.backend.fetches == 0

    out = tools.summarize_logs("tenant_lines", {}, 24)
    [query] = logs.calls
    assert query.tenant == TENANT  # config's mapping of the case's reporter_org
    assert "total: 3" in out

    # No reporter_org (or one the config does not map): a tenant-scoped query is refused.
    orphan = fake_logs()
    tools = make_tools(tmp_path, logs=orphan, cfg=logs_cfg(), case=make_case(None))
    with pytest.raises(ToolError, match="tenant"):
        tools.summarize_logs("tenant_lines", {}, 24)
    assert [q.tenant for q in orphan.calls] == [None]
    assert orphan.backend.fetches == 0


def test_summarize_logs_builds_query_field_by_field(tmp_path: Path) -> None:
    logs = fake_logs()
    tools = make_tools(tmp_path, logs=logs, cfg=logs_cfg())
    tools.summarize_logs("api_errors", {"status": "504"}, 6)
    [query] = logs.calls
    assert query.name == "api_errors"
    assert query.args == {"status": 504}  # coerced to the declared int type
    assert (query.start, query.end) == (NOW - timedelta(hours=6), NOW)
    assert query.errors_only is False
    assert query.tenant == TENANT


@pytest.mark.parametrize(("asked", "hours"), [(999, 24), (0, 1), (-5, 1), (3, 3)])
def test_summarize_logs_clamps_the_window(tmp_path: Path, asked: int, hours: int) -> None:
    logs = fake_logs()
    tools = make_tools(tmp_path, logs=logs, cfg=logs_cfg())
    tools.summarize_logs("api_errors", {"status": "504"}, asked)
    [query] = logs.calls
    assert query.end - query.start == timedelta(hours=hours)


def test_summarize_logs_renders_a_compact_summary(tmp_path: Path) -> None:
    tools = make_tools(tmp_path, logs=fake_logs(), cfg=logs_cfg())
    out = tools.summarize_logs("api_errors", {"status": "504"}, 2)
    assert out.splitlines()[0].startswith("log query api_errors")
    assert "total: 3" in out
    assert "truncated: no" in out
    assert "2x timeout calling billing after <NUM>s" in out  # masked template, with its count
    assert "30s" not in out and "4411" not in out  # raw values never appear
    assert "counts per" in out


def test_summarize_logs_bad_args_get_safe_messages(tmp_path: Path) -> None:
    logs = fake_logs()
    tools = make_tools(tmp_path, logs=logs, cfg=logs_cfg())
    # LogQueryError: its message names the query and arg, never the value.
    with pytest.raises(ToolError) as info:
        tools.summarize_logs("api_errors", {"status": "drop table"}, 24)
    assert "drop table" not in str(info.value) and "status" in str(info.value)
    # ValidationError (a malformed arg key): a fixed message, never pydantic's text.
    with pytest.raises(ToolError) as info:
        tools.summarize_logs("api_errors", {"Bad Key!": "x", "status": "500"}, 24)
    assert "Bad Key" not in str(info.value)
    assert "input_value" not in str(info.value)
    assert logs.backend.fetches == 0


@pytest.mark.parametrize(
    ("error", "retryable"),
    [
        (LogsRetryableError("upstream 503 from http://logs.invalid"), True),
        (LogsPermanentError("401"), False),
    ],
)
def test_summarize_logs_source_errors_degrade(
    tmp_path: Path, error: Exception, retryable: bool
) -> None:
    tools = make_tools(tmp_path, logs=fake_logs(error=error), cfg=logs_cfg())
    with pytest.raises(ToolError) as info:
        tools.summarize_logs("api_errors", {"status": "500"}, 24)
    assert str(info.value).startswith("logs unavailable")
    assert "logs.invalid" not in str(info.value) and "401" not in str(info.value)
    assert info.value.retryable is retryable


def test_summarize_logs_without_a_log_source(tmp_path: Path) -> None:
    tools = make_tools(tmp_path)
    with pytest.raises(ToolError, match="log source not configured"):
        tools.summarize_logs("api_errors", {}, 24)


def test_failed_queries_are_not_citable(tmp_path: Path) -> None:
    """Only a query that answered counts as called; a failure is noted with `retryable`."""
    logs = fake_logs(error=LogsRetryableError("boom"))
    tools = RecordingTools(make_tools(tmp_path, logs=logs, cfg=logs_cfg()), [REPO])
    with pytest.raises(ToolError):
        tools.summarize_logs("api_errors", {"status": "500"}, 24)
    with pytest.raises(ToolError):
        tools.summarize_logs("nope", {}, 24)
    assert tools.called_queries == set()
    assert [(e["tool"], e["retryable"]) for e in tools.errors] == [
        ("logs_summarize", True),
        ("logs_summarize", False),
    ]
    checked, dropped = validate_finding(
        finding(evidence=[Evidence(kind="log", ref="api_errors@24h", detail="spike")]),
        {},
        tools.called_queries,
        tools.shas,
    )
    assert checked.evidence == [] and dropped


# -- recent changes ------------------------------------------------------------------------


def test_recent_changes_over_the_code_reader(tmp_path: Path) -> None:
    tools = RecordingTools(make_tools(tmp_path, code=code_reader()), [REPO])
    rows = tools.recent_changes(REPO, None, 14)
    assert rows == [(SHA_NEW, "2026-11-29T12:00:00+00:00", "Tune export timeout")]
    assert tools.shas == {SHA_NEW}  # only what was returned is citable
    assert [r[0] for r in tools.recent_changes(REPO, "export/job.py", 90)] == [SHA_NEW, SHA_OLD]
    # since_days is clamped to at least one day
    assert tools.recent_changes(REPO, None, 0) == []


@pytest.mark.parametrize(
    ("repo", "path", "synced", "expected"),
    [
        ("evil-repo", None, True, "unknown repo; known: acme-api"),
        (REPO, ".env", True, "path not allowed"),
        (REPO, "../../etc/passwd", True, "path not allowed"),
        (REPO, None, False, "repo not available"),
    ],
)
def test_recent_changes_errors_are_safe_messages(
    tmp_path: Path, repo: str, path: str | None, synced: bool, expected: str
) -> None:
    # Bound to both names, so the port's own messages are what this checks.
    tools = RecordingTools(make_tools(tmp_path, code=code_reader(synced=synced)), [REPO, repo])
    with pytest.raises(ToolError) as info:
        tools.recent_changes(repo, path, 14)
    message = str(info.value)
    assert message.startswith(expected)
    assert "evil-repo" not in message and "passwd" not in message and ".env" not in message
    assert tools.shas == set()
    assert [e["tool"] for e in tools.errors] == ["recent_changes"]


def test_recent_changes_without_a_code_reader(tmp_path: Path) -> None:
    tools = make_tools(tmp_path)
    with pytest.raises(ToolError, match="no code repositories configured"):
        tools.recent_changes(REPO, None, 14)


# -- wiring ------------------------------------------------------------------------------


def test_repo_entries_keep_what_the_lane_needs() -> None:
    catalog = RepoCatalog.load(ROOT / "context-packs" / "example-saas" / "repos.yaml")
    [entry] = repo_entries(catalog)
    spec = catalog.get("web-app")
    assert entry.model_dump() == {
        "name": "web-app",
        "description": spec.description,
        "default_branch": "main",
        "match": spec.match.model_dump(),
    }


def _bug_case() -> Case:
    return Case(
        source="fake",
        key="SUP-1",
        title="Invoice totals are off by a cent",
        body="Totals look rounded wrong since the last release.",
        status="open",
        updated=NOW,
    )


def _wired_cfg(tmp_path: Path, repo_dir: Path) -> Any:
    pack = tmp_path / "pack"
    shutil.copytree(ROOT / "context-packs" / "example-saas", pack)
    (pack / "repos.yaml").write_text(
        yaml.safe_dump(
            {
                "repos": [
                    {
                        "name": GIT_REPO,
                        "url": repo_dir.as_uri(),
                        "exclude": ["vendor/**"],
                        "match": RepoMatch(routes=["bug"]).model_dump(),
                    }
                ]
            }
        )
    )
    cfg = resolve_paths(load_config(EXAMPLE), EXAMPLE.parent)
    lanes = cfg.lanes.model_copy(
        update={
            "assist": cfg.lanes.assist.model_copy(update={"enabled": False}),
            "investigate": cfg.lanes.investigate.model_copy(update={"enabled": True}),
        }
    )
    return cfg.model_copy(
        update={
            "store_path": tmp_path / "f.db",
            "notify": [],
            "context_pack": pack,
            "lanes": lanes,
        }
    )


def _run_wired(cfg: Any, agent: CallbackAgent) -> tuple[str, dict[str, Any]]:
    """Triage then investigate one bug ticket through `build_app`; the investigate run's
    status and stored output."""
    source = FakeTicketSource([_bug_case()])
    app = build_app(
        cfg,
        provider=FakeProvider({("triage", "SUP-1"): triage_response("bug")}),
        sources={"fake": (source, source)},
        extra_bot_ids=frozenset({FAKE_BOT_ID}),
        redaction_secret=b"k",
        code_agent=agent,
    )
    try:
        revision = case_revision(source.get_case("SUP-1"), bot_account_ids=app.bot_account_ids)
        app.queue.enqueue("fake", "SUP-1", revision)
        app.drain()
        row = app.conn.execute(
            "SELECT status, output_json FROM runs WHERE lane='investigate'"
        ).fetchone()
    finally:
        app.close()
    return str(row["status"]), json.loads(row["output_json"])


def test_snapshot_from_localgit_line_preserving(tmp_path: Path) -> None:
    """A real git repo, mirrored and exported through the app wiring: a cited line number in the
    snapshot holds the same line as the source, and denied files are never written."""
    repo_dir = build_git_repo(tmp_path / "src-repo")
    cfg = _wired_cfg(tmp_path, repo_dir)
    [synced] = sync_repos(cfg)
    assert synced.ok, synced.error
    source = final_files()
    invoice = source["src/billing/invoice.py"].decode().splitlines()
    settings = source["config/settings.py"].decode().splitlines()
    seen: dict[str, Any] = {}

    def look(req: InvestigationRequest) -> AgentResult:
        snap = req.snapshot_root / GIT_REPO
        seen["repos"] = list(req.repos)
        seen["invoice"] = (snap / "src/billing/invoice.py").read_text().splitlines()
        seen["settings"] = (snap / "config/settings.py").read_text().splitlines()
        seen["env"] = (snap / ".env").exists()
        seen["pem"] = (snap / "deploy" / "server.pem").exists()
        seen["link"] = (snap / "src" / "link_to_env").exists()
        seen["binary"] = (snap / "assets" / "logo.png").exists()
        evidence = [
            Evidence(
                kind="code",
                ref=f"{GIT_REPO}:src/billing/invoice.py:L8-L9",
                detail="The total is computed from line cents.",
            )
        ]
        return completed(finding=finding(evidence=evidence))

    status, out = _run_wired(cfg, CallbackAgent(look))
    assert status == "done", out
    assert seen["repos"] == [GIT_REPO]
    # line-preserving: same line count, and the cited lines are the source's lines
    assert len(seen["invoice"]) == len(invoice)
    assert seen["invoice"][7:9] == invoice[7:9]
    assert len(seen["settings"]) == len(settings)
    assert "AKIAFAKEFAKEFAKE0000" not in "\n".join(seen["settings"])
    assert seen["settings"][0] == settings[0]  # untouched lines stay as they are
    # never written: denied paths, symlinks (this one points at .env) and binaries
    assert not any(seen[k] for k in ("env", "pem", "link", "binary"))
    [snapshot] = out["snapshots"]
    assert snapshot["repo"] == GIT_REPO and len(snapshot["commit"]) == 40
    assert set(snapshot) == {
        "repo",
        "commit",
        "file_count",
        "skipped_total",
        "truncated",
        "truncated_reason",
    }
    assert snapshot["skipped_total"] > 0  # .env, keys, binaries ... left out
    kept = out["agent"]["output"]["finding"]["evidence"]
    assert [e["ref"] for e in kept] == [f"{GIT_REPO}:src/billing/invoice.py:L8-L9"]


def test_app_wires_log_queries_and_tools(tmp_path: Path) -> None:
    """Without repos.yaml the run goes logs-only; the configured query names reach the request,
    and the tools answer from config without the model naming the tenant or a backend."""
    cfg = _wired_cfg(tmp_path, tmp_path / "unused")
    (cfg.context_pack / "repos.yaml").unlink()
    cfg = cfg.model_copy(update={"logs": logs_cfg()})
    seen: dict[str, Any] = {}

    def look(req: InvestigationRequest) -> AgentResult:
        seen["log_queries"] = list(req.log_queries)
        seen["repos"] = list(req.repos)
        for call in (
            lambda: req.tools.summarize_logs("nope", {}, 1),
            lambda: req.tools.recent_changes("acme-api", None, 7),
        ):
            try:
                call()
            except ToolError as exc:
                seen.setdefault("errors", []).append(str(exc))
        return completed()

    status, out = _run_wired(cfg, CallbackAgent(look))
    assert status == "done", out
    assert seen["log_queries"] == ["api_errors", "tenant_lines"]
    assert seen["repos"] == []
    assert seen["errors"] == [
        "unknown log query; configured: api_errors, tenant_lines",
        "repo is not part of this investigation (repos: none)",  # the run has no repos
    ]
    assert out["repos"] == [] and out["snapshots"] == []


def test_app_without_logs_config_says_so(tmp_path: Path) -> None:
    cfg = _wired_cfg(tmp_path, tmp_path / "unused")
    (cfg.context_pack / "repos.yaml").unlink()
    seen: list[Any] = []

    def look(req: InvestigationRequest) -> AgentResult:
        seen.append(list(req.log_queries))
        with pytest.raises(ToolError, match="log source not configured"):
            req.tools.summarize_logs("api_errors", {}, 1)
        return completed()

    status, out = _run_wired(cfg, CallbackAgent(look))
    assert status == "done", out
    assert seen == [[]]


def test_one_export_fits_in_one_lease(tmp_path: Path) -> None:
    """Each export starts with a freshly extended lease (the job extends it after every repo),
    so the production reader's per-export budget, plus slack for its git tree listing, must fit
    inside one lease. Raising the budget past it needs a longer lease or a renewing exporter."""
    cfg = _wired_cfg(tmp_path, tmp_path / "unused")
    reader = open_code_reader(cfg, redaction_secret=b"k")
    assert reader is not None
    budget = reader._limits.export_timeout_s  # pyright: ignore[reportPrivateUsage]
    assert budget + 60 <= LEASE_SECONDS
