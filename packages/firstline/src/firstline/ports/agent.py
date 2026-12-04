"""The CodeAgent port: what the investigate lane asks of a code-investigation agent."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

from firstline.safety.redact import Redactor

# The effort levels the Claude Agent SDK accepts (its `EffortLevel`; a test keeps them equal).
AgentEffort = Literal["low", "medium", "high", "xhigh", "max"]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Evidence(_Model):
    kind: Literal["code", "log", "change", "kb", "ticket"]
    # "repo:path:Lstart-Lend", log query name + window, commit sha, KB doc id or ticket key.
    ref: str
    detail: str = Field(max_length=300)


class Finding(_Model):
    summary: str
    likely_cause: str
    confidence: Literal["low", "medium", "high"]
    evidence: list[Evidence] = Field(min_length=1, max_length=8)
    what_to_check: list[str] = Field(min_length=1, max_length=5)
    affected_area: str | None = None
    needs_engineering: bool


class ToolCallRecord(_Model):
    tool: str
    arg_shape: dict[str, str]
    result_chars: int
    allowed: bool
    reason: str | None = None


class ModelSpend(_Model):
    model: str
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    # True when the figures are the agent's own estimate (a count made before the provider
    # reported usage), not the provider's report.
    estimated: bool = False


class AgentRunInfo(_Model):
    """What every agent run reports, whatever it produced."""

    terminal: Literal["completed", "max_turns", "max_budget", "no_output", "aborted", "error"]
    sdk_cost_usd: Decimal | None = None
    spend: list[ModelSpend] = Field(default_factory=lambda: [])
    turns: int = 0
    tool_calls: list[ToolCallRecord] = Field(default_factory=lambda: [])
    error: str | None = None
    # Whether the agent ran with its OS sandbox configured (None: the agent has no sandbox).
    sandbox_active: bool | None = None
    # False only when the agent can prove no model request was made (it never launched, or
    # never handed over the prompt): the run is then not charged.
    started: bool = True
    # True when `spend` is the whole run's usage (every model request is in it): the ledger
    # then settles at its priced sum, zero included, with no full-reservation fallback.
    spend_complete: bool = False
    # With `started=False`: the provider was unavailable, so the job retries later instead of
    # skipping the run.
    retryable: bool = False


class AgentResult(AgentRunInfo):
    finding: Finding | None = None


class AgentLimits(_Model):
    model: str
    effort: AgentEffort
    max_turns: int
    max_tool_calls: int
    max_budget_usd: Decimal
    max_tool_result_chars: int = 20000
    # Hard wall-clock cap on one run, kept under the 900 s investigate lease.
    max_wall_seconds: int = 840
    # Hard cap on the run's own priced spend, for agents that price their own usage (None: the
    # agent has no spend cap of its own beyond max_budget_usd).
    max_spend_usd: Decimal | None = None


class ToolError(Exception):
    """A tool could not answer. Its message is shown to the model, so it is fixed text or
    built only from config values: never the model's own arguments, a backend's error text or
    a secret. `retryable` says whether calling again later may help."""

    def __init__(self, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.retryable = retryable


class AgentTools(Protocol):
    """The in-process tools an agent may call. A method that cannot answer raises `ToolError`
    (the adapter shows its message as an error result); any other exception is a bug, and the
    model only sees its type."""

    def summarize_logs(self, query_name: str, args: dict[str, str], window_hours: int) -> str: ...

    def recent_changes(
        self, repo: str, path: str | None, since_days: int
    ) -> list[tuple[str, str, str]]:
        """Return (sha, date, subject) tuples."""
        ...

    def kb_search(self, query: str) -> str: ...

    def similar_tickets(self) -> str: ...


@dataclass(frozen=True)
class InvestigationRequest:
    run_id: str
    # Stable identity of the case being investigated (survives retries and new run_ids);
    # scripted agents key on this, not on run_id.
    case_key: str
    case_text: str  # redacted, escaped
    triage_summary: str
    snapshot_root: Path
    repos: list[str]
    log_queries: list[str]
    redactor: Redactor
    tools: AgentTools
    limits: AgentLimits
    # Returns False when the run must stop (lease lost or kill switch on).
    checkpoint: Callable[[], bool]


class PlannedChange(_Model):
    path: str  # repo-relative
    action: Literal["modify", "create"]
    what: str = Field(max_length=300)


class FixSpec(_Model):
    title: str = Field(min_length=1, max_length=72)  # becomes the PR title
    problem: str = Field(max_length=600)
    change: list[PlannedChange] = Field(min_length=1, max_length=50)
    tests: list[str] = Field(min_length=1, max_length=5)
    risks: list[str] = Field(default_factory=lambda: [], max_length=5)
    out_of_scope: list[str] = Field(default_factory=lambda: [], max_length=5)


class BuildReport(_Model):
    summary: str = Field(max_length=600)  # becomes part of the PR body
    tests_added: list[str] = Field(default_factory=lambda: [], max_length=10)
    notes_for_reviewer: list[str] = Field(default_factory=lambda: [], max_length=5)


class SpecResult(AgentRunInfo):
    spec: FixSpec | None = None


class BuildResult(AgentRunInfo):
    report: BuildReport | None = None


class FixTools(Protocol):
    """The build agent's in-process tools. A method that cannot answer raises `ToolError`."""

    def edit_file(self, path: str, old_text: str, new_text: str) -> str: ...

    def create_file(self, path: str, content: str) -> str: ...

    def run_tests(self) -> str: ...

    def view_diff(self) -> str: ...


@dataclass(frozen=True)
class SpecRequest:
    run_id: str
    case_key: str
    case_text: str  # redacted, escaped
    triage_summary: str
    finding_text: str
    snapshot_root: Path
    repo: str
    # The same four MCP tools as investigate: the one repo (as a list) and the log query names.
    repos: list[str]
    log_queries: list[str]
    redactor: Redactor
    tools: AgentTools
    limits: AgentLimits
    # Returns False when the run must stop (lease lost or kill switch on).
    checkpoint: Callable[[], bool]


@dataclass(frozen=True)
class BuildRequest:
    run_id: str
    case_key: str
    spec_text: str  # the approved spec; the build agent never sees ticket text
    evidence_text: str  # the finding's code evidence
    scratch_root: Path
    repo: str
    redactor: Redactor
    tools: FixTools
    limits: AgentLimits
    checkpoint: Callable[[], bool]


class FixAgent(Protocol):
    def draft_spec(self, req: SpecRequest) -> SpecResult: ...

    def build_fix(self, req: BuildRequest) -> BuildResult: ...


class CodeAgent(FixAgent, Protocol):
    """One agent for investigate, fix-spec drafting and fix building. `backend` and `provider`
    are recorded in the run output (`provider` is None when the backend has no provider)."""

    backend: str
    provider: str | None

    def investigate(self, req: InvestigationRequest) -> AgentResult: ...
