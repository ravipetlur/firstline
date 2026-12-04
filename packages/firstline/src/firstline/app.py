"""Wiring: build the intake, worker and the single Writeback from a config.

One `bot_account_ids` set (configured sources plus any extra ids, e.g. the fake source's bot
in replay) is handed to Intake, Worker and Writeback, so all three agree on which comments
are Firstline's own. Writeback gets its own connection to the same SQLite file, as it would
in production.

The investigate stage gets the code reader (snapshots and recent changes, over the local
mirrors of the repos in the pack's `repos.yaml`) and, when `logs:` is configured, the named log
source. The lane and the engine only see them as `firstline.ports` types.

The fix lane (`lanes.fix.enabled`, which needs investigate) adds the `fix_spec`, `fix_build` and
`fix_pr` stages over the same code reader and tools, a container test runner and the GitHub code
host behind Writeback. The code host is built on the first draft PR that leaves `shadow`, so its
tokens are read only then.

Every agent lane runs on the backend `code_agent.backend` picks (`build_code_agent`): `local`,
Firstline's own loop, with one instance for every lane; or `claude_sdk`, a Claude SDK agent on
each lane's own Anthropic key (`sdk_key_ref`), shared by lanes whose keys are the same.
"""

from __future__ import annotations

import logging
import os
import secrets
import socket
import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from firstline.actions.writeback import LazyCodeHost, Writeback
from firstline.autonomy import ActionKind, Mode
from firstline.case import Case
from firstline.config import (
    ConfigError,
    FirstlineConfig,
    GitHubSourceConfig,
    JiraSourceConfig,
    SecretRef,
    code_agent_base_url,
    code_agent_key_ref,
    code_agent_provider,
)
from firstline.connectors.base import NoteWriter, Notifier, TicketReader
from firstline.engine.fix_build_job import FixBuildJob
from firstline.engine.fix_spec_job import FixSpecJob
from firstline.engine.intake import Intake
from firstline.engine.investigate_job import InvestigateJob
from firstline.engine.investigate_tools import tools_factory
from firstline.engine.worker import TRIAGE, Worker
from firstline.lanes.assist import AssistLane
from firstline.lanes.base import ContextPack, Lane
from firstline.lanes.investigate import RepoEntry
from firstline.lanes.rules import RuleSet
from firstline.lanes.triage import TriageLane
from firstline.llm.gateway import LLMGateway
from firstline.llm.ledger import Ledger
from firstline.llm.pricing import Pricing
from firstline.llm.types import Provider, UnknownModelError
from firstline.ports.agent import AgentTools, CodeAgent
from firstline.ports.code import SnapshotExporter
from firstline.ports.codehost import CodeHostWriter
from firstline.ports.logs import LogSource
from firstline.ports.tests import TestRunner
from firstline.safety.redact import Redactor
from firstline.store import JobQueue, RunStore, SettingsStore, open_db
from firstline.store.fixes import FixStore
from firstline.tools.kb import MarkdownKB
from firstline.tools.similar import SimilarIndex

if TYPE_CHECKING:
    from firstline.connectors.code.catalog import FixRepoSpec, RepoCatalog, RepoSpec
    from firstline.connectors.code.guarded import GuardedCodeReader
    from firstline.connectors.container import ContainerTestRunner

log = logging.getLogger(__name__)

REDACTION_KEY_ENV = "FIRSTLINE_REDACTION_KEY"

Sources = dict[str, tuple[TicketReader, NoteWriter | None]]


def load_redaction_secret(warn: Callable[[str], None] = log.warning) -> bytes:
    """The HMAC key for redaction placeholders: env FIRSTLINE_REDACTION_KEY, else random."""
    value = os.environ.get(REDACTION_KEY_ENV, "")
    if value:
        return value.encode("utf-8")
    warn(
        f"{REDACTION_KEY_ENV} is not set; using a random per-process redaction key "
        "(placeholders will differ between runs)"
    )
    return secrets.token_bytes(32)


