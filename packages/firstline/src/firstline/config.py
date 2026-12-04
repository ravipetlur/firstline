"""Configuration models and loader. Secrets are `env:NAME` references resolved lazily."""

from __future__ import annotations

import os
import re
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any, Literal, Self

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Discriminator,
    Field,
    GetCoreSchemaHandler,
    HttpUrl,
    Tag,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic_core import core_schema

from firstline.autonomy import ActionKind, Mode
from firstline.ports.agent import AgentEffort
from firstline.safety.logquery import (
    TENANT,
    check_value,
    json_placeholders,
    text_placeholders,
)


class ConfigError(Exception):
    """Raised for any invalid or unusable configuration."""


_SECRET_RE = re.compile(r"^env:([A-Za-z_][A-Za-z0-9_]*)$")


class SecretRef(str):
    """A reference of the form `env:NAME`; `.resolve()` reads the environment lazily."""

    __slots__ = ()

    @property
    def env_name(self) -> str:
        return self[len("env:") :]

    def resolve(self, what: str = "secret") -> str:
        name = self.env_name
        try:
            return os.environ[name]
        except KeyError:
            raise ConfigError(f"missing env var {name} for {what}") from None

    @classmethod
    def __get_pydantic_core_schema__(
        cls, source_type: Any, handler: GetCoreSchemaHandler
    ) -> core_schema.CoreSchema:
        def validate(value: str) -> SecretRef:
            if not _SECRET_RE.fullmatch(value):
                raise ValueError("must look like env:NAME")
            return cls(value)

        return core_schema.no_info_after_validator_function(
            validate, core_schema.str_schema(), serialization=core_schema.to_string_ser_schema()
        )


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ModelPrice(_Model):
    """USD per million tokens."""

    input: Decimal = Field(ge=0)
    output: Decimal = Field(ge=0)
    cache_read: Decimal = Field(default=Decimal(0), ge=0)
    cache_write: Decimal = Field(default=Decimal(0), ge=0)


class BudgetConfig(_Model):
    per_run_usd: Decimal = Field(default=Decimal(8), gt=0)
    per_day_usd: Decimal = Field(default=Decimal(40), gt=0)
    per_month_usd: Decimal = Field(default=Decimal(1000), gt=0)
    mode: Literal["alert", "enforce"] = "enforce"


_DEFAULT_KEY_ENV = {
    "anthropic": "ANTHROPIC_API_KEY",
    "openai": "OPENAI_API_KEY",
    "gemini": "GEMINI_API_KEY",
}


class LLMConfig(_Model):
    provider: Literal["anthropic", "openai", "gemini"] = "anthropic"
    model: str = "claude-opus-5-5"
    api_key: SecretRef | None = None
    base_url: HttpUrl | None = None
    effort: dict[str, Literal["low", "medium", "high"]] = {"triage": "low", "assist": "medium"}
    pricing: dict[str, ModelPrice] = {}
    budget: BudgetConfig = BudgetConfig()

    @model_validator(mode="after")
    def _provider_rules(self) -> Self:
        if self.base_url is not None and self.provider != "openai":
            raise ValueError("base_url is only supported for provider 'openai'")
        if self.api_key is None:
            self.api_key = SecretRef(f"env:{_DEFAULT_KEY_ENV[self.provider]}")
        return self


class VisibilityConfig(_Model):
    """Comment visibility restriction used for internal notes on plain Jira projects."""

    type: Literal["role", "group"]
    value: str


class JiraSourceConfig(_Model):
    type: Literal["jira"] = "jira"
    site: HttpUrl
    email: str
    token: SecretRef
    projects: list[str]
    poll_every_seconds: int = Field(default=300, ge=1)
    # First poll with no stored cursor looks back this far (0 = from now). Backfill of older
    # tickets is an offline `replay` job, never the live poller.
    initial_lookback_hours: int = Field(default=24, ge=0, le=720)  # at most 30 days
    bot_account_ids: list[str] = []
    restricted_visibility: VisibilityConfig | None = None


