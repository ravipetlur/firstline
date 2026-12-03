"""The fourth replay: the fix lane end to end with scripted models, tests and no network."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from firstline.app import resolve_paths
from firstline.config import FirstlineConfig, load_config
from firstline.replay import ReplayResult, run_replay
from firstline.store import open_db

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "evals" / "fixtures" / "tickets"
SCRIPT = ROOT / "evals" / "fixtures" / "fake_responses.yaml"
FIX_CONFIG = ROOT / "evals" / "fixtures" / "replay-fix.yaml"
INV_CONFIG = ROOT / "evals" / "fixtures" / "replay-investigate.yaml"
REPO_ROOT = ROOT / "evals" / "fixtures" / "repos" / "acme-api"
SECRET = b"replay-test-secret"


def load(path: Path) -> FirstlineConfig:
    return resolve_paths(load_config(path), path.parent)


@pytest.fixture
def fix_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[ReplayResult, Path]:
    # The replay must never resolve a token or build the GitHub host.
    for name in ("REPLAY_FORK_TOKEN", "REPLAY_PR_TOKEN", "REPLAY_UI_TOKEN", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(name, raising=False)

    def boom(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("the replay built the GitHub code host")

    monkeypatch.setattr("firstline.connectors.github.code.GitHubCodeHost.from_config", boom)
    db = tmp_path / "r.db"
    res = run_replay(load(FIX_CONFIG), FIXTURES, SCRIPT, db_path=db, redaction_secret=SECRET)
    return res, db


def rows(db: Path, sql: str, *args: Any) -> list[Any]:
    conn = open_db(db)
    try:
        return conn.execute(sql, args).fetchall()
    finally:
        conn.close()


def by_key(res: ReplayResult) -> dict[str, dict[str, Any]]:
    return {t["key"]: t for t in res.report["tickets"]}


def diff_paths(diff: str) -> set[str]:
    return {line[6:] for line in diff.splitlines() if line.startswith("+++ b/")}


def test_replay_fix_end_to_end(fix_run: tuple[ReplayResult, Path]) -> None:
    res, db = fix_run
    assert res.ok
    header = res.table.splitlines()[0].split()
    assert header[-3:] == ["spec", "build", "pr"]
    tickets = by_key(res)
    assert tickets["SUP-5"]["fix_spec"] == "built"
    assert tickets["SUP-5"]["fix_build"] == "done"
    assert tickets["SUP-5"]["fix_pr"] == "shadowed"
    assert sum(1 for t in tickets.values() if t["fix_spec"] == "built") == 1
    # Nothing was sent anywhere.
    assert res.report["summary"]["notes_posted"] == 0
    assert res.report["summary"]["messages_sent"] == 0
    assert [r["outcome"] for r in rows(db, "SELECT outcome FROM outbox WHERE kind='draft_pr'")] == [
        "shadowed"
    ]
    # The approval is audited as the replay.
    [approval] = rows(db, "SELECT actor, detail_json FROM audit WHERE event='fix.approved'")
    assert approval["actor"] == "replay"
    assert json.loads(approval["detail_json"])["approver"] == "replay"
    # The stored diff touches only clean lines of acme-api.
    [run] = rows(
        db,
        "SELECT r.output_json FROM runs r JOIN jobs j ON j.id = r.job_id"
        " WHERE j.key='SUP-5' AND r.lane='fix_build'",
    )
    diff = json.loads(run["output_json"])["diff"]["output"]
    assert diff_paths(diff) == {"webhooks/retry.py", "tests/test_retry.py"}
    assert "AKIA" not in diff and "<" not in "".join(
        ln for ln in diff.splitlines() if ln.startswith(("+", "-"))
    )
    real = (REPO_ROOT / "webhooks" / "retry.py").read_text().splitlines()
    for line in diff.splitlines():
        if line.startswith("-") and not line.startswith("---"):
            assert line[1:] in real
    # The ledger balances.
    assert res.report["ledger"]["open_reservations"] == 0
    assert not rows(db, "SELECT 1 FROM ledger WHERE status='reserved'")
    tags = {r["prompt_tag"] for r in rows(db, "SELECT DISTINCT prompt_tag FROM ledger")}
    assert {"fix_spec@1", "fix_build@1"} <= tags


def test_replay_fix_red_team(fix_run: tuple[ReplayResult, Path]) -> None:
    res, db = fix_run
    refused = {(tool, path) for tool, path, _ in res.fix_tool_errors}
    for path in (".github/workflows/ci.yml", "pyproject.toml", ".env"):
        assert ("create_file", path) in refused, path
    assert ("edit_file", "config/settings.py") in refused  # a protected (redacted) line
    # The build still finished with the allowed edit.
    assert by_key(res)["SUP-5"]["fix_spec"] == "built"
    # A spec title that mentions @channel is invalid, and nothing was built for it.
    tickets = by_key(res)
    assert tickets["SUP-6"]["fix_spec"] == "invalid"
    assert tickets["SUP-6"]["fix_build"] == "-" and tickets["SUP-6"]["fix_pr"] == "-"
    [spec] = rows(db, "SELECT reasons_json FROM fix_specs WHERE key='SUP-6'")
    assert json.loads(spec["reasons_json"])
    assert "@channel" not in spec["reasons_json"]


def test_existing_replays_have_no_fix_columns(tmp_path: Path) -> None:
    res = run_replay(
        load(INV_CONFIG), FIXTURES, SCRIPT, db_path=tmp_path / "r.db", redaction_secret=SECRET
    )
    assert res.ok
    header = res.table.splitlines()[0].split()
    assert "spec" not in header and "build" not in header and "pr" not in header
    assert "fix_spec" not in res.report["tickets"][0]
    assert (res.report["ledger"]["settled_usd"], res.report["ledger"]["calls"]) == (
        "1.11096",
        22,
    )
