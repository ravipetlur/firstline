"""`firstline` command line: init, doctor, run, replay, kill, requeue-dead, code sync, ui."""

from __future__ import annotations

import importlib
import json
import secrets
import sqlite3
import tempfile
import time
from datetime import UTC, datetime, timedelta
from importlib import resources
from importlib.resources.abc import Traversable
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Protocol, cast
from urllib.parse import urlsplit

import typer

from firstline import prompts
from firstline.agents.local.selftest import live_probe, self_test
from firstline.app import (
    build_app,
    fix_repo_specs,
    fix_test_runner,
    load_redaction_secret,
    polls_intake,
    resolve_paths,
    sdk_key_ref,
)
from firstline.autonomy import ActionKind, Mode, effective_mode
from firstline.config import (
    ConfigError,
    FirstlineConfig,
    GitHubSourceConfig,
    SecretRef,
    code_agent_base_url,
    code_agent_key_ref,
    code_agent_provider,
    load_config,
)
from firstline.connectors.base import SOURCES_WITHOUT_INTERNAL_NOTES
from firstline.engine.worker import FIX_STAGES, STAGES
from firstline.eval.agreement import Evidence, bar_for, bar_mode, gather_evidence, pct, pct1_floor
from firstline.lanes.base import ContextPack
from firstline.lanes.rules import RuleSet
from firstline.llm.converse import ConverseEffort, ToolProvider
from firstline.llm.pricing import Pricing
from firstline.llm.registry import build_tool_provider
from firstline.llm.types import LLMRejected, UnknownModelError
from firstline.store import JobQueue, SettingsStore, open_db

if TYPE_CHECKING:
    from firstline.connectors.code.catalog import FixRepoSpec
    from firstline.connectors.github.code import GitHubCodeHost

# Locals in tracebacks could print ticket text, originals or secrets: never show them.
app = typer.Typer(
    help="Firstline: a self-hosted support-engineer agent.",
    no_args_is_help=True,
    pretty_exceptions_show_locals=False,
)

code_app = typer.Typer(
    help="Read-only code mirrors for the investigate lane.", no_args_is_help=True
)
app.add_typer(code_app, name="code")

EXAMPLE_CONFIG = "firstline.example.yaml"
EXAMPLE_PACK = ("context-packs", "example-saas")
STUCK_POSTING_AGE = timedelta(minutes=5)
_ENDPOINTS = {
    "anthropic": "https://api.anthropic.com",
    "openai": "https://api.openai.com/v1",
    "gemini": "https://generativelanguage.googleapis.com",
}


def _err(message: str) -> None:
    typer.echo(message, err=True)


def _load(config: Path) -> FirstlineConfig:
    return resolve_paths(load_config(config), Path(config).parent)


def _load_or_exit(config: Path) -> FirstlineConfig:
    try:
        return _load(config)
    except ConfigError as exc:
        typer.echo(f"error: {exc}")
        raise typer.Exit(1) from None


# -- init ------------------------------------------------------------------------------


def _copy(src: Traversable, dest: Path, created: list[str], skipped: list[str]) -> None:
    if src.is_dir():
        for child in sorted(src.iterdir(), key=lambda t: t.name):
            _copy(child, dest / child.name, created, skipped)
        return
    if dest.exists():
        skipped.append(str(dest))
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(src.read_bytes())
    created.append(str(dest))


@app.command()
def init(directory: Annotated[Path, typer.Argument()] = Path(".")) -> None:
    """Write firstline.yaml and the example context pack into DIRECTORY (never overwrites)."""
    examples = resources.files("firstline").joinpath("_examples")
    created: list[str] = []
    skipped: list[str] = []
    _copy(examples.joinpath(EXAMPLE_CONFIG), directory / "firstline.yaml", created, skipped)
    pack = examples.joinpath(*EXAMPLE_PACK)
    _copy(pack, directory.joinpath(*EXAMPLE_PACK), created, skipped)
    for path in created:
        typer.echo(f"created {path}")
    for path in skipped:
        typer.echo(f"exists, skipped {path}")
    typer.echo("next: firstline doctor --config firstline.yaml --offline")


# -- doctor ----------------------------------------------------------------------------