# `owner/name`; rejects `.`/`..` names and anything that could alter the API path.
GITHUB_REPO_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/(?!\.{1,2}$)[A-Za-z0-9._-]{1,100}")


# Reviewer and `ui.users` names. `firstline.ui.net` re-exports it (config cannot import the UI).
REVIEWER_RE = re.compile(r"[A-Za-z0-9._-]{1,32}")


class GitHubSourceConfig(_Model):
    type: Literal["github"] = "github"
    api_url: HttpUrl = HttpUrl("https://api.github.com")
    web_url: HttpUrl = HttpUrl("https://github.com")
    token: SecretRef
    repos: list[str] = Field(min_length=1)
    poll_every_seconds: int = Field(default=300, ge=1)
    # First poll with no stored cursor looks back this far (0 = from now).
    initial_lookback_hours: int = Field(default=24, ge=0, le=720)  # at most 30 days
    bot_account_ids: list[str] = []

    @field_validator("repos")
    @classmethod
    def _valid_repos(cls, v: list[str]) -> list[str]:
        seen: set[str] = set()
        for repo in v:
            if not GITHUB_REPO_RE.fullmatch(repo):
                raise ValueError(f"github repo must look like owner/name, got {repo!r}")
            if repo.casefold() in seen:
                raise ValueError(f"github repo listed twice (case-insensitive): {repo!r}")
            seen.add(repo.casefold())
        return v

    @field_validator("bot_account_ids")
    @classmethod
    def _numeric_bot_ids(cls, v: list[str]) -> list[str]:
        for bot_id in v:
            if not re.fullmatch(r"[0-9]+", bot_id):
                raise ValueError(
                    "github bot_account_ids are numeric user ids (GET /users/<login> shows id)"
                )
        return v

    @field_validator("api_url", "web_url")
    @classmethod
    def _https_only(cls, v: HttpUrl) -> HttpUrl:
        if v.scheme != "https":
            raise ValueError("github urls must use https")
        return v


def _source_tag(value: Any) -> str:
    """Union discriminator: the `type` of a mapping or model; a missing `type` means jira."""
    if isinstance(value, dict):
        return str(value.get("type", "jira"))  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType]
    return str(getattr(value, "type", "jira"))


SourceConfig = Annotated[
    Annotated[JiraSourceConfig, Tag("jira")] | Annotated[GitHubSourceConfig, Tag("github")],
    Discriminator(_source_tag),
]


class SlackConfig(_Model):
    type: Literal["slack"] = "slack"
    token: SecretRef
    channel: str


class LaneToggle(_Model):
    enabled: bool = True


# Triage's routes (lanes.rules.Route; config cannot import the lanes, a test keeps them equal).
TriageRoute = Literal["support", "bug", "feature", "spam", "duplicate"]


class InvestigateConfig(_Model):
    enabled: bool = False  # opt in
    # The lane's own Anthropic key. None: llm.api_key when llm.provider is anthropic, else
    # env:ANTHROPIC_API_KEY. Lets investigate use a key whose organization does not use
    # server-managed Claude Code settings while triage stays on the main key.
    api_key: SecretRef | None = None
    on_routes: list[TriageRoute] = ["bug"]
    model: str = "claude-opus-5-5"
    effort: AgentEffort = "high"
    max_usd_per_run: Decimal = Field(default=Decimal("2"), gt=0)
    max_turns: int = Field(default=40, ge=1)
    max_tool_calls: int = Field(default=60, ge=1)
    max_repos: int = Field(default=2, ge=1)
    max_per_day: int = Field(default=50, ge=0)
    max_concurrent: int = Field(default=1, ge=1)
    slack_when: Literal["needs_engineering", "never"] = "needs_engineering"


class FixContainerConfig(_Model):
    runtime: Literal["docker", "podman"] = "docker"
    memory: Annotated[str, Field(pattern=r"^[1-9][0-9]{0,5}[kmg]$")] = "2g"
    cpus: Decimal = Field(default=Decimal(2), gt=0, le=64)
    pids: int = Field(default=512, ge=16, le=65536)


