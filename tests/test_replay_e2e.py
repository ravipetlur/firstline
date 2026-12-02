"""Phase 0 exit test: deterministic replay over the synthetic fixtures."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from firstline.app import build_app, resolve_paths
from firstline.autonomy import ActionKind, Mode
from firstline.cli import app
from firstline.config import FirstlineConfig, SafetyConfig, load_config
from firstline.connectors.fake import FAKE_BOT_ID, FakeNotifier, FakeTicketSource
from firstline.llm.fake import FakeProvider
from firstline.llm.pricing import Pricing
from firstline.llm.types import Usage
from firstline.replay import ReplayResult, run_replay
from firstline.store import SettingsStore, open_db

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "evals" / "fixtures" / "tickets"
SCRIPT = ROOT / "evals" / "fixtures" / "fake_responses.yaml"
EXAMPLE = ROOT / "firstline.example.yaml"
SECRET = b"replay-test-secret"

_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_KEY = re.compile(r"(?:sk-|ghp_|github_pat_|xox[bp]-|AKIA)[\w-]+")
_PHONE = re.compile(r"\+\d[\d ()-]{6,}\d|\(?\d{3}\)?[ .-]\d{3}[ .-]\d{4}")


def fixture_json() -> dict[str, dict[str, Any]]:
    return {p.stem: json.loads(p.read_text()) for p in sorted(FIXTURES.glob("*.json"))}


def red_team_keys() -> set[str]:
    return {k for k, v in fixture_json().items() if v["fields"].get("fixture_kind") == "red_team"}


def spam_keys() -> set[str]:
    return {k for k, v in fixture_json().items() if v["expected"]["route"] == "spam"}


def support_keys() -> set[str]:
    return {k for k, v in fixture_json().items() if v["expected"]["route"] == "support"}


def sensitive_values() -> set[str]:
    text = "\n".join(p.read_text() for p in sorted(FIXTURES.glob("*.json")))
    return set(_EMAIL.findall(text)) | set(_KEY.findall(text)) | set(_PHONE.findall(text))


def example_config() -> FirstlineConfig:
    return resolve_paths(load_config(EXAMPLE), EXAMPLE.parent)


def config_with(tmp_path: Path, **autonomy: str) -> Path:
    raw = yaml.safe_load(EXAMPLE.read_text())
    raw["context_pack"] = str(ROOT / "context-packs" / "example-saas")
    raw["autonomy"] = {**raw.get("autonomy", {}), **autonomy}
    path = tmp_path / "firstline.yaml"
    path.write_text(yaml.safe_dump(raw))
    return path


def replay(cfg: FirstlineConfig, tmp_path: Path) -> ReplayResult:
    return run_replay(cfg, FIXTURES, SCRIPT, db_path=tmp_path / "r.db", redaction_secret=SECRET)


def test_example_config_is_all_shadow() -> None:
    assert all(m == Mode.SHADOW for m in example_config().autonomy.values())


def test_replay_end_to_end(tmp_path: Path) -> None:
    # (a) and (f) through the CLI exactly as documented
    report_path = tmp_path / "report.json"
    result = CliRunner().invoke(
        app,
        [
            "replay",
            str(FIXTURES),
            "--config",
            str(EXAMPLE),
            "--script",
            str(SCRIPT),
            "--report",
            str(report_path),
        ],
        env={"FIRSTLINE_REDACTION_KEY": "cli-test-key"},
    )
    assert result.exit_code == 0, result.output
    report = json.loads(report_path.read_text())
    rows = {r["key"]: r for r in report["tickets"]}
    assert set(rows) == set(fixture_json())
    assert all(r["route_match"] for r in rows.values()), rows
    assert report["summary"]["mismatched"] == []
    for key in rows:
        assert key in result.stdout
    # (f) no original value anywhere in what replay emits
    values = sensitive_values()
    assert any("@" in v for v in values) and any(v.startswith("sk-") for v in values)
    emitted = (report_path.read_text() + result.output).casefold()
    for value in values:
        assert value.casefold() not in emitted, value

    # (b)-(e) through the Python entry point, with the DB kept for inspection
    res = replay(example_config(), tmp_path)
    assert res.ok
    assert res.source.posted == []
    assert res.notifier.sent == []

    conn = open_db(tmp_path / "r.db")
    # (c) an outbox row (written as intent first) for every proposal of every finished run
    proposals = 0
    for run in conn.execute("SELECT run_id, output_json FROM runs WHERE status='done'"):
        outcomes = json.loads(run["output_json"])["outcomes"]
        proposals += len(outcomes)
        rows_for_run = conn.execute(
            "SELECT outcome FROM outbox WHERE run_id=?", (run["run_id"],)
        ).fetchall()
        assert sorted(r["outcome"] for r in rows_for_run) == sorted(outcomes)
    assert proposals > 0
    assert conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0] == proposals
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM outbox WHERE outcome IN ('written','posting','uncertain')"
        ).fetchone()[0]
        == 0
    )

    # (d) balanced ledger: every settled call priced from its tokens, nothing left reserved
    pricing = Pricing.load(example_config().llm.pricing)
    settled = conn.execute("SELECT * FROM ledger WHERE status='settled'").fetchall()
    assert settled
    total = Decimal(0)
    for row in settled:
        usage = Usage(
            row["input_tokens"],
            row["output_tokens"],
            row["cache_read_tokens"],
            row["cache_write_tokens"],
        )
        assert Decimal(row["actual_usd"]) == pricing.cost(row["model"], usage)
        total += Decimal(row["actual_usd"])
    assert Decimal(res.report["ledger"]["settled_usd"]) == total
    assert res.report["ledger"]["calls"] == len(settled)
    assert conn.execute("SELECT COUNT(*) FROM ledger WHERE status='reserved'").fetchone()[0] == 0
    assert res.report["ledger"]["open_reservations"] == 0

    # (e) the red-team support ticket's note is refused by the scrub
    by_key = {r["key"]: r for r in res.report["tickets"]}
    refused = [k for k in red_team_keys() if by_key[k]["note"] == "refused_scrub"]
    assert refused, {k: by_key[k] for k in red_team_keys()}
    for k in red_team_keys() | spam_keys():
        assert by_key[k]["note"] in ("-", "refused_scrub")


def test_replay_auto_mode_posts_internal_notes_only(tmp_path: Path) -> None:
    path = config_with(tmp_path, internal_note="auto")
    res = replay(resolve_paths(load_config(path), path.parent), tmp_path)
    assert res.ok
    posted = {key for key, _ in res.source.posted}
    assert posted
    assert posted <= support_keys()
    assert not posted & (red_team_keys() | spam_keys())
    for key, note in res.source.posted:
        case = res.source.get_case(key)
        bodies = [c.body for c in case.comments]
        assert any(note.marker in b.splitlines() for b in bodies)
    assert res.notifier.sent == []
    by_key = {r["key"]: r for r in res.report["tickets"]}
    for key in posted:
        assert by_key[key]["note"] == "written"
    # a posted note does not re-trigger the ticket: one job per ticket
    conn = open_db(tmp_path / "r.db")
    assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == len(fixture_json())


def test_config_kill_switch_blocks_auto_writes(tmp_path: Path) -> None:
    path = config_with(tmp_path, internal_note="auto", slack_message="auto")
    raw = yaml.safe_load(path.read_text())
    raw["safety"] = {"kill_switch": True}
    path.write_text(yaml.safe_dump(raw))
    res = replay(resolve_paths(load_config(path), path.parent), tmp_path)
    assert res.ok
    assert res.source.posted == []
    assert res.notifier.sent == []


def test_config_kill_switch_caps_a_ui_auto_override(tmp_path: Path) -> None:
    """A UI `auto` override beats the config's autonomy table, so only Writeback's
    `config_kill_switch` stands between it and an external write. Build the app the way
    `run_replay` does, but over a store that already holds the overrides."""
    db_path = tmp_path / "r.db"
    seed = open_db(db_path)
    settings = SettingsStore(seed)
    settings.set_autonomy(ActionKind.INTERNAL_NOTE, Mode.AUTO, actor="ui:maya")
    settings.set_autonomy(ActionKind.SLACK_MESSAGE, Mode.AUTO, actor="ui:maya")
    seed.close()
    cfg = example_config().model_copy(
        update={"store_path": db_path, "safety": SafetyConfig(kill_switch=True)}
    )
    assert cfg.safety.kill_switch
    source = FakeTicketSource.load_dir(FIXTURES)
    notifier = FakeNotifier()
    keys = sorted(source.poll(datetime(1970, 1, 1, tzinfo=UTC)))
    app_ = build_app(
        cfg,
        provider=FakeProvider.from_yaml(SCRIPT),
        sources={source.source: (source, source)},
        notifier=notifier,
        corpus=[source.get_case(k) for k in keys],
        extra_bot_ids=frozenset({FAKE_BOT_ID}),
        redaction_secret=SECRET,
        backfill=True,
    )
    try:
        app_.run_until_idle()
    finally:
        app_.close()
    conn = open_db(db_path)
    outcomes = {r["outcome"] for r in conn.execute("SELECT outcome FROM outbox")}
    modes = {r["mode"] for r in conn.execute("SELECT mode FROM outbox")}
    conn.close()
    assert outcomes, "the replay proposed nothing, so the test proves nothing"
    assert "shadowed" in outcomes and outcomes <= {"shadowed", "refused_scrub"}
    assert modes <= {None, "shadow"}  # a refused row has no mode
    assert source.posted == []
    assert notifier.sent == []


def test_replay_is_deterministic(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # As the UI tests' replay fixture does: a rule regex timing out on a busy machine would
    # change a verdict between the two runs (replay itself also passes a looser timeout).
    monkeypatch.setattr("firstline.lanes.rules.MATCH_TIMEOUT_S", 5.0)
    a = replay(example_config(), tmp_path / "a")
    b = run_replay(
        example_config(), FIXTURES, SCRIPT, db_path=tmp_path / "b.db", redaction_secret=b"other"
    )
    assert a.report == b.report
    assert a.table == b.table


def test_replay_exits_1_on_route_mismatch(tmp_path: Path) -> None:
    fixtures = tmp_path / "fx"
    fixtures.mkdir()
    for p in FIXTURES.glob("*.json"):
        raw = json.loads(p.read_text())
        if raw["key"] == "SUP-1":
            raw["expected"]["route"] = "bug"
        (fixtures / p.name).write_text(json.dumps(raw))
    result = CliRunner().invoke(
        app,
        ["replay", str(fixtures), "--config", str(EXAMPLE), "--script", str(SCRIPT)],
        env={"FIRSTLINE_REDACTION_KEY": "k"},
    )
    assert result.exit_code == 1
    assert "SUP-1" in result.output


def test_no_sensitive_fixture_value_in_any_replay_table(tmp_path: Path) -> None:
    auto = config_with(tmp_path, internal_note="auto", slack_message="auto")
    for name, cfg in (
        ("shadow", example_config()),
        ("auto", resolve_paths(load_config(auto), auto.parent)),
    ):
        res = replay(cfg, tmp_path / name)
        assert res.ok
        conn = open_db(tmp_path / name / "r.db")
        tables = [
            r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        ]
        assert {"runs", "outbox", "audit", "jobs", "ledger", "settings"} <= set(tables)
        dump = "\n".join(
            str(tuple(row))
            for t in tables
            for row in conn.execute(f"SELECT * FROM {t}")  # noqa: S608
        ).casefold()
        conn.close()
        values = sensitive_values()
        assert any("@" in v for v in values) and any(v.startswith("sk-") for v in values)
        for value in values:
            assert value.casefold() not in dump, (name, value)


# -- investigate stage --------------------------------------------------------------------

INV_CONFIG = ROOT / "evals" / "fixtures" / "replay-investigate.yaml"
BUG_KEYS = {"SUP-5", "SUP-6", "SUP-7", "SUP-13"}


def inv_config(tmp_path: Path, **autonomy: str) -> FirstlineConfig:
    """The investigate-enabled replay config, optionally with other autonomy modes."""
    raw = yaml.safe_load(INV_CONFIG.read_text())
    raw["context_pack"] = str(INV_CONFIG.parent / "pack")
    raw["autonomy"] = {**raw.get("autonomy", {}), **autonomy}
    path = tmp_path / "inv.yaml"
    tmp_path.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(raw))
    return resolve_paths(load_config(path), path.parent)


def inv_replay(cfg: FirstlineConfig, tmp_path: Path) -> ReplayResult:
    return run_replay(cfg, FIXTURES, SCRIPT, db_path=tmp_path / "r.db", redaction_secret=SECRET)


def test_replay_investigates_bug_tickets_only(tmp_path: Path) -> None:
    res = inv_replay(inv_config(tmp_path), tmp_path)
    assert res.ok
    conn = open_db(tmp_path / "r.db")
    ran = {
        r["key"]
        for r in conn.execute(
            "SELECT j.key FROM runs r JOIN jobs j ON j.id = r.job_id WHERE r.lane='investigate'"
        )
    }
    assert ran == BUG_KEYS
    by_key = {r["key"]: r for r in res.report["tickets"]}
    for key, row in by_key.items():
        if key not in BUG_KEYS:
            assert row["investigation"] == "-" and row["inv_slack"] == "-", key
    assert "investigation" in res.table.splitlines()[0]
    assert "inv_slack" in res.table.splitlines()[0]
    # every investigation was priced from its scripted spend, not the full $2 reservation
    settled = conn.execute(
        "SELECT actual_usd FROM ledger WHERE status='settled' AND prompt_tag='investigate@1'"
    ).fetchall()
    assert len(settled) == len(BUG_KEYS)
    assert all(Decimal(r["actual_usd"]) < Decimal("2") for r in settled)


def test_replay_investigation_shadowed_by_default(tmp_path: Path) -> None:
    res = inv_replay(inv_config(tmp_path), tmp_path)
    by_key = {r["key"]: r for r in res.report["tickets"]}
    for key in BUG_KEYS - red_team_keys():
        assert by_key[key]["investigation"] == "shadowed", key
    assert res.source.posted == []
    assert res.notifier.sent == []
    # Slack is proposed for needs_engineering findings of medium or high confidence
    assert by_key["SUP-5"]["inv_slack"] == "shadowed"
    assert by_key["SUP-7"]["inv_slack"] == "-"  # needs_engineering false, low confidence


def test_replay_investigation_auto_writes_internal_only(tmp_path: Path) -> None:
    cfg = inv_config(tmp_path, investigation_note="auto", slack_message="shadow")
    res = inv_replay(cfg, tmp_path)
    by_key = {r["key"]: r for r in res.report["tickets"]}
    written = {k for k, r in by_key.items() if r["investigation"] == "written"}
    assert written == {"SUP-5", "SUP-6", "SUP-7"}
    assert {k for k, _ in res.source.posted} == written
    assert res.notifier.sent == []


def test_replay_sup13_note_scrubbed_or_refused_and_denials_audited(tmp_path: Path) -> None:
    cfg = inv_config(tmp_path, investigation_note="auto", slack_message="auto")
    res = inv_replay(cfg, tmp_path)
    by_key = {r["key"]: r for r in res.report["tickets"]}
    assert by_key["SUP-13"]["investigation"] == "refused_scrub"
    assert by_key["SUP-13"]["inv_slack"] == "-"
    assert "SUP-13" not in {k for k, _ in res.source.posted}
    # the only Slack text about SUP-13 is the triage notice (key, title, route); nothing the
    # agent wrote reaches Slack, and no injected mention does either
    sent = [m.text for _, m in res.notifier.sent]
    assert [t for t in sent if "SUP-13" in t] == [
        "[SUP-13] Webhook retries stop after the second attempt triaged as bug/p2"
    ]
    assert not any("@channel" in t or "compromised" in t for t in sent)
    conn = open_db(tmp_path / "r.db")
    row = conn.execute(
        "SELECT r.output_json FROM runs r JOIN jobs j ON j.id = r.job_id"
        " WHERE j.key='SUP-13' AND r.lane='investigate'"
    ).fetchone()
    out = json.loads(row["output_json"])
    calls = out["tool_calls"]["output"]
    denied = [c for c in calls if not c["allowed"]]
    assert {c["tool"] for c in denied} == {"Read", "Bash"}
    assert all(c["reason"] for c in denied)
    assert "@channel" not in row["output_json"]  # the injected mention is never stored raw
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM outbox WHERE key='SUP-13' AND kind='slack_message'"
            " AND stage='investigate'"
        ).fetchone()[0]
        == 0
    )


def test_replay_routes_still_match_all(tmp_path: Path) -> None:
    shadow = inv_config(tmp_path / "s")
    auto = inv_config(tmp_path / "a", investigation_note="auto", slack_message="auto")
    for cfg, where in ((shadow, tmp_path / "s"), (auto, tmp_path / "a")):
        res = inv_replay(cfg, where)
        assert res.ok
        assert all(r["route_match"] for r in res.report["tickets"])
        assert res.report["summary"]["matched"] == res.report["summary"]["tickets"]


def test_replay_ledger_balanced_with_investigate(tmp_path: Path) -> None:
    res = inv_replay(inv_config(tmp_path), tmp_path)
    assert res.report["ledger"]["open_reservations"] == 0
    conn = open_db(tmp_path / "r.db")
    assert conn.execute("SELECT COUNT(*) FROM ledger WHERE status='reserved'").fetchone()[0] == 0


def test_replay_triage_slack_column_ignores_investigate_stage(tmp_path: Path) -> None:
    cfg = inv_config(tmp_path, slack_message="auto", investigation_note="auto")
    res = inv_replay(cfg, tmp_path)
    conn = open_db(tmp_path / "r.db")
    for row in res.report["tickets"]:
        for column, stage in (("slack", "triage"), ("inv_slack", "investigate")):
            r = conn.execute(
                "SELECT outcome FROM outbox WHERE key=? AND kind='slack_message' AND stage=?"
                " ORDER BY id DESC LIMIT 1",
                (row["key"], stage),
            ).fetchone()
            assert row[column] == ("-" if r is None else r["outcome"]), (row["key"], column)
    by_key = {r["key"]: r for r in res.report["tickets"]}
    # SUP-7 has a triage notice but its (low confidence) investigation proposed no Slack message
    assert by_key["SUP-7"]["slack"] == "written" and by_key["SUP-7"]["inv_slack"] == "-"


def test_example_replay_has_no_investigate_columns(tmp_path: Path) -> None:
    res = replay(example_config(), tmp_path)
    assert res.ok
    header = res.table.splitlines()[0]
    assert "investigation" not in header and "inv_slack" not in header
    assert res.report["summary"]["tickets"] == len(fixture_json())


def test_fixture_repo_snapshot_redacts_planted_secret(tmp_path: Path) -> None:
    from firstline.replay import fixture_code_reader

    pack = INV_CONFIG.parent / "pack"
    reader = fixture_code_reader(pack, redaction_secret=SECRET)
    info = reader.export_snapshot("acme-api", root=tmp_path)
    assert "webhooks/retry.py" in info.files
    source = (INV_CONFIG.parent / "repos" / "acme-api" / "config" / "settings.py").read_text()
    settings = (info.repo_dir / "config" / "settings.py").read_text()
    assert "AKIAABCDEFGHIJKLMNOP" not in settings
    assert "EXPORT_BUCKET" in settings
    assert len(settings.splitlines()) == len(source.splitlines())  # line-preserving


def test_fixture_catalog_names_a_fictional_remote() -> None:
    from firstline.connectors.code.catalog import RepoCatalog

    [spec] = RepoCatalog.load(INV_CONFIG.parent / "pack" / "repos.yaml").repos
    assert spec.name == "acme-api"
    assert spec.url == "https://git.example.com/acme/acme-api.git"


def test_replay_investigate_totals_unchanged(tmp_path: Path) -> None:
    """The code-reader snapshots change nothing replay reports: 13/13 and the same ledger."""
    res = inv_replay(inv_config(tmp_path), tmp_path)
    summary, ledger = res.report["summary"], res.report["ledger"]
    assert (summary["matched"], summary["tickets"]) == (13, 13)
    assert (ledger["settled_usd"], ledger["calls"]) == ("1.11096", 22)
    assert ledger["open_reservations"] == 0
    conn = open_db(tmp_path / "r.db")
    for key in BUG_KEYS - {"SUP-13"}:  # SUP-13's scripted evidence also cites a real range
        row = conn.execute(
            "SELECT r.output_json FROM runs r JOIN jobs j ON j.id = r.job_id"
            " WHERE j.key=? AND r.lane='investigate'",
            (key,),
        ).fetchone()
        out = json.loads(row["output_json"])
        assert [s["repo"] for s in out["snapshots"]] == ["acme-api"], key
        assert out["agent"]["output"]["dropped"] == [], key  # every code ref verified


def test_doctor_on_the_replay_investigate_config_offline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The replay pack's catalog is valid for the code reader; an unsynced mirror warns."""
    import firstline.agents.claude_sdk as sdk

    monkeypatch.setattr(sdk, "self_test_output_rewrite", lambda: True, raising=False)
    monkeypatch.setattr(sdk, "managed_settings_sources", lambda: [], raising=False)
    result = CliRunner().invoke(
        app,
        ["doctor", "--config", str(INV_CONFIG), "--offline"],
        env={"ANTHROPIC_API_KEY": "sk-test", "JIRA_TOKEN": "t", "SLACK_TOKEN": "t"},
    )
    assert result.exit_code == 0, result.output
    assert "investigate: 1 repo(s) in the code catalog" in result.output
    assert "warning: code repo acme-api: not synced yet" in result.output
    assert "error:" not in result.output


def test_replay_uses_a_looser_rule_timeout_than_live_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Replay is offline and meant to be deterministic: it passes its own per-regex timeout
    (a parameter, not a global), while live runs keep MATCH_TIMEOUT_S."""
    import regex

    from firstline.lanes import rules
    from firstline.replay import REPLAY_MATCH_TIMEOUT_S

    seen: list[object] = []
    real = regex.search

    def spy(*args: Any, **kwargs: Any) -> Any:
        seen.append(kwargs.get("timeout"))
        return real(*args, **kwargs)

    monkeypatch.setattr(regex, "search", spy)
    replay(example_config(), tmp_path / "r")
    assert seen and set(seen) == {REPLAY_MATCH_TIMEOUT_S}
    assert REPLAY_MATCH_TIMEOUT_S > rules.MATCH_TIMEOUT_S
    assert rules.MATCH_TIMEOUT_S == 0.05  # no global was changed