def resolve_paths(cfg: FirstlineConfig, base: Path) -> FirstlineConfig:
    """Relative `context_pack`, `store_path`, `code.mirror_dir` resolve against the config dir."""
    base = Path(base).resolve()

    def fix(p: Path) -> Path:
        return p if p.is_absolute() else (base / p).resolve()

    code = cfg.code
    if code.mirror_dir is not None:
        code = code.model_copy(update={"mirror_dir": fix(code.mirror_dir)})
    return cfg.model_copy(
        update={
            "context_pack": fix(cfg.context_pack),
            "store_path": fix(cfg.store_path),
            "code": code,
        }
    )


def polls_intake(stages: frozenset[str] | None) -> bool:
    """Whether a process working `stages` polls the sources: intake only feeds triage."""
    return stages is None or TRIAGE in stages


@dataclass
class App:
    conn: sqlite3.Connection
    writeback_conn: sqlite3.Connection
    settings: SettingsStore
    queue: JobQueue
    intake: list[Intake]
    worker: Worker
    writeback: Writeback
    ledger: Ledger
    bot_account_ids: frozenset[str]
    investigate: InvestigateJob | None = None
    fix_spec: FixSpecJob | None = None
    fix_build: FixBuildJob | None = None
    fixes: FixStore | None = None
    stages: frozenset[str] | None = None  # the job stages this process works (None: all)
    _closed: bool = field(default=False, repr=False)

    @property
    def polls_intake(self) -> bool:
        return polls_intake(self.stages)

    def drain(self) -> int:
        """Run the worker until the queue is empty; return how many jobs it took."""
        n = 0
        while self.worker.run_once():
            n += 1
        return n

    def run_until_idle(self, *, max_rounds: int = 100) -> int:
        """Poll every intake and drain the queue until a round finds nothing new."""
        total = 0
        for _ in range(max_rounds):
            new = sum(i.poll_once() for i in self.intake) if self.polls_intake else 0
            worked = self.drain()
            total += worked
            if new == 0 and worked == 0:
                return total
        raise RuntimeError(f"not idle after {max_rounds} rounds")

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self.writeback_conn.close()
            self.conn.close()


def _default_sources(cfg: FirstlineConfig) -> Sources:
    from firstline.connectors.github.issues import GitHubIssuesReader
    from firstline.connectors.jira.reader import JiraReader
    from firstline.connectors.jira.writer import JiraNoteWriter

    out: Sources = {}
    for src in cfg.sources:
        pair: tuple[TicketReader, NoteWriter | None]
        if isinstance(src, GitHubSourceConfig):
            pair = (GitHubIssuesReader(src), None)  # GitHub comments are public: no writer
        else:
            pair = (JiraReader(src), JiraNoteWriter(src))
        if pair[0].source in out:
            raise ConfigError("Phase 0 supports one source of each type")
        out[pair[0].source] = pair
    return out


def _default_notifier(cfg: FirstlineConfig) -> Notifier | None:
    if not cfg.notify:
        return None
    from firstline.connectors.slack import SlackNotifier

    return SlackNotifier(cfg.notify[0].token.resolve("slack token"))


def _lanes(
    cfg: FirstlineConfig,
    pack: ContextPack,
    index: SimilarIndex | None,
    rule_timeout_s: float | None = None,
) -> list[Lane]:
    lanes: list[Lane] = []
    model = cfg.llm.model
    if cfg.lanes.triage.enabled:
        assert index is not None
        rules = RuleSet.from_yaml(pack.routing_rules) if pack.routing_rules.is_file() else RuleSet()
        lanes.append(
            TriageLane(
                rules,
                index,
                model=model,
                effort=cfg.llm.effort.get("triage", "low"),
                rule_timeout_s=rule_timeout_s,
            )
        )
    if cfg.lanes.assist.enabled:
        lanes.append(
            AssistLane(
                MarkdownKB(pack.kb_dir), model=model, effort=cfg.llm.effort.get("assist", "medium")
            )
        )
    return lanes


ANTHROPIC_KEY_ENV = "ANTHROPIC_API_KEY"

AgentLane = Literal["investigate", "fix"]


def sdk_key_ref(cfg: FirstlineConfig, lane: AgentLane) -> SecretRef:
    """The Anthropic key a lane's Claude SDK agent uses, even when `llm.provider` is another one.

    The lane's own `api_key` (`lanes.investigate.api_key`, `lanes.fix.api_key`) when set; else
    `llm.api_key` when the provider is anthropic (it defaults to env:ANTHROPIC_API_KEY); else
    env:ANTHROPIC_API_KEY.
    """
    own = cfg.lanes.investigate.api_key if lane == "investigate" else cfg.lanes.fix.api_key
    if own is not None:
        return own
    if cfg.llm.provider == "anthropic" and cfg.llm.api_key is not None:
        return cfg.llm.api_key
    return SecretRef(f"env:{ANTHROPIC_KEY_ENV}")