class FixGitHubConfig(_Model):
    api_url: HttpUrl = HttpUrl("https://api.github.com")
    web_url: HttpUrl = HttpUrl("https://github.com")
    fork_token: SecretRef
    pr_token: SecretRef | None = None

    def pr_token_ref(self) -> SecretRef:
        return self.pr_token if self.pr_token is not None else self.fork_token


class FixConfig(_Model):
    enabled: bool = False  # opt in
    # The lane's own Anthropic key; same resolution rule as investigate's.
    api_key: SecretRef | None = None
    approvers: list[str] = []  # names in ui.users who may approve a spec
    skip_labels: list[str] = ["firstline-no-fix"]
    closed_statuses: list[str] = ["closed", "resolved", "done"]
    model: str = "claude-opus-5-5"
    effort: AgentEffort = "high"
    max_usd_per_spec: Decimal = Field(default=Decimal(1), gt=0)
    max_usd_per_build: Decimal = Field(default=Decimal(5), gt=0)
    max_specs_per_day: int = Field(default=10, ge=0)
    max_builds_per_day: int = Field(default=5, ge=0)
    max_files: int = Field(default=10, ge=1)
    max_changed_lines: int = Field(default=300, ge=1)
    spec_ttl_days: int = Field(default=7, ge=1)
    test_timeout_seconds: int = Field(default=300, ge=1)
    max_test_runs: int = Field(default=5, ge=1)
    max_test_output_chars: int = Field(default=20000, ge=1)
    max_wall_seconds: int = Field(default=3600, ge=1)
    max_turns: int = Field(default=60, ge=1)
    max_tool_calls: int = Field(default=150, ge=1)
    max_concurrent: int = Field(default=1, ge=1)
    container: FixContainerConfig = FixContainerConfig()
    github: FixGitHubConfig | None = None

    @field_validator("approvers")
    @classmethod
    def _approver_names(cls, v: list[str]) -> list[str]:
        for name in v:
            if not REVIEWER_RE.fullmatch(name):
                raise ValueError(f"approver {name!r} is not a valid user name")
        return v


class LanesConfig(_Model):
    triage: LaneToggle = LaneToggle()
    assist: LaneToggle = LaneToggle()
    investigate: InvestigateConfig = InvestigateConfig()
    fix: FixConfig = FixConfig()


AgentProvider = Literal["anthropic", "openai", "gemini"]


class CodeAgentConfig(_Model):
    """The agent behind every agent lane (investigate and fix): one backend for all of them.

    `local` runs Firstline's own loop on `provider`; `claude_sdk` runs the Claude Agent SDK on
    each lane's own Anthropic key (`lanes.*.api_key`). The other fields are the local backend's.
    `provider` defaults to `llm.provider`. The key and the base URL travel together, so a key
    only ever goes to the endpoint it was set for: see `code_agent_key_ref`.
    """

    backend: Literal["local", "claude_sdk"] = "local"
    provider: AgentProvider | None = None  # None: llm.provider
    api_key: SecretRef | None = None  # None: see code_agent_key_ref
    base_url: HttpUrl | None = None  # openai only; None: see code_agent_key_ref


class SafetyConfig(_Model):
    kill_switch: bool = False
    internal_only: Literal[True] = True


class GitCredentialConfig(_Model):
    """Read-only git credential for one https host (matched without the port)."""

    host: str = Field(pattern=r"^[a-z0-9][a-z0-9.-]{0,252}$")
    username: str = Field(default="x-access-token", pattern=r"^[^\s\x00-\x1f\x7f]+$")
    token: SecretRef


