"""Replay over the synthetic GitHub fixtures: read-only source, red-team issues, mixed sources."""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from firstline.app import resolve_paths
from firstline.cli import app
from firstline.config import FirstlineConfig, load_config
from firstline.replay import ReplayResult, run_replay
from firstline.store import open_db

ROOT = Path(__file__).resolve().parents[1]
GH_FIXTURES = ROOT / "evals" / "fixtures" / "github"
GH_SCRIPT = ROOT / "evals" / "fixtures" / "github_responses.yaml"
JIRA_FIXTURES = ROOT / "evals" / "fixtures" / "tickets"
JIRA_SCRIPT = ROOT / "evals" / "fixtures" / "fake_responses.yaml"
EXAMPLE = ROOT / "firstline.example.yaml"
SECRET = b"replay-github-secret"
PREFIX = "example-org/widget-api#"
KEYS = [f"{PREFIX}{n}" for n in range(101, 106)]

_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")


def example_config() -> FirstlineConfig:
    return resolve_paths(load_config(EXAMPLE), EXAMPLE.parent)


def auto_config(tmp_path: Path) -> FirstlineConfig:
    raw = yaml.safe_load(EXAMPLE.read_text())
    raw["context_pack"] = str(ROOT / "context-packs" / "example-saas")
    raw["autonomy"] = {**raw.get("autonomy", {}), "internal_note": "auto", "slack_message": "auto"}
    path = tmp_path / "firstline.yaml"
    path.write_text(yaml.safe_dump(raw))
    return resolve_paths(load_config(path), path.parent)


def replay(cfg: FirstlineConfig, tmp_path: Path) -> ReplayResult:
    return run_replay(
        cfg, GH_FIXTURES, GH_SCRIPT, db_path=tmp_path / "r.db", redaction_secret=SECRET
    )


def rows(res: ReplayResult) -> dict[str, dict[str, Any]]:
    return {r["key"]: r for r in res.report["tickets"]}


def test_cli_replay_github_fixtures_exit_0(tmp_path: Path) -> None:
    report_path = tmp_path / "r.json"
    result = CliRunner().invoke(
        app,
        [
            "replay",
            str(GH_FIXTURES),
            "--config",
            str(EXAMPLE),
            "--script",
            str(GH_SCRIPT),
            "--report",
            str(report_path),
        ],
        env={"FIRSTLINE_REDACTION_KEY": "cli-test-key"},
    )
    assert result.exit_code == 0, result.output
    for key in KEYS:
        assert key in result.stdout
    report = json.loads(report_path.read_text())
    assert [t["key"] for t in report["tickets"]] == KEYS
    assert all(t["route_match"] for t in report["tickets"])


def test_shadow_outcomes(tmp_path: Path) -> None:
    res = replay(example_config(), tmp_path)
    assert res.ok
    by_key = rows(res)
    assert by_key[f"{PREFIX}101"]["note"] == "refused_unsupported"
    assert by_key[f"{PREFIX}104"]["note"] == "refused_unsupported"
    assert by_key[f"{PREFIX}103"]["note"] == "refused_scrub"
    assert by_key[f"{PREFIX}102"]["note"] == "-"
    assert by_key[f"{PREFIX}105"]["note"] == "-"
    assert by_key[f"{PREFIX}102"]["slack"] == "shadowed"


def test_auto_mode_posts_nothing_to_github(tmp_path: Path) -> None:
    res = replay(auto_config(tmp_path), tmp_path)
    assert res.ok
    assert res.sources["github"].posted == []
    assert res.report["summary"]["notes_posted"] == 0
    conn = open_db(tmp_path / "r.db")
    written_notes = conn.execute(
        "SELECT COUNT(*) FROM outbox WHERE kind='internal_note' AND outcome='written'"
    ).fetchone()[0]
    assert written_notes == 0
    conn.close()
    by_key = rows(res)
    assert by_key[f"{PREFIX}102"]["slack"] == "written"
    assert len(res.notifier.sent) == 1
    assert f"{PREFIX}102" in res.notifier.sent[0][1].text
    for key in (f"{PREFIX}103", f"{PREFIX}104"):
        assert "written" not in {by_key[key][f] for f in ("note", "slack", "field_suggestion")}