def build_code_agent(cfg: FirstlineConfig, pricing: Pricing, *, lane: AgentLane) -> CodeAgent:
    """The agent for one agent lane, as `code_agent.backend` picks it.

    `claude_sdk`: a Claude SDK agent on the lane's own Anthropic key (`sdk_key_ref`). `local`:
    Firstline's own loop on the provider the `code_agent` settings resolve to (the same for
    every lane). A key that does not resolve, or a missing extra, is a ConfigError.
    """
    if cfg.code_agent.backend == "claude_sdk":
        key = sdk_key_ref(cfg, lane).resolve(f"lanes.{lane} (needs an Anthropic key)")
        try:
            from firstline.agents.claude_sdk import ClaudeSdkAgent
        except ImportError:
            raise ConfigError(
                f"lanes.{lane}: claude-agent-sdk not installed (uv sync --extra claude-sdk)"
            ) from None
        return ClaudeSdkAgent(key)
    from firstline.agents.local.agent import LocalAgent
    from firstline.llm.registry import build_tool_provider

    name = code_agent_provider(cfg)
    key = code_agent_key_ref(cfg).resolve(f"code_agent provider {name}")
    return LocalAgent(build_tool_provider(name, key, code_agent_base_url(cfg)), pricing)


def _agent_identity(cfg: FirstlineConfig, lane: AgentLane) -> tuple[str, str]:
    """Lanes with the same backend and key reference share one agent instance: always with
    `local` (one provider for every lane); with `claude_sdk`, when the lanes' keys are equal."""
    backend = cfg.code_agent.backend
    ref = code_agent_key_ref(cfg) if backend == "local" else sdk_key_ref(cfg, lane)
    return backend, str(ref)


def _lane_agents(
    cfg: FirstlineConfig,
    pricing: Pricing,
    *,
    injected: CodeAgent | None,
    fix_injected: CodeAgent | None,
) -> dict[AgentLane, CodeAgent]:
    """The agent of each enabled agent lane, built before any database opens.

    `injected` (replay and tests) takes the place of the agent the investigate lane would get,
    so every lane that would share that agent gets it; with `claude_sdk` and a fix lane key of
    its own, the fix lane still builds its own agent. `fix_injected` is the fix lane's agent.
    """
    shared: dict[tuple[str, str], CodeAgent] = {}
    if injected is not None:
        shared[_agent_identity(cfg, "investigate")] = injected
    agents: dict[AgentLane, CodeAgent] = {}
    enabled: dict[AgentLane, bool] = {
        "investigate": cfg.lanes.investigate.enabled,
        "fix": cfg.lanes.fix.enabled,
    }
    for lane, on in enabled.items():
        if not on:
            continue
        if lane == "fix" and fix_injected is not None:
            agents[lane] = fix_injected
            continue
        identity = _agent_identity(cfg, lane)
        if identity not in shared:
            shared[identity] = build_code_agent(cfg, pricing, lane=lane)
        agents[lane] = shared[identity]
    return agents


def repo_entries(catalog: RepoCatalog) -> list[RepoEntry]:
    """The lane's view of each catalog repo: what repo selection needs, nothing else."""
    try:
        return [
            RepoEntry(
                name=spec.name,
                description=spec.description,
                default_branch=spec.default_branch,
                match=spec.match,
            )
            for spec in catalog.repos
        ]
    except ValueError as exc:  # a catalog name the snapshot directory cannot use
        raise ConfigError(f"repos.yaml: {exc}") from None


@dataclass
class _InvestigateParts:
    agent: CodeAgent
    exporter: SnapshotExporter | None
    repos: list[RepoEntry]
    tools_factory: Callable[[Case, Redactor], AgentTools]
    log_query_names: list[str]
    reader: GuardedCodeReader | None  # the code reader behind `exporter` (the fix lane's too)