class CodeConfig(_Model):
    mirror_dir: Path | None = None
    fetch_timeout_seconds: int = Field(default=300, ge=10, le=3600)
    search_timeout_seconds: float = Field(default=5.0, gt=0, le=60)
    credentials: list[GitCredentialConfig] = []

    @field_validator("credentials")
    @classmethod
    def _unique_hosts(cls, value: list[GitCredentialConfig]) -> list[GitCredentialConfig]:
        hosts = [c.host for c in value]
        if len(hosts) != len(set(hosts)):
            raise ValueError("duplicate credential host")
        return value

    def mirror_path(self, store_path: Path) -> Path:
        return self.mirror_dir or store_path.parent / "code-mirrors"


DEFAULT_BARS: dict[ActionKind, float] = {
    ActionKind.INTERNAL_NOTE: 0.80,
    ActionKind.SLACK_MESSAGE: 0.85,
    ActionKind.FIELD_SUGGESTION: 0.90,
    ActionKind.DRAFT_PR: 0.95,
}


class PromotionConfig(_Model):
    """Per-kind agreement bars: the Wilson lower bound must clear the bar to promote to auto."""

    bars: dict[ActionKind, float] = dict(DEFAULT_BARS)

    @field_validator("bars")
    @classmethod
    def _fill_and_check(cls, value: dict[ActionKind, float]) -> dict[ActionKind, float]:
        merged = {**DEFAULT_BARS, **value}
        for kind, bar in merged.items():
            if not 0 < bar <= 1:
                raise ValueError(f"bar for {kind.value} must be above 0 and at most 1")
        return merged


class UIConfig(_Model):
    auth_token: SecretRef | None = None
    # Named approvers' login tokens: user name -> secret ref.
    users: dict[str, SecretRef] = {}

    @field_validator("users")
    @classmethod
    def _user_names(cls, v: dict[str, SecretRef]) -> dict[str, SecretRef]:
        for name in v:
            if not REVIEWER_RE.fullmatch(name):
                raise ValueError(f"ui.users name {name!r} must match [A-Za-z0-9._-]{{1,32}}")
        return v


def _all_shadow() -> dict[ActionKind, Mode]:
    return {kind: Mode.SHADOW for kind in ActionKind}


_BACKEND_NAME_RE = re.compile(r"[a-z][a-z0-9_-]{0,63}")
_QUERY_NAME_RE = re.compile(r"[a-z][a-z0-9_]{0,63}")
_INDEX_RE = re.compile(r"[a-z0-9*][a-z0-9._*-]{0,254}")
_ORG_ID_RE = re.compile(r"[A-Za-z0-9_.-]{1,128}")
_FIELD_RE = re.compile(r"[A-Za-z0-9_.@-]{1,128}")


class LokiBackendConfig(_Model):
    type: Literal["loki"]
    url: HttpUrl
    token: SecretRef | None = None
    username: str | None = None
    org_id: str | None = None

    @model_validator(mode="after")
    def _check(self) -> Self:
        if self.username is not None and self.token is None:
            raise ValueError("loki username requires token")
        if self.org_id is not None and _ORG_ID_RE.fullmatch(self.org_id) is None:
            raise ValueError("loki org_id must match [A-Za-z0-9_.-]{1,128}")
        return self


class DatadogBackendConfig(_Model):
    type: Literal["datadog"]
    site: Literal[
        "datadoghq.com",
        "us3.datadoghq.com",
        "us5.datadoghq.com",
        "datadoghq.eu",
        "ap1.datadoghq.com",
        "ap2.datadoghq.com",
        "ddog-gov.com",
    ] = "datadoghq.com"
    api_key: SecretRef
    app_key: SecretRef


class ElasticBackendConfig(_Model):
    type: Literal["elasticsearch"]
    url: HttpUrl
    api_key: SecretRef | None = None
    username: str | None = None
    password: SecretRef | None = None
    timestamp_field: str = "@timestamp"
    message_field: str = "message"
    level_field: str = "log.level"

    @model_validator(mode="after")
    def _check(self) -> Self:
        if (self.username is None) != (self.password is None):
            raise ValueError("elasticsearch username and password must be set together")
        if (self.api_key is not None) == (self.username is not None):
            raise ValueError("elasticsearch needs exactly one of api_key or username+password")
        for name, value in (
            ("timestamp_field", self.timestamp_field),
            ("message_field", self.message_field),
            ("level_field", self.level_field),
        ):
            if _FIELD_RE.fullmatch(value) is None:
                raise ValueError(f"{name} must match [A-Za-z0-9_.@-]{{1,128}}")
        return self