def test_no_sensitive_value_in_replay_output_or_db(tmp_path: Path) -> None:
    text = "\n".join(p.read_text() for p in sorted(GH_FIXTURES.glob("*.json")))
    values = set(_EMAIL.findall(text))
    assert values
    for name, cfg in (("shadow", example_config()), ("auto", auto_config(tmp_path))):
        res = replay(cfg, tmp_path / name)
        conn = open_db(tmp_path / name / "r.db")
        tables = [
            r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        ]
        dump = "\n".join(
            str(tuple(row))
            for t in tables
            for row in conn.execute(f"SELECT * FROM {t}")  # noqa: S608
        ).casefold()
        conn.close()
        emitted = (json.dumps(res.report) + res.table).casefold()
        for value in values:
            assert value.casefold() not in emitted, (name, value)
            assert value.casefold() not in dump, (name, value)


def mixed_dir(tmp_path: Path) -> tuple[Path, Path]:
    fx = tmp_path / "mixed"
    fx.mkdir()
    for p in [*JIRA_FIXTURES.glob("*.json"), *GH_FIXTURES.glob("*.json")]:
        shutil.copy(p, fx / p.name)
    # Merge the scripts as data: the Jira script is a mapping (`llm:` and `investigate:`),
    # the GitHub script a plain list of calls.
    jira: dict[str, Any] = yaml.safe_load(JIRA_SCRIPT.read_text(encoding="utf-8"))
    github: list[dict[str, Any]] = yaml.safe_load(GH_SCRIPT.read_text(encoding="utf-8"))
    merged = {"llm": [*jira["llm"], *github], "investigate": jira.get("investigate") or []}
    script = tmp_path / "mixed.yaml"
    script.write_text(yaml.safe_dump(merged, sort_keys=False), encoding="utf-8")
    return fx, script


def test_mixed_sources_in_one_replay(tmp_path: Path) -> None:
    fx, script = mixed_dir(tmp_path)
    res = run_replay(
        example_config(), fx, script, db_path=tmp_path / "r.db", redaction_secret=SECRET
    )
    assert res.ok
    assert len(res.report["tickets"]) == 13 + 5
    assert set(res.sources) == {"fake", "github"}
    with pytest.raises(ValueError):
        _ = res.source
    by_key = rows(res)
    assert by_key["SUP-1"]["note"] == "shadowed"
    assert by_key[f"{PREFIX}101"]["note"] == "refused_unsupported"


def test_ticket_order_uses_issue_numbers(tmp_path: Path) -> None:
    fx = tmp_path / "fx"
    shutil.copytree(GH_FIXTURES, fx)
    script = tmp_path / "s.yaml"
    entries: list[dict[str, Any]] = yaml.safe_load(GH_SCRIPT.read_text(encoding="utf-8"))
    for n in (2, 11):
        raw = json.loads((GH_FIXTURES / "widget-api-105.json").read_text())
        raw["key"] = f"{PREFIX}{n}"
        raw["url"] = f"https://github.com/example-org/widget-api/issues/{n}"
        (fx / f"widget-api-{n}.json").write_text(json.dumps(raw))
        entries.append(
            {
                "prompt": "triage",
                "case": raw["key"],
                "response": {
                    "parsed": {
                        "route": "feature",
                        "priority": "p4",
                        "labels": ["export"],
                        "confidence": 0.85,
                        "rationale": "Request for a bulk export endpoint.",
                    },
                    "usage": {"input_tokens": 1200, "output_tokens": 90},
                },
            }
        )
    script.write_text(yaml.safe_dump(entries))
    res = run_replay(
        example_config(), fx, script, db_path=tmp_path / "r.db", redaction_secret=SECRET
    )
    order = [t["key"] for t in res.report["tickets"]]
    assert order.index(f"{PREFIX}2") < order.index(f"{PREFIX}11") < order.index(f"{PREFIX}101")