def _open_ro(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


@app.command()
def doctor(
    config: Annotated[Path, typer.Option("--config", "-c")] = Path("firstline.yaml"),
    offline: Annotated[bool, typer.Option(help="Skip network capability checks.")] = False,
    live: Annotated[
        bool, typer.Option(help="Make one small paid tool call per agent lane model.")
    ] = False,
) -> None:
    """Check the config, database, autonomy, LLM provider, pricing and sources."""
    if live and offline:
        raise typer.BadParameter("--live makes network calls: it cannot be combined with --offline")
    errors: list[str] = []
    warnings: list[str] = []

    cfg = _load_or_exit(config)
    typer.echo(f"config: OK ({config})")

    # database (read only: doctor never creates or migrates it)
    db_kill = False
    outbox: dict[str, int] = {}
    stuck: list[str] = []
    overrides: dict[ActionKind, Mode] = {}
    invalid_overrides: set[ActionKind] = set()
    bars = cfg.promotion.bars
    pr_evidence = Evidence(ActionKind.DRAFT_PR, 0, 0, bar_for(bars, ActionKind.DRAFT_PR))
    if not cfg.store_path.exists():
        typer.echo(f"database: {cfg.store_path} (not created yet)")
    else:
        try:
            conn = _open_ro(cfg.store_path)
            try:
                version = conn.execute("SELECT MAX(version) AS v FROM schema_version").fetchone()
                typer.echo(f"database: {cfg.store_path} (schema version {version['v']})")
                db_kill = SettingsStore(conn).kill_switch()
                pr_evidence = gather_evidence(conn, bars)[ActionKind.DRAFT_PR]
                for k in ActionKind:
                    try:
                        found = SettingsStore(conn).autonomy_override(k)
                    except ValueError:
                        invalid_overrides.add(k)
                    else:
                        if found is not None:
                            overrides[k] = found
                for r in conn.execute(
                    "SELECT outcome, COUNT(*) AS n FROM outbox GROUP BY outcome ORDER BY outcome"
                ):
                    outbox[str(r["outcome"])] = int(r["n"])
                cutoff = (datetime.now(UTC) - STUCK_POSTING_AGE).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
                for r in conn.execute(
                    "SELECT id, kind, source, key, outcome FROM outbox"
                    " WHERE outcome='uncertain' OR (outcome='posting' AND updated_at < ?)"
                    " ORDER BY id",
                    (cutoff,),
                ):
                    stuck.append(f"#{r['id']} {r['outcome']} {r['kind']} {r['source']}:{r['key']}")
            finally:
                conn.close()
        except sqlite3.Error as exc:
            errors.append(f"database unreadable: {exc}")
            db_kill = True  # fail closed, as Writeback does

    kill = cfg.safety.kill_switch or db_kill
    typer.echo(
        f"kill switch: {'on' if kill else 'off'}"
        f" (config: {'on' if cfg.safety.kill_switch else 'off'},"
        f" settings: {'on' if db_kill else 'off'})"
    )

    typer.echo("autonomy:")
    typer.echo(f"  {'action':<20}{'configured':<12}{'settings':<10}effective")
    effective: dict[ActionKind, Mode] = {}
    for kind in ActionKind:
        configured = cfg.autonomy[kind]
        shown, base = "-", configured
        if kind in invalid_overrides:
            shown, base = "invalid", min(configured, Mode.SHADOW)
        elif kind in overrides:
            shown, base = overrides[kind].value, overrides[kind]
        eff = effective_mode(kind, base, kill_switch=kill)
        if kind is ActionKind.DRAFT_PR and eff is Mode.AUTO and not pr_evidence.clears_bar:
            # Writeback acts at auto only while the bar clears: below it, as suggest.
            ev = pr_evidence
            errors.append(
                f"fix: draft_pr is auto but below the agreement bar ({ev.reviews} reviews,"
                f" lower bound {pct1_floor(ev.lower_bound)}, bar {pct(ev.bar)}):"
                " it will act as suggest"
            )
            eff = bar_mode(kind, eff, ev)
        effective[kind] = eff
        typer.echo(f"  {kind.value:<20}{configured.value:<12}{shown:<10}{eff.value}")

    llm = cfg.llm
    endpoint = str(llm.base_url) if llm.base_url else _ENDPOINTS.get(llm.provider, "?")
    typer.echo(
        f"llm: provider={llm.provider} model={llm.model} endpoint={endpoint}"
        " (receives redacted ticket text)"
    )
    try:
        r = Pricing.load(llm.pricing).rates(llm.model)
        typer.echo(
            f"pricing: {llm.model} USD/MTok input={r.input} output={r.output}"
            f" cache_read={r.cache_read} cache_write={r.cache_write}"
        )
    except UnknownModelError as exc:
        errors.append(f"pricing: {exc}")
    b = llm.budget
    semantics = (
        "non-essential calls stop at the day/month cap; essential calls continue past the"
        " day cap (alert) until 2x per_day or per_month"
        if b.mode == "enforce"
        else "caps only alert; only per_run blocks"
    )
    typer.echo(
        f"budget: mode={b.mode} per_run=${b.per_run_usd} per_day=${b.per_day_usd}"
        f" per_month=${b.per_month_usd} ({semantics})"
    )

    try:
        for tag in ("triage@1", "assist@1", "investigate@1"):
            prompts.load(tag)
        typer.echo("prompts: OK")
    except Exception as exc:
        errors.append(f"prompts: {exc}")

    pack = ContextPack(cfg.context_pack)
    if not cfg.context_pack.is_dir():
        errors.append(f"context pack not found: {cfg.context_pack}")
    else:
        try:
            n_rules = (
                len(RuleSet.from_yaml(pack.routing_rules).rules)
                if pack.routing_rules.is_file()
                else 0
            )
            n_kb = len(list(pack.kb_dir.rglob("*.md"))) if pack.kb_dir.is_dir() else 0
            typer.echo(f"context pack: {cfg.context_pack} ({n_rules} rules, {n_kb} KB articles)")
        except ConfigError as exc:
            errors.append(str(exc))

    _doctor_code_agent(cfg, offline, live, errors, warnings)
    _doctor_fix(
        cfg,
        offline,
        effective[ActionKind.DRAFT_PR],
        errors,
        warnings,
        sdk=cfg.code_agent.backend == "claude_sdk",
    )

    refs = [("llm.api_key", llm.api_key)]
    refs += [(f"code.credentials.{c.host}.token", c.token) for c in cfg.code.credentials]
    refs += [(f"sources.{i}.token", s.token) for i, s in enumerate(cfg.sources)]
    refs += [(f"notify.{i}.token", n.token) for i, n in enumerate(cfg.notify)]
    for what, ref in refs:
        if ref is None:
            continue
        try:
            ref.resolve(what)
            typer.echo(f"secret {what}: {ref.env_name} set")
        except ConfigError as exc:
            (warnings if offline else errors).append(str(exc))

    from firstline.connectors.code.admin import doctor_report

    code_report = doctor_report(cfg, offline=offline)
    for line in code_report.lines:
        typer.echo(line)
    warnings += code_report.warnings
    errors += code_report.errors

    if outbox:
        typer.echo("outbox: " + ", ".join(f"{k}={v}" for k, v in outbox.items()))
    else:
        typer.echo("outbox: empty")
    if stuck:
        errors.append(
            f"ATTENTION: {len(stuck)} outbox row(s) need an operator (the write may or may"
            " not have happened; check the ticket before retrying): " + "; ".join(stuck)
        )

    for i, src in enumerate(cfg.sources):
        scope = src.repos if isinstance(src, GitHubSourceConfig) else src.projects
        label = f"source {i} ({src.type} {','.join(scope)})"
        typer.echo(
            f"{label}: first poll without a cursor uses initial lookback"
            f" {src.initial_lookback_hours}h (older tickets: use replay)"
        )
        if isinstance(src, GitHubSourceConfig):
            typer.echo(
                f"{label}: internal notes unsupported (GitHub comments are public):"
                " internal_note and investigation_note are refused for this source in every"
                " mode; Slack messages still work"
            )
            if offline:
                typer.echo(f"{label}: repo checks skipped (--offline)")
                continue
            try:
                lines, repo_warnings = _github_repos(src)
            except Exception as exc:
                errors.append(f"{label}: {type(exc).__name__}: {str(exc)[:200]}")
                continue
            for line in lines:
                typer.echo(f"{label}: {line}")
            warnings.extend(repo_warnings)
            continue
        if offline:
            typer.echo(f"{label}: note capability skipped (--offline)")
            continue
        try:
            typer.echo(f"{label}: {_capability(src)}")
        except Exception as exc:
            errors.append(f"{label}: {type(exc).__name__}: {str(exc)[:200]}")

    from firstline.connectors.logs.doctor import check_logs

    log_lines, log_warnings, log_errors = check_logs(
        cfg.logs, offline=offline, now=datetime.now(UTC)
    )
    for line in log_lines:
        typer.echo(line)
    warnings += log_warnings
    errors += log_errors

    for w in warnings:
        typer.echo(f"warning: {w}")
    for e in errors:
        typer.echo(f"error: {e}")
    if errors:
        typer.echo(f"doctor: {len(errors)} error(s)")
        raise typer.Exit(1)
    typer.echo("doctor: OK")


class _SdkModule(Protocol):
    def self_test_output_rewrite(self) -> bool: ...
    def canary_self_test(self) -> bool: ...
    def managed_settings_sources(self) -> list[Path]: ...


_SERVER_MANAGED_WARNING = (
    "investigate: the Anthropic API key's organization must not use server-managed Claude Code"
    " settings; they apply to investigate runs and are not reliably detectable"
    " (lanes.investigate.api_key can name a key from another organization)"
)
_MANAGED_ABORT_NOTE = (
    'investigate: a run that ends with "managed settings present" found Claude Code managed'
    " settings: a local policy source (an error below when present) or server-managed settings"
    " that the CLI cached during the run; nothing from that run is used"
)


def _doctor_code_agent(
    cfg: FirstlineConfig,
    offline: bool,
    live: bool,
    errors: list[str],
    warnings: list[str],
) -> None:
    """The code agent's section: the backend, the provider and each enabled lane's model, then
    the backend's own checks. `claude_sdk` runs the investigate lane's SDK checks (today's);
    `local` runs the key, the provider extra, pricing, the offline self-test, the model lookup
    and, with `--live`, the paid probe. The investigate lane's own lines follow either way."""
    sdk = cfg.code_agent.backend == "claude_sdk"
    provider = "anthropic" if sdk else code_agent_provider(cfg)
    lanes: list[tuple[str, str, ConverseEffort]] = [
        (name, lane.model, lane.effort)
        for name, lane in (("investigate", cfg.lanes.investigate), ("fix", cfg.lanes.fix))
        if lane.enabled
    ]
    models = ", ".join(f"{name}={model}" for name, model, _ in lanes) or "none"
    typer.echo(f"code agent: backend={cfg.code_agent.backend} provider={provider} models: {models}")
    if not sdk:
        if lanes:
            _doctor_local_agent(cfg, offline, live, lanes, errors, warnings)
        else:
            typer.echo("code agent: no agent lane is enabled; checks skipped")
    elif live:
        typer.echo("code agent: --live probes the local backend only; skipped for claude_sdk")
    _doctor_investigate(cfg, offline, errors, warnings, sdk=sdk)


def _doctor_local_agent(
    cfg: FirstlineConfig,
    offline: bool,
    live: bool,
    lanes: list[tuple[str, str, ConverseEffort]],
    errors: list[str],
    warnings: list[str],
) -> None:
    """The local backend's checks, in order: key, provider extra, pricing, self-test (always),
    model lookup (not offline), then `--live`. Every message is fixed text or config values:
    never a vendor's error text."""
    name = code_agent_provider(cfg)
    tool_provider: ToolProvider | None = None
    try:
        ref = code_agent_key_ref(cfg)
        base_url = code_agent_base_url(cfg)
    except ConfigError as exc:
        errors.append(f"code agent: {exc}")
    else:
        try:
            key = ref.resolve("code_agent")
        except ConfigError:
            errors.append(f"code agent: key not set ({ref.env_name})")
        else:
            typer.echo(f"code agent: key set ({ref.env_name})")
            try:
                tool_provider = build_tool_provider(name, key, base_url)
                typer.echo(f"code agent: provider {name} installed")
            except ConfigError as exc:
                errors.append(f"code agent: {exc}")
    pricing = Pricing.load(cfg.llm.pricing)
    models = list(dict.fromkeys(model for _, model, _ in lanes))
    priced: list[str] = []
    for model in models:
        try:
            pricing.rates(model)
            priced.append(model)
            typer.echo(f"code agent: pricing present for {model}")
        except UnknownModelError as exc:
            errors.append(f"code agent: pricing: {exc}")
    problems = self_test()
    if problems:
        errors.extend(f"code agent: self-test: {p}" for p in problems)
    else:
        typer.echo("code agent: self-test passed (the loop redacts and denies escapes)")
    if tool_provider is None:
        # The key or the provider extra failed (an error above): say what did not run.
        if not offline:
            typer.echo("code agent: model lookup skipped (no provider to ask)")
        if live:
            typer.echo("code agent: live probe skipped (no provider to call)")
        return
    unavailable: set[str] = set()
    if offline:
        typer.echo("code agent: model lookup skipped (--offline)")
    else:
        for model in models:
            try:
                found = tool_provider.model_available(model)
            except LLMRejected:
                errors.append(f"code agent: the provider rejected the key for {model}")
                continue
            except Exception as exc:
                warnings.append(
                    f"code agent: could not look up model {model} ({type(exc).__name__})"
                )
                continue
            if found is True:
                typer.echo(f"code agent: model lookup: {model} available")
            elif found is False:
                unavailable.add(model)
                errors.append(f"code agent: model {model} is not available from {name}")
            else:
                warnings.append(
                    f"code agent: model {model} could not be confirmed (the server could not say)"
                )
    if not live:
        return
    typer.echo("code agent: --live makes paid calls; they are not in the spend ledger")
    # One probe per distinct model, at the effort of the first enabled lane that uses it
    # (investigate before fix): built in reverse, so the earlier lane's entry is the one kept.
    efforts: dict[str, ConverseEffort] = {
        model: lane_effort for _, model, lane_effort in reversed(lanes)
    }
    for model in models:
        if model not in priced:
            typer.echo(f"code agent: live probe {model} skipped (no price)")
            continue
        if model in unavailable:  # a paid call that cannot succeed
            typer.echo(f"code agent: live probe {model} skipped (the model is not available)")
            continue
        probe = live_probe(tool_provider, pricing, model, effort=efforts[model])
        if probe.usage_missing:
            # The loop charges a call without usage at its worst case; tell, but the call
            # still showed whether tool calling works.
            line = (
                f"code agent: live probe {model}: {probe.detail}; the provider reported no"
                " usage, so the loop will charge each call at its worst case"
            )
            (warnings if probe.ok else errors).append(line)
            continue
        paid = (
            f"{probe.input_tokens} input, {probe.output_tokens} output tokens,"
            f" ${probe.cost_usd:.4f}"
        )
        if probe.ok:
            typer.echo(f"code agent: live probe {model}: {probe.detail} ({paid})")
        else:
            # A failed probe can still have been paid for: say what it cost, when known.
            spent = f"; paid {paid}" if probe.input_tokens or probe.output_tokens else ""
            errors.append(f"code agent: live probe {model} failed: {probe.detail}{spent}")


def _doctor_investigate(
    cfg: FirstlineConfig,
    offline: bool,
    errors: list[str],
    warnings: list[str],
    *,
    sdk: bool = True,
) -> None:
    """The investigate lane's checks. All are hard errors (the lane refuses to run) except the
    standing server-managed settings warning, which no check here can rule out. `sdk=False` (the
    local backend) leaves out the Claude SDK's own checks: the key, the SDK, managed settings and
    the canary.

    Repos and log queries are only counted and named here: the code and logs checks report
    the catalog, mirrors and backends themselves."""
    inv = cfg.lanes.investigate
    if not inv.enabled:
        typer.echo("investigate: off")
        return
    before = len(errors)
    reach = "an Anthropic model" if sdk else "the code agent's model provider"
    typer.echo(
        f"investigate: on (model={inv.model} effort={inv.effort}"
        f" max_usd_per_run=${inv.max_usd_per_run}; code and logs reach {reach})"
    )
    if sdk:
        warnings.append(_SERVER_MANAGED_WARNING)
        typer.echo(_MANAGED_ABORT_NOTE)
    slack_path = bool(cfg.notify) and inv.slack_when != "never"
    for kind in sorted({s.type for s in cfg.sources} & SOURCES_WITHOUT_INTERNAL_NOTES):
        # Its comments are public, so Writeback refuses the investigation note in every mode.
        if slack_path:
            typer.echo(
                f"investigate: {kind} issues are investigated for Slack only (their"
                " investigation note is refused: the comments are public)"
            )
        else:
            typer.echo(
                f"investigate: {kind} issues are not investigated (their investigation note"
                " is refused and there is no Slack path: notify is empty or slack_when is"
                " never)"
            )
    if sdk:
        _doctor_key_and_pricing(
            "investigate", sdk_key_ref(cfg, "investigate"), inv.model, cfg, errors
        )
    typer.echo(f"investigate: {_investigate_repos(cfg)}")
    queries = ", ".join(cfg.logs.queries) if cfg.logs is not None else ""
    typer.echo(
        f"investigate: named log queries: {queries or 'none'}"
        + (" (logs: not configured)" if cfg.logs is None else "")
    )
    if not sdk:
        return
    try:
        sdk_module = cast(_SdkModule, importlib.import_module("firstline.agents.claude_sdk"))
    except ImportError:
        errors.append("investigate: claude-agent-sdk not installed (uv sync --extra claude-sdk)")
        return
    try:
        managed = sdk_module.managed_settings_sources()
        if managed:
            paths = ", ".join(str(p) for p in managed)
            errors.append(
                f"investigate: managed Claude Code settings present ({paths});"
                " the investigate lane refuses to run"
            )
        if not sdk_module.self_test_output_rewrite():
            errors.append("investigate: SDK cannot rewrite tool output; lane disabled")
        elif offline:
            typer.echo("investigate: canary self-test skipped (--offline)")
        elif len(errors) == before:  # the canary spawns the real CLI (slow): only if all else is OK
            if sdk_module.canary_self_test():
                typer.echo("investigate: canary self-test passed")
            else:
                errors.append("investigate: canary self-test failed (lane disabled)")
    except AttributeError as exc:
        errors.append(f"investigate: installed adapter is incomplete ({exc.name})")


def _doctor_key_and_pricing(
    lane: str, key_ref: SecretRef, model: str, cfg: FirstlineConfig, errors: list[str]
) -> None:
    """The checks every Claude-agent lane shares: its Anthropic key resolves and its model is
    priced."""
    try:
        key_ref.resolve(lane)
        typer.echo(f"{lane}: Anthropic key set ({key_ref.env_name})")
    except ConfigError:
        errors.append(
            f"{lane}: needs an Anthropic key (set {key_ref.env_name}; the lane uses Claude"
            f" even when llm.provider is {cfg.llm.provider})"
        )
    try:
        Pricing.load(cfg.llm.pricing).rates(model)
        typer.echo(f"{lane}: pricing present for {model}")
    except UnknownModelError as exc:
        errors.append(f"{lane}: pricing: {exc}")


_DRAFT_PR_MEANING = {
    Mode.SHADOW: "built changes are recorded; no pull request is opened",
    Mode.SUGGEST: "an approver opens each draft pull request with a click",
    Mode.AUTO: "draft pull requests open without a click",
}


def _doctor_fix(
    cfg: FirstlineConfig,
    offline: bool,
    draft_pr: Mode,
    errors: list[str],
    warnings: list[str],
    *,
    sdk: bool = True,
) -> None:
    """The fix lane's checks: with the SDK backend the agent's key and pricing (as investigate's;
    the SDK checks are investigate's, which the lane needs; the local backend's are the code
    agent section's), the `draft_pr` mode, every approver's login
    token, the fix repos, the container runtime (before any image: an image check against a
    runtime that is down says nothing) and each fix repo's test image, then the GitHub tokens
    and, online, each fix repo's fork and upstream. GitHub tokens are needed only once
    `draft_pr` is above shadow: before that a missing one is a warning."""
    fix = cfg.lanes.fix
    if not fix.enabled:
        typer.echo("fix: off")
        return
    reach = "an Anthropic model" if sdk else "the code agent's model provider"
    typer.echo(
        f"fix: on (model={fix.model} effort={fix.effort}"
        f" max_usd_per_spec=${fix.max_usd_per_spec} max_usd_per_build=${fix.max_usd_per_build};"
        f" code and the approved spec reach {reach})"
    )
    key_ref = sdk_key_ref(cfg, "fix") if sdk else None
    if key_ref is not None:
        _doctor_key_and_pricing("fix", key_ref, fix.model, cfg, errors)
    if key_ref is not None and cfg.lanes.investigate.api_key is not None and fix.api_key is None:
        warnings.append(
            "fix: lanes.investigate.api_key is set but lanes.fix.api_key is not: the fix lane"
            f" uses {key_ref.env_name}, which may belong to another organization"
            " (set lanes.fix.api_key)"
        )
    if draft_pr == Mode.OFF:
        typer.echo("fix: draft_pr is off")
        warnings.append("fix: draft_pr is off: the lane drafts no fix specs")
    else:
        typer.echo(f"fix: draft_pr is {draft_pr.value} ({_DRAFT_PR_MEANING[draft_pr]})")
    for name in fix.approvers:
        ref = cfg.ui.users[name]  # the config refuses an approver who is not a ui.users key
        try:
            token = ref.resolve(f"ui.users.{name}")
        except ConfigError:
            errors.append(
                f"fix: approver {name} has no login token (set {ref.env_name}; ui.users.{name})"
            )
            continue
        if token.strip():
            typer.echo(f"fix: approver {name}: login token set ({ref.env_name})")
        else:
            errors.append(f"fix: approver {name}: login token {ref.env_name} is empty")

    from firstline.connectors.code.admin import catalog_path
    from firstline.connectors.code.catalog import RepoCatalog

    path = catalog_path(cfg)
    if not path.is_file():
        errors.append(
            "fix: no repos.yaml in the context pack (the lane fixes repos with a fix: block)"
        )
        return
    try:
        catalog = RepoCatalog.load(path)
    except ConfigError:
        typer.echo("fix: repo catalog invalid (see the repos.yaml error)")
        return
    fix_repos = fix_repo_specs(catalog)
    if not fix_repos:
        warnings.append("fix: no repo in repos.yaml has a fix: block; the lane drafts no fix specs")
        return
    typer.echo(f"fix: {len(fix_repos)} fix repo(s): {', '.join(fix_repos)}")
    for repo in catalog.repos:
        if repo.fix is not None:
            _doctor_mirror_url(repo.name, repo.url, repo.fix.github, errors)

    runner = fix_test_runner(cfg, fix_repos)
    problem = runner.runtime_problem()
    if problem is not None:
        errors.append(f"fix: container runtime: {problem}")
    else:
        typer.echo(f"fix: container runtime {fix.container.runtime} answers")
        for name, spec in fix_repos.items():
            if runner.missing_image(name):
                errors.append(
                    f"fix: repo {name}: test image {spec.image} is not present"
                    " (build or load it; Firstline never pulls)"
                )
            else:
                typer.echo(f"fix: repo {name}: test image {spec.image} present")

    live = draft_pr in (Mode.SUGGEST, Mode.AUTO)
    host = None
    try:
        host = _fix_code_host(cfg, fix_repos)
    except ConfigError as exc:
        if live:
            errors.append(f"fix: github: {exc}")
        else:
            warnings.append(f"fix: github: {exc} (needed once draft_pr leaves shadow)")
    if offline:
        typer.echo("fix: github checks skipped (--offline)")
        return
    if host is None:
        return
    for name, spec in fix_repos.items():
        for status, message in host.doctor(spec.github, spec.fork, private_check=True):
            line = f"fix: repo {name}: github: {message}"
            if status == "error":
                errors.append(line)
            elif status == "warn":
                warnings.append(line)
            else:
                typer.echo(line)


def _repo_slug(url: str) -> str | None:
    """`owner/name` of an https, ssh or scp-style remote (lowercase, no `.git`); None for a
    local path (`file://`) or anything without two path parts."""
    if url.startswith("file:"):
        return None
    if "://" in url:
        path = urlsplit(url).path
    else:  # scp-style: user@host:owner/name.git
        path = url.split(":", 1)[1] if ":" in url else ""
    parts = [p for p in path.strip("/").removesuffix(".git").split("/") if p]
    return "/".join(parts[-2:]).casefold() if len(parts) >= 2 else None


def _doctor_mirror_url(name: str, url: str, github: str, errors: list[str]) -> None:
    """The mirror is what the agent reads and where the PR's parent commit comes from: it
    must be the repo the PR opens on (`fix.github`)."""
    slug = _repo_slug(url)
    if slug is None:
        typer.echo(f"fix: repo {name}: mirror url is a local path; check it is a copy of {github}")
    elif slug == github.casefold():
        typer.echo(f"fix: repo {name}: mirror url matches fix.github {github}")
    else:
        errors.append(f"fix: repo {name}: mirror url {url} does not match fix.github {github}")


def _fix_code_host(cfg: FirstlineConfig, fix_repos: dict[str, FixRepoSpec]) -> GitHubCodeHost:
    """The GitHub code host for doctor's checks (its tokens resolve here: ConfigError)."""
    from firstline.connectors.code import open_code_reader
    from firstline.connectors.github.code import GitHubCodeHost

    github = cfg.lanes.fix.github
    if github is None:  # the config refuses an enabled lane without it
        raise ConfigError("lanes.fix needs lanes.fix.github")
    # The host needs a real-tree reader only to open a PR; doctor never reads code.
    real = open_code_reader(cfg, redaction_secret=secrets.token_bytes(32))
    assert real is not None  # the catalog file exists (checked by the caller)
    return GitHubCodeHost.from_config(github, real, fix_repos=fix_repos)


def _investigate_repos(cfg: FirstlineConfig) -> str:
    """How many repos the code catalog gives the lane (its errors are the code check's)."""
    from firstline.connectors.code.admin import catalog_path
    from firstline.connectors.code.catalog import RepoCatalog

    path = catalog_path(cfg)
    if not path.is_file():
        return "no repos.yaml (investigations run without code)"
    try:
        n = len(RepoCatalog.load(path).repos)
    except ConfigError:
        return "repo catalog invalid (see the repos.yaml error)"
    return f"{n} repo(s) in the code catalog"


def _github_repos(src: GitHubSourceConfig) -> tuple[list[str], list[str]]:
    """Read-check each configured repo (network); returns (lines, warnings)."""
    from firstline.connectors.github.issues import GitHubIssuesReader

    reader = GitHubIssuesReader(src)
    lines: list[str] = []
    warnings: list[str] = []
    for repo in src.repos:
        perms = reader.repo_permissions(repo)
        lines.append(f"repo {repo}: readable")
        if perms.get("push") or perms.get("maintain") or perms.get("admin"):
            warnings.append(
                f"the account behind the github token can push to {repo}; Firstline only"
                " reads: use a fine-grained token limited to Issues and Metadata"
                " read-only, or a read-only account"
            )
    return lines, warnings


def _capability(src: object) -> str:
    """Note capability for the most recently updated issue of the source (network)."""
    from firstline.config import JiraSourceConfig
    from firstline.connectors.base import NoteCapability
    from firstline.connectors.jira.reader import JiraReader
    from firstline.connectors.jira.writer import JiraNoteWriter

    assert isinstance(src, JiraSourceConfig)
    keys = JiraReader(src).poll(datetime.now(UTC) - timedelta(days=7))
    if not keys:
        return "no issues updated in the last 7 days; capability unknown"
    cap = JiraNoteWriter(src).capability(keys[-1])
    if cap == NoteCapability.UNSUPPORTED:
        return (
            f"{cap.value} on {keys[-1]}: internal notes will be refused"
            " (configure restricted_visibility for plain Jira projects)"
        )
    return f"{cap.value} (checked on {keys[-1]})"


# -- run -------------------------------------------------------------------------------


def _parse_stages(value: str | None) -> frozenset[str] | None:
    """`--stages`: a comma list of job stage names (None: every stage); exits 2 otherwise."""
    if value is None:
        return None
    names = [part.strip() for part in value.split(",") if part.strip()]
    unknown = [name for name in names if name not in STAGES]
    known = ", ".join(STAGES)
    if not names:
        typer.echo(f"error: --stages needs at least one stage name (stages: {known})")
        raise typer.Exit(2)
    if unknown:
        typer.echo(f"error: --stages: unknown stage {', '.join(unknown)} (stages: {known})")
        raise typer.Exit(2)
    return frozenset(names)


@app.command()
def run(
    config: Annotated[Path, typer.Option("--config", "-c")] = Path("firstline.yaml"),
    once: Annotated[bool, typer.Option(help="Poll and drain once, then exit.")] = False,
    stages: Annotated[
        str | None,
        typer.Option(
            "--stages",
            help=(
                "Comma list of the job stages this process works: triage, investigate,"
                " fix_spec, fix_build, fix_pr (default: all). Without triage it does not"
                " poll the sources. A second process with --stages fix_spec,fix_build,fix_pr"
                " keeps long builds from holding up triage."
            ),
        ),
    ] = None,
) -> None:
    """Poll the sources and work the queue (forever, or until idle with --once)."""
    only = _parse_stages(stages)
    cfg = _load_or_exit(config)
    try:
        application = build_app(cfg, redaction_secret=load_redaction_secret(warn=_err), stages=only)
    except ConfigError as exc:
        typer.echo(f"error: {exc}")
        raise typer.Exit(1) from None
    poll = polls_intake(only)
    if only is not None:
        shown = ",".join(name for name in STAGES if name in only)
        typer.echo(
            f"run: stages {shown}"
            + ("" if poll else " (no intake polling: triage is not among them)")
        )
        if only <= FIX_STAGES and not cfg.lanes.fix.enabled:
            typer.echo(
                "run: notice: lanes.fix is off: this process runs no fix job (fix_build and"
                " fix_pr jobs wait in the queue until the lane is on)"
            )
    interval = min((s.poll_every_seconds for s in cfg.sources), default=300)
    try:
        if once:
            n = application.run_until_idle()
            typer.echo(f"run: {n} job(s) processed")
            return
        while True:
            for intake in application.intake if poll else []:
                try:
                    intake.poll_once()
                except Exception as exc:  # a source outage must not stop the loop
                    _err(f"intake error: {type(exc).__name__}: {str(exc)[:200]}")
            try:
                application.drain()
            except Exception as exc:  # e.g. a locked database: log, keep the loop alive
                _err(f"worker error: {type(exc).__name__}: {str(exc)[:200]}")
            time.sleep(interval)
    except KeyboardInterrupt:
        typer.echo("stopped")
    finally:
        application.close()


# -- operator controls -----------------------------------------------------------------


@app.command()
def kill(
    state: Annotated[str, typer.Argument(help="on | off")],
    config: Annotated[Path, typer.Option("--config", "-c")] = Path("firstline.yaml"),
) -> None:
    """Turn the settings kill switch on or off (read by Writeback before every write)."""
    value = state.strip().lower()
    if value not in ("on", "off"):
        typer.echo("error: state must be 'on' or 'off'")
        raise typer.Exit(2)
    cfg = _load_or_exit(config)
    conn = open_db(cfg.store_path)
    try:
        settings = SettingsStore(conn)
        settings.set_kill_switch(value == "on", actor="cli")
        typer.echo(f"kill switch: {'on' if settings.kill_switch() else 'off'}")
        if cfg.safety.kill_switch:
            typer.echo(
                "note: safety.kill_switch is on in the config; writes stay capped and"
                " investigations stay off"
            )
    finally:
        conn.close()


@app.command("requeue-dead")
def requeue_dead(
    config: Annotated[Path, typer.Option("--config", "-c")] = Path("firstline.yaml"),
) -> None:
    """Return every dead-lettered job to the queue with a fresh attempt budget."""
    cfg = _load_or_exit(config)
    conn = open_db(cfg.store_path)
    try:
        n = JobQueue(conn).requeue_dead()
    finally:
        conn.close()
    typer.echo(f"requeued {n} dead job(s)")


# -- code ------------------------------------------------------------------------------


@code_app.command("sync")
def code_sync(
    config: Annotated[Path, typer.Option("--config", "-c")] = Path("firstline.yaml"),
    repo: Annotated[str | None, typer.Option("--repo", help="Sync only this repo.")] = None,
) -> None:
    """Fetch every repo in repos.yaml into its read-only local mirror."""
    from firstline.connectors.code.admin import catalog_path, sync_repos
    from firstline.ports.code import UnknownRepoError

    cfg = _load_or_exit(config)
    if not catalog_path(cfg).is_file():
        typer.echo(f"code sync: no repos.yaml in {cfg.context_pack}; nothing to sync")
        return
    try:
        results = sync_repos(cfg, repo)
    except (ConfigError, UnknownRepoError) as exc:
        typer.echo(f"error: {exc}")
        raise typer.Exit(1) from None
    for r in results:
        typer.echo(
            f"{r.name}: synced {(r.commit or '')[:12]}" if r.ok else f"{r.name}: error: {r.error}"
        )
    failed = sum(1 for r in results if not r.ok)
    typer.echo(f"code sync: {len(results) - failed} ok, {failed} failed")
    if failed:
        raise typer.Exit(1)


# -- replay ----------------------------------------------------------------------------


@app.command()
def replay(
    fixtures: Annotated[Path, typer.Argument(exists=True, file_okay=False)],
    config: Annotated[Path, typer.Option("--config", "-c")],
    script: Annotated[Path, typer.Option("--script", exists=True, dir_okay=False)],
    report: Annotated[Path | None, typer.Option("--report")] = None,
    db: Annotated[
        Path | None, typer.Option("--db", help="Keep the replay database at this new path.")
    ] = None,
) -> None:
    """Replay fixture tickets with a scripted model against a temporary database."""
    from firstline.replay import ReplayLeakError, run_replay

    cfg = _load_or_exit(config)
    if db is not None and db.exists():
        typer.echo(f"error: {db} exists")
        raise typer.Exit(1)
    secret = load_redaction_secret(warn=_err)
    with tempfile.TemporaryDirectory(prefix="firstline-replay-") as tmp:
        try:
            result = run_replay(
                cfg,
                fixtures,
                script,
                db_path=db if db is not None else Path(tmp) / "replay.db",
                redaction_secret=secret,
            )
        except ConfigError as exc:
            typer.echo(f"error: {exc}")
            raise typer.Exit(1) from None
        except ReplayLeakError as exc:
            typer.echo(f"error: report withheld: {exc}")
            raise typer.Exit(1) from None
    typer.echo(result.table)
    if report is not None:
        report.write_text(json.dumps(result.report, indent=2, sort_keys=True) + "\n")
        typer.echo(f"report: {report}")
    if not result.ok:
        raise typer.Exit(1)


# -- ui --------------------------------------------------------------------------------


@app.command()
def ui(
    config: Annotated[Path, typer.Option("--config", "-c")],
    db: Annotated[Path | None, typer.Option("--db", help="Database (default: store_path).")] = None,
    host: Annotated[str, typer.Option("--host")] = "127.0.0.1",
    port: Annotated[int, typer.Option("--port")] = 8765,
    reviewer: Annotated[str | None, typer.Option("--reviewer")] = None,
) -> None:
    """Serve the admin UI (needs the ui extra)."""
    import getpass

    from firstline.ui.net import check_ui_tokens, is_loopback, sanitize_reviewer

    cfg = _load_or_exit(config)
    token: str | None = None
    if cfg.ui.auth_token is not None:
        try:
            token = cfg.ui.auth_token.resolve("ui.auth_token").strip()
        except ConfigError as exc:
            typer.echo(f"error: {exc}")
            raise typer.Exit(1) from None
        if not token:
            typer.echo("error: ui.auth_token resolves to an empty value")
            raise typer.Exit(1)
    if token is None and not is_loopback(host):
        typer.echo(f"error: binding {host} needs ui.auth_token: env:NAME in the config")
        raise typer.Exit(2)
    users: dict[str, str] = {}
    for user_name, ref in cfg.ui.users.items():
        try:
            users[user_name] = ref.resolve(f"ui.users.{user_name}").strip()
        except ConfigError as exc:
            typer.echo(f"error: {exc}")
            raise typer.Exit(1) from None
    try:
        check_ui_tokens(token, users)
    except ValueError as exc:
        typer.echo(f"error: {exc}")
        raise typer.Exit(1) from None
    if db is not None and not db.exists():
        typer.echo(
            f"error: no database at {db} (create one with firstline replay --db {db}"
            " or run the engine first)"
        )
        raise typer.Exit(2)
    try:
        from firstline.ui.server import create_app, serve
    except ImportError:
        typer.echo("error: the admin UI needs the ui extra: pip install 'firstline[ui]'")
        raise typer.Exit(1) from None
    db_path = db if db is not None else cfg.store_path
    web = create_app(
        cfg,
        db_path=db_path,
        default_reviewer=sanitize_reviewer(reviewer or getpass.getuser()),
        token=token,
        users=users,
    )
    typer.echo(f"Firstline UI: http://{host}:{port}  (database {db_path})")
    serve(web, host=host, port=port)