LogBackendConfig = Annotated[
    LokiBackendConfig | DatadogBackendConfig | ElasticBackendConfig,
    Field(discriminator="type"),
]


class LogParamConfig(_Model):
    type: Literal["string", "enum", "int"] = "string"
    description: str = ""
    max_length: int = Field(64, ge=1, le=256)
    values: list[str] = []
    minimum: int | None = None
    maximum: int | None = None

    @model_validator(mode="after")
    def _check(self) -> Self:
        if self.type == "enum":
            if not self.values:
                raise ValueError("enum param needs at least one value")
            for value in self.values:
                check_value(value, max_length=256, what="enum value")
        elif self.values:
            raise ValueError("values is only allowed for enum params")
        if self.type != "int" and (self.minimum is not None or self.maximum is not None):
            raise ValueError("minimum and maximum are only allowed for int params")
        if self.minimum is not None and self.maximum is not None and self.minimum > self.maximum:
            raise ValueError("minimum must not exceed maximum")
        return self


class LogQueryConfig(_Model):
    backend: str
    description: str = Field(min_length=1, max_length=500)
    template: str | dict[str, Any]
    indexes: list[str] = []
    params: dict[str, LogParamConfig] = {}
    error_filter: str | dict[str, Any] | None = None
    samples: int = Field(0, ge=0, le=10)


def _placeholders(template: str | dict[str, Any]) -> set[str]:
    if isinstance(template, str):
        return text_placeholders(template)
    return json_placeholders(template)


class LogsConfig(_Model):
    max_window_hours: int = Field(24, ge=1, le=168)
    max_records: int = Field(1000, ge=1, le=10_000)
    max_kinds: int = Field(10, ge=1, le=50)
    timeout_seconds: float = Field(20.0, gt=0, le=120)
    tenants: dict[str, str] = {}
    backends: dict[str, LogBackendConfig]
    queries: dict[str, LogQueryConfig] = {}

    @model_validator(mode="after")
    def _check(self) -> Self:
        if not self.backends:
            raise ValueError("logs.backends needs at least one backend")
        for name in self.backends:
            if _BACKEND_NAME_RE.fullmatch(name) is None:
                raise ValueError("backend names must match [a-z][a-z0-9_-]{0,63}")
        for tenant in self.tenants.values():
            check_value(tenant, max_length=128, what="logs.tenants value")
        for name, query in self.queries.items():
            self._check_query(name, query)
        return self

    def _check_query(self, name: str, query: LogQueryConfig) -> None:
        where = f"logs.queries.{name}"
        if _QUERY_NAME_RE.fullmatch(name) is None:
            raise ValueError("query names must match [a-z][a-z0-9_]{0,63}")
        for param in query.params:
            if _QUERY_NAME_RE.fullmatch(param) is None:
                raise ValueError(f"{where}: param names must match [a-z][a-z0-9_]{{0,63}}")
            if param == TENANT:
                raise ValueError(f"{where}: param name 'tenant' is reserved")
        backend = self.backends.get(query.backend)
        if backend is None:
            raise ValueError(f"{where}: unknown backend {query.backend!r}")
        is_elastic = isinstance(backend, ElasticBackendConfig)
        if isinstance(query.template, dict) != is_elastic:
            kind = "an object" if is_elastic else "a string"
            raise ValueError(f"{where}: template for a {backend.type} backend must be {kind}")
        if (
            isinstance(backend, LokiBackendConfig)
            and isinstance(query.template, str)
            and not query.template.lstrip().startswith("{")
        ):
            raise ValueError(f"{where}: a loki template must start with a stream selector")
        used = _placeholders(query.template)
        if used - {TENANT} != set(query.params):
            raise ValueError(
                f"{where}: template placeholders {sorted(used - {TENANT})} "
                f"do not match declared params {sorted(query.params)}"
            )
        if query.error_filter is not None:
            if isinstance(query.error_filter, dict) != isinstance(query.template, dict):
                raise ValueError(f"{where}: error_filter must have the same type as template")
            if _placeholders(query.error_filter):
                raise ValueError(f"{where}: error_filter must not contain placeholders")
        if is_elastic and not query.indexes:
            raise ValueError(f"{where}: elasticsearch queries need at least one index")
        if isinstance(backend, LokiBackendConfig) and query.indexes:
            raise ValueError(f"{where}: loki queries do not take indexes")
        for index in query.indexes:
            if _INDEX_RE.fullmatch(index) is None:
                raise ValueError(f"{where}: invalid index pattern")

    def tenant_for(self, reporter_org: str | None) -> str | None:
        if reporter_org is None:
            return None
        return self.tenants.get(reporter_org)

    def is_tenant_scoped(self, name: str) -> bool:
        return TENANT in _placeholders(self.queries[name].template)