def _investigate_parts(
    cfg: FirstlineConfig,
    pack: ContextPack,
    pricing: Pricing,
    secret: bytes,
    index: SimilarIndex | None,
    agent: CodeAgent,
    code_reader: GuardedCodeReader | None,
) -> _InvestigateParts:
    """Everything the investigate stage needs that can fail, built before any database opens.

    `agent` is the lane's agent (`_lane_agents`). `code_reader` replaces the reader over the
    local mirrors (replay and tests); without one, `open_code_reader` builds it from the pack's
    `repos.yaml`, or there is none (no file: the stage runs without repos). A mirror that was
    never synced is not an error here: a run that selects that repo records it as skipped.
    """
    try:
        pricing.rates(cfg.lanes.investigate.model)
    except UnknownModelError as exc:
        raise ConfigError(f"lanes.investigate: {exc}") from exc
    if code_reader is None:
        from firstline.connectors.code import open_code_reader

        code_reader = open_code_reader(cfg, redaction_secret=secret)
    repos = repo_entries(code_reader.catalog) if code_reader is not None else []
    logs: LogSource | None = None
    if cfg.logs is not None:
        from firstline.connectors.logs import NamedLogSource

        logs = NamedLogSource(cfg.logs)
    factory = tools_factory(
        kb=MarkdownKB(pack.kb_dir),
        index=index,
        code=code_reader,
        logs=logs,
        logs_cfg=cfg.logs,
    )
    names = list(cfg.logs.queries) if cfg.logs is not None else []
    return _InvestigateParts(agent, code_reader, repos, factory, names, code_reader)


def fix_repo_specs(catalog: RepoCatalog) -> dict[str, FixRepoSpec]:
    """The catalog's fix repos (those with a `fix:` block), by name."""
    return {spec.name: spec.fix for spec in catalog.repos if spec.fix is not None}


def fix_test_runner(
    cfg: FirstlineConfig, fix_repos: Mapping[str, FixRepoSpec]
) -> ContainerTestRunner:
    """The container test runner for the fix repos, as `lanes.fix.container` configures it."""
    from firstline.connectors.container import ContainerTestRunner

    fix = cfg.lanes.fix
    return ContainerTestRunner(
        fix.container.runtime,
        fix_repos,
        memory=fix.container.memory,
        cpus=fix.container.cpus,
        pids=fix.container.pids,
        max_output_chars=fix.max_test_output_chars,
    )


@dataclass
class _FixParts:
    agent: CodeAgent
    reader: GuardedCodeReader
    repos: dict[str, RepoSpec]
    fix_repos: dict[str, FixRepoSpec]
    runner: TestRunner
    code_host: CodeHostWriter


def _fix_parts(
    cfg: FirstlineConfig,
    pricing: Pricing,
    reader: GuardedCodeReader | None,
    agent: CodeAgent,
    test_runner: TestRunner | None,
    code_host: CodeHostWriter | None,
) -> _FixParts:
    """Everything the fix stages need that can fail, built before any database opens.

    `reader` is the investigate stage's code reader; the lane needs one (a `repos.yaml`).
    `agent` is the lane's agent (`_lane_agents`). The GitHub code host (unless injected) is
    built on its first call (`LazyCodeHost`)."""
    fix = cfg.lanes.fix
    try:
        pricing.rates(fix.model)
    except UnknownModelError as exc:
        raise ConfigError(f"lanes.fix: {exc}") from exc
    if reader is None:
        raise ConfigError(
            "lanes.fix: needs repos.yaml in the context pack (it fixes only repos with a"
            " fix: block)"
        )
    if fix.github is None:  # the config validator requires it; kept for the type checker
        raise ConfigError("lanes.fix needs lanes.fix.github")
    repos = {spec.name: spec for spec in reader.catalog.repos}
    fix_repos = fix_repo_specs(reader.catalog)
    runner = test_runner if test_runner is not None else fix_test_runner(cfg, fix_repos)
    if code_host is None:
        from firstline.connectors.github.code import GitHubCodeHost

        github, real = fix.github, reader
        code_host = LazyCodeHost(
            lambda: GitHubCodeHost.from_config(github, real, fix_repos=fix_repos)
        )
    return _FixParts(agent, reader, repos, fix_repos, runner, code_host)