class FirstlineConfig(_Model):
    llm: LLMConfig = LLMConfig()
    sources: list[SourceConfig]
    notify: list[SlackConfig] = []
    lanes: LanesConfig = LanesConfig()
    code_agent: CodeAgentConfig = CodeAgentConfig()
    autonomy: dict[ActionKind, Mode] = _all_shadow()
    safety: SafetyConfig = SafetyConfig()
    code: CodeConfig = CodeConfig()
    promotion: PromotionConfig = PromotionConfig()
    ui: UIConfig = UIConfig()
    store_path: Path = Path("firstline.db")
    context_pack: Path
    logs: LogsConfig | None = None

    @field_validator("ui", mode="before")
    @classmethod
    def _empty_ui_section(cls, value: Any) -> Any:
        # `ui:` with every key commented out parses as None.
        return {} if value is None else value

    @model_validator(mode="after")
    def _fix_lane_prerequisites(self) -> Self:
        fix = self.lanes.fix
        if not fix.enabled:
            return self
        if not self.lanes.investigate.enabled:
            raise ValueError("lanes.fix needs lanes.investigate.enabled")
        if fix.github is None:
            raise ValueError("lanes.fix needs lanes.fix.github")
        if not fix.approvers:
            raise ValueError("lanes.fix needs a non-empty lanes.fix.approvers")
        for name in fix.approvers:
            if name not in self.ui.users:
                raise ValueError(f"lanes.fix approver {name!r} is not a key of ui.users")
        return self

    @model_validator(mode="after")
    def _code_agent_rules(self) -> Self:
        agent, lanes = self.code_agent, self.lanes
        if agent.backend == "claude_sdk":
            for name in ("provider", "api_key", "base_url"):
                if getattr(agent, name) is not None:
                    raise ValueError(
                        f"code_agent.{name} only applies to code_agent.backend local"
                        " (claude_sdk uses the lanes' own Anthropic keys)"
                    )
            return self
        provider = code_agent_provider(self)
        # An Anthropic key moved to code_agent.api_key must not go to another vendor.
        keep_claude = "" if provider == "anthropic" else " with code_agent.provider: anthropic"
        agent_lanes = (("investigate", lanes.investigate), ("fix", lanes.fix))
        for name, lane in agent_lanes:
            if lane.api_key is not None:
                raise ValueError(
                    f"lanes.{name}.api_key is the claude_sdk backend's Anthropic key: move it"
                    f" to code_agent.api_key{keep_claude}, or set code_agent.backend: claude_sdk"
                )
        if provider != "anthropic":
            for name, lane in agent_lanes:
                if lane.enabled and "model" not in lane.model_fields_set:
                    raise ValueError(
                        f"lanes.{name}.model must be set for code_agent provider {provider}"
                        " (the default is a Claude model; to keep Claude, set"
                        " code_agent.provider: anthropic)"
                    )
        if agent.base_url is not None and provider != "openai":
            raise ValueError("code_agent.base_url is only supported for provider 'openai'")
        try:
            _code_agent_endpoint(self)
        except ConfigError as exc:
            raise ValueError(str(exc)) from None
        return self

    @field_validator("autonomy")
    @classmethod
    def _fill_missing_kinds(cls, value: dict[ActionKind, Mode]) -> dict[ActionKind, Mode]:
        return {**_all_shadow(), **value}


def code_agent_provider(cfg: FirstlineConfig) -> str:
    """The local backend's provider: `code_agent.provider`, else `llm.provider`."""
    return cfg.code_agent.provider or cfg.llm.provider


def code_agent_key_ref(cfg: FirstlineConfig) -> SecretRef:
    """The local backend's key. It travels with the base URL (`code_agent_base_url`), so a key
    only ever goes to the endpoint it was set for:

    - `code_agent` sets neither: the llm block's key and base URL when it names the same
      provider; else the provider's own env var (env:OPENAI_API_KEY, ...) and its own API.
    - `code_agent` sets both: its own.
    - only `api_key`: the vendor's own API; a ConfigError when the llm block sets a base URL for
      the same provider (which endpoint the key is for is then ambiguous).
    - only `base_url`: the llm block's key when it names the same provider and the same base
      URL; else a ConfigError (no key, env-var default included, goes to an endpoint it was not
      set for).
    """
    return _code_agent_endpoint(cfg)[0]


def code_agent_base_url(cfg: FirstlineConfig) -> str | None:
    """The local backend's OpenAI-compatible server (None: the vendor's own API), by the rule
    in `code_agent_key_ref`."""
    return _code_agent_endpoint(cfg)[1]


def _code_agent_endpoint(cfg: FirstlineConfig) -> tuple[SecretRef, str | None]:
    agent, llm = cfg.code_agent, cfg.llm
    provider = code_agent_provider(cfg)
    same = provider == llm.provider
    llm_key = llm.api_key if same and llm.api_key is not None else None
    llm_url = str(llm.base_url) if same and llm.base_url is not None else None
    own_url = str(agent.base_url) if agent.base_url is not None else None
    if agent.api_key is not None:
        if own_url is None and llm_url is not None:
            raise ConfigError(
                "code_agent.api_key needs code_agent.base_url too: llm.base_url is set for the"
                " same provider, so name the endpoint this key is for"
            )
        return agent.api_key, own_url
    default = SecretRef(f"env:{_DEFAULT_KEY_ENV[provider]}")
    if own_url is None:
        return (llm_key or default), llm_url
    if same and own_url == llm_url:
        return (llm_key or default), own_url
    raise ConfigError(
        "code_agent.base_url needs code_agent.api_key too: a key only goes to the endpoint it"
        " was set for (llm.api_key goes with llm.base_url; the two base URLs must match"
        " exactly, so a trailing slash differs)"
    )


def _format_errors(exc: ValidationError) -> str:
    lines: list[str] = []
    for err in exc.errors():
        loc = list(err["loc"])
        if len(loc) > 2 and loc[0] == "sources" and loc[2] in ("jira", "github"):
            del loc[2]  # the union tag is noise: `sources.0.token`, not `sources.0.jira.token`
        path = ".".join(str(p) for p in loc) or "<root>"
        lines.append(f"{path}: {err['msg']}")
    return "; ".join(lines)


def load_config(path: Path) -> FirstlineConfig:
    try:
        raw = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"cannot read config {path}: {exc}") from exc
    except yaml.YAMLError as exc:
        raise ConfigError(f"invalid YAML in {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError(f"config {path} must be a mapping at the top level")
    try:
        return FirstlineConfig.model_validate(raw)
    except ValidationError as exc:
        raise ConfigError(f"invalid config {path}: {_format_errors(exc)}") from exc