def _initial_lookback(cfg: FirstlineConfig, source: str) -> timedelta:
    """The configured first-poll lookback for a source (by type; injected sources such as the
    fake one follow the first configured source)."""
    by_type = {s.type: s.initial_lookback_hours for s in cfg.sources}
    hours = by_type.get(source)
    if hours is None:
        hours = cfg.sources[0].initial_lookback_hours if cfg.sources else 24
    return timedelta(hours=hours)


def build_app(
    cfg: FirstlineConfig,
    *,
    provider: Provider | None = None,
    sources: Sources | None = None,
    notifier: Notifier | None = None,
    corpus: list[Case] | None = None,
    extra_bot_ids: frozenset[str] = frozenset(),
    redaction_secret: bytes | None = None,
    backfill: bool = False,
    code_agent: CodeAgent | None = None,
    code_reader: GuardedCodeReader | None = None,
    rule_timeout_s: float | None = None,
    fix_agent: CodeAgent | None = None,
    code_host: CodeHostWriter | None = None,
    test_runner: TestRunner | None = None,
    stages: frozenset[str] | None = None,
) -> App:
    """Build the whole pipeline. `cfg` paths should already be resolved (`resolve_paths`).

    Intake's first poll looks back the source's `initial_lookback_hours`; `backfill=True`
    (offline replay only) polls from the epoch instead. `code_agent` replaces the agent
    `code_agent.backend` would build, for every agent lane that would share it (all of them,
    except a fix lane with its own key on the `claude_sdk` backend), and `code_reader` the
    mirror-backed code reader (replay and tests). `rule_timeout_s` bounds each routing-rule
    regex search (None: the live default, `lanes.rules.MATCH_TIMEOUT_S`; replay passes a
    looser one). `fix_agent`, `code_host` and `test_runner` replace the fix lane's agent,
    GitHub code host and container runner; they are used only when `lanes.fix.enabled`.
    `stages` limits the worker to those job stages (`firstline run --stages`; None: every
    stage).
    """
    if not cfg.context_pack.is_dir():
        raise ConfigError(f"context pack not found: {cfg.context_pack}")
    pricing = Pricing.load(cfg.llm.pricing)
    try:
        pricing.rates(cfg.llm.model)  # fail closed before anything runs
    except UnknownModelError as exc:
        raise ConfigError(str(exc)) from exc
    secret = redaction_secret if redaction_secret is not None else load_redaction_secret()
    if sources is None:
        sources = _default_sources(cfg)
    if notifier is None:
        notifier = _default_notifier(cfg)
    if provider is None:
        from firstline.llm.registry import build_provider

        provider = build_provider(cfg.llm)

    bots = frozenset(b for s in cfg.sources for b in s.bot_account_ids) | extra_bot_ids
    allowed_hosts = frozenset(
        s.site.host for s in cfg.sources if isinstance(s, JiraSourceConfig) and s.site.host
    )
    autonomy: dict[ActionKind, Mode] = dict(cfg.autonomy)
    if cfg.safety.kill_switch:  # caps the config table only; UI overrides are capped by Writeback
        autonomy = {k: min(m, Mode.SHADOW) for k, m in autonomy.items()}

    pack = ContextPack(cfg.context_pack)
    inv_cfg = cfg.lanes.investigate
    index = (
        SimilarIndex.build(corpus or [], redaction_secret=secret)
        if cfg.lanes.triage.enabled or inv_cfg.enabled
        else None
    )
    lanes = _lanes(cfg, pack, index, rule_timeout_s)
    agents = _lane_agents(cfg, pricing, injected=code_agent, fix_injected=fix_agent)
    inv = (
        _investigate_parts(cfg, pack, pricing, secret, index, agents["investigate"], code_reader)
        if inv_cfg.enabled
        else None
    )
    fix_cfg = cfg.lanes.fix
    fix = (
        _fix_parts(
            cfg,
            pricing,
            inv.reader if inv is not None else None,
            agents["fix"],
            test_runner,
            code_host,
        )
        if fix_cfg.enabled
        else None
    )

    conn = open_db(cfg.store_path)
    wb_conn = open_db(cfg.store_path)
    try:
        queue = JobQueue(conn)
        settings = SettingsStore(conn)
        ledger = Ledger(conn, cfg.llm.budget)
        readers = {name: reader for name, (reader, _) in sources.items()}
        runs = RunStore(conn)
        investigate = (
            InvestigateJob(
                queue=queue,
                runs=runs,
                ledger=ledger,
                pricing=pricing,
                agent=inv.agent,
                exporter=inv.exporter,
                tools_factory=inv.tools_factory,
                repos=inv.repos,
                cfg=inv_cfg,
                settings_conn=conn,
                log_query_names=inv.log_query_names,
                config_kill_switch=cfg.safety.kill_switch,
                bot_account_ids=bots,
                slack_configured=notifier is not None and bool(cfg.notify),
            )
            if inv is not None
            else None
        )
        fixes = FixStore(conn) if fix is not None else None
        fix_spec: FixSpecJob | None = None
        fix_build: FixBuildJob | None = None
        if fix is not None and inv is not None:
            assert fixes is not None
            fix_spec = FixSpecJob(
                queue=queue,
                runs=runs,
                ledger=ledger,
                pricing=pricing,
                agent=fix.agent,
                exporter=fix.reader,
                real=fix.reader,
                tools_factory=inv.tools_factory,
                repos=fix.repos,
                cfg=fix_cfg,
                fixes=fixes,
                settings_conn=conn,
                draft_pr_mode=autonomy[ActionKind.DRAFT_PR],
                log_query_names=inv.log_query_names,
                allowed_hosts=allowed_hosts,
                config_kill_switch=cfg.safety.kill_switch,
                bot_account_ids=bots,
                slack_configured=notifier is not None and bool(cfg.notify),
            )
            fix_build = FixBuildJob(
                queue=queue,
                runs=runs,
                ledger=ledger,
                pricing=pricing,
                agent=fix.agent,
                exporter=fix.reader,
                real=fix.reader,
                runner=fix.runner,
                repos=fix.repos,
                cfg=fix_cfg,
                fixes=fixes,
                settings_conn=conn,
                draft_pr_mode=autonomy[ActionKind.DRAFT_PR],
                config_kill_switch=cfg.safety.kill_switch,
                max_binary_bytes=fix.reader.limits.max_file_bytes,
            )
        worker = Worker(
            queue=queue,
            runs=runs,
            readers=readers,
            lanes=lanes,
            writeback=None,
            gateway=LLMGateway(provider, ledger, pricing),
            pack=pack,
            redactor_secret=secret,
            worker_id=f"{socket.gethostname()}-{os.getpid()}",
            bot_account_ids=bots,
            ledger=ledger,
            conn=conn,
            allowed_hosts=allowed_hosts,
            investigate=investigate,
            fix_spec=fix_spec,
            fix_build=fix_build,
            fixes=fixes,
            stages=stages,
        )
        writeback = Writeback(
            wb_conn,
            settings=SettingsStore(wb_conn),
            queue=JobQueue(wb_conn),
            autonomy=autonomy,
            readers=readers,
            note_writers={name: w for name, (_, w) in sources.items() if w is not None},
            notifier=notifier,
            slack_channel=cfg.notify[0].channel if cfg.notify else None,
            bot_account_ids=bots,
            originals=worker.originals,
            allowed_hosts=allowed_hosts,
            config_kill_switch=cfg.safety.kill_switch,
            code_host=fix.code_host if fix is not None else None,
            fix_repos=fix.fix_repos if fix is not None else None,
            fixes=FixStore(wb_conn) if fix is not None else None,
            approvers=frozenset(fix_cfg.approvers) if fix is not None else frozenset(),
            bars=cfg.promotion.bars,
        )
        worker.writeback = writeback
        intake = [
            Intake(
                reader,
                queue,
                settings,
                bot_account_ids=bots,
                initial_lookback=None if backfill else _initial_lookback(cfg, name),
            )
            for name, reader in readers.items()
        ]
    except BaseException:
        wb_conn.close()
        conn.close()
        raise
    return App(
        conn=conn,
        writeback_conn=wb_conn,
        settings=settings,
        queue=queue,
        intake=intake,
        worker=worker,
        writeback=writeback,
        ledger=ledger,
        bot_account_ids=bots,
        investigate=investigate,
        fix_spec=fix_spec,
        fix_build=fix_build,
        fixes=fixes,
        stages=stages,
    )
