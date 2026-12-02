# Phase 1 Log Summaries Implementation Plan

> **Design history.** This is the plan this part of Firstline was built from, kept as a record. The code and the README are the source of truth.

**Goal:** A read-only `LogSource` port returning masked `LogSummary`s from operator-defined named queries, with Loki, Datadog and Elasticsearch/OpenSearch summarizers, a fake, config and a doctor check.

**Architecture:** `firstline.ports.logs` holds the models and Protocol. `NamedLogSource` (connectors) validates a `LogQuery` against the config's named queries, renders an injection-safe backend query, asks a `LogBackend` for bucket counts plus the newest lines, and builds the summary with `safety.logmask` templates. Backends are thin httpx clients over read-only endpoints.

**Tech Stack:** Python 3.12, pydantic v2, httpx (via `connectors.http.read_only_client`), pytest + respx + hypothesis, pyright strict, ruff, import-linter.

**Spec:** `docs/design-history/specs/2026-12-02-phase1-log-summaries-design.md` (decisions L1..L20). Read it first.

## Global Constraints

- Paths below are relative to `packages/firstline/src/firstline/` for source and to the repo root for `tests/` and docs.
- Gate, all green before every commit: `uv run pytest -q`, `uv run ruff check .`, `uv run ruff format --check .`, `uv run pyright` (strict, 0 errors), `uv run lint-imports`.
- Tests never touch the network (pytest-socket); HTTP is mocked with respx.
- Synthetic data only: domains `acme.example`, `example.com`; IPs from `203.0.113.0/24` and `198.51.100.0/24`. No real company, customer or person names.
- `firstline.lanes`, `.tools`, `.safety`, `.llm` and `.ports` never import `firstline.connectors` or `firstline.actions.writeback`. `ports` imports `firstline.safety.redact.Redactor` only under `TYPE_CHECKING`.
- Plain httpx only; no vendor SDKs; no new runtime dependencies.
- Shared files (`config.py`, `cli.py`, `pyproject.toml`, `firstline.example.yaml` and its `_examples/` copy, `.importlinter`, `ports/__init__.py`) get small additive edits only.
- Test module basenames must be unique across `tests/` (rootdir import mode, no `__init__.py` outside `tests/contract`).
- Do not touch `DESIGN.md`. One commit per task, message ending with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
- Test-first: write the failing test, see it fail, implement, see it pass.

## Review Focus

1. Backend responses missing optional parts (Loki `result: []`, Datadog without `data`/`buckets`, Elasticsearch without `aggregations` or `hits`) must give zero counts and no kinds, not a crash → `test_empty_response_gives_zero_summary` in Tasks 7, 8, 9.
2. Paging that makes no progress (repeated Datadog cursor, Loki oldest timestamp not moving, Elasticsearch hit without `sort`) must terminate → `test_paging_stops_without_progress` in Tasks 7, 8, 9.
3. `LogQuery` windows with non-UTC offsets (`+05:30`) and edges off bucket boundaries must produce UTC, bucket-aligned windows → `test_prepare_aligns_non_utc_window` in Task 4.
4. Pathological lines (100 KB, whitespace only, control characters, non-Latin text) must give a bounded template quickly without raising → `test_template_of_pathological_inputs` in Task 3.
5. Backend bucket points outside the window or between bucket edges must be dropped or mapped to the containing bucket, keeping `total == sum(buckets)` → `test_build_summary_maps_and_drops_points` in Task 5.

---

### Task 1: The `LogSource` port

**Files:**
- Create: `ports/__init__.py` (one-line docstring only), `ports/logs.py`
- Modify: `.importlinter` (add `firstline.ports` to `source_modules` of the `writeback-boundary` contract)
- Test: `tests/ports/test_logs_port.py`

**Interfaces:**
- Produces (all in `firstline.ports.logs`):
  - `MAX_WINDOW_HARD: timedelta = timedelta(days=7)`; `QUERY_NAME_RE = re.compile(r"[a-z][a-z0-9_]{0,63}")`
  - `class LogQueryError(ValueError)`; `class LogSourceError(Exception)` with class attribute `retryable: bool = False`
  - `ArgValue = StrictStr | StrictInt`
  - `class LogQuery(BaseModel)` (frozen, `extra="forbid"`): `name: str`, `args: dict[str, ArgValue] = {}`, `start: datetime`, `end: datetime`, `errors_only: bool = False`, `tenant: str | None = None`
  - `class TimeBucket(BaseModel)` (frozen): `start: datetime`, `count: int` (≥ 0)
  - `class ErrorKind(BaseModel)` (frozen): `template: str`, `count: int` (≥ 1), `first_seen: datetime`, `last_seen: datetime`
  - `class LogSummary(BaseModel)` (frozen): `query: str`, `source: str`, `start: datetime`, `end: datetime`, `errors_only: bool`, `bucket_seconds: int`, `total: int`, `buckets: list[TimeBucket]`, `error_kinds: list[ErrorKind]`, `distinct_kinds: int`, `sampled: int`, `truncated: bool`, `samples: list[str] = []`
  - `class LogSource(Protocol)`: `def summarize(self, query: LogQuery, *, redactor: Redactor | None = None) -> LogSummary: ...`

- [ ] **Step 1: Write failing tests** in `tests/ports/test_logs_port.py`:
  - `test_log_query_accepts_valid`: `LogQuery(name="checkout_errors", args={"service": "checkout", "limit": 5}, start=T0, end=T0+1h)` round-trips through `model_dump_json`/`model_validate_json`.
  - `test_log_query_rejects_bad_name` (parametrize `"Checkout"`, `"1abc"`, `"a-b"`, `"a"*65`, `""`) → `ValidationError`.
  - `test_log_query_rejects_bad_arg_key` (`{"Bad-Key": "x"}`) and `test_log_query_rejects_non_scalar_args` (`True`, `1.5`, `["x"]`, `{"a": 1}`) → `ValidationError` (bool is not an int here).
  - `test_log_query_window_rules`: naive datetime → error; `end <= start` → error; `end - start == 7 days` ok; `7 days + 1s` → error.
  - `test_log_query_is_frozen`: assigning `q.name = "x"` raises.
  - `test_errors_are_catchable_as_port_types`: `issubclass(LogQueryError, ValueError)`; `LogSourceError.retryable is False`.
  - (No test for the import boundary: `lint-imports` enforces it once `firstline.ports` is in the contract.)
- [ ] **Step 2:** Run `uv run pytest tests/ports -q` → FAIL (module missing).
- [ ] **Step 3:** Implement `ports/logs.py` with pydantic validators (`field_validator` for name/arg keys/aware datetimes, `model_validator(mode="after")` for ordering and the 7-day cap). Docstrings state: `tenant` is set by code from `LogsConfig.tenant_for(case.reporter_org)`, never from model output; `error_kinds` are the most repeated message kinds of any level when `errors_only` is false; `samples` are empty unless the operator enabled them.
- [ ] **Step 4:** Add `firstline.ports` to the contract in `.importlinter`; run the gate → green.
- [ ] **Step 5: Commit** `feat(ports): LogSource port with LogQuery and LogSummary`.

### Task 2: Named-query safety and the `logs:` config

**Files:**
- Create: `safety/logquery.py`
- Modify: `config.py` (append the logs models before `FirstlineConfig`; add one field `logs: LogsConfig | None = None` to `FirstlineConfig`)
- Test: `tests/safety/test_logquery.py`, `tests/test_config_logs.py`

**Interfaces:**
- Produces in `firstline.safety.logquery` (pure; imports only `re`, `copy`, `typing`):
  - `VALUE_RE = re.compile(r"[A-Za-z0-9 _.:/@+=,-]+")` (ASCII class, matched with `fullmatch`)
  - `TENANT = "tenant"`; `FORBIDDEN_JSON_KEYS = frozenset({"query_string", "simple_query_string", "regexp", "wildcard", "intervals", "script", "script_score", "runtime_mappings"})`
  - `def check_value(value: str, *, max_length: int, what: str) -> str` → returns value or raises `ValueError` naming `what` (never echoing the value).
  - `def text_placeholders(template: str) -> set[str]` → names used; raises `ValueError` if any `${` is not part of an exact `"${name}"` (double quote immediately before `$` and after `}`).
  - `def json_placeholders(template: object) -> set[str]` → names used as whole string values; raises `ValueError` on partial interpolation (`"a ${x}"`) or a placeholder anywhere under a `FORBIDDEN_JSON_KEYS` key.
  - `def render_text(template: str, values: Mapping[str, str | int]) -> str` → each `"${name}"` becomes `"` + escaped value + `"`, escaping `\` and `"`; `str` values re-checked with `check_value(max_length=256)`; missing name → `ValueError`.
  - `def render_json(template: object, values: Mapping[str, str | int]) -> object` → deep copy with whole-value placeholders replaced by the typed value (int stays int); same re-check.
- Produces in `firstline.config`:
  - `LokiBackendConfig`: `type: Literal["loki"]`, `url: HttpUrl`, `token: SecretRef | None = None`, `username: str | None = None`, `org_id: str | None = None` (validator: `username` needs `token`; `org_id` fullmatches `[A-Za-z0-9_.-]{1,128}`).
  - `DatadogBackendConfig`: `type: Literal["datadog"]`, `site: Literal["datadoghq.com", "us3.datadoghq.com", "us5.datadoghq.com", "datadoghq.eu", "ap1.datadoghq.com", "ap2.datadoghq.com", "ddog-gov.com"] = "datadoghq.com"`, `api_key: SecretRef`, `app_key: SecretRef`.
  - `ElasticBackendConfig`: `type: Literal["elasticsearch"]`, `url: HttpUrl`, `api_key: SecretRef | None = None`, `username: str | None = None`, `password: SecretRef | None = None`, `timestamp_field: str = "@timestamp"`, `message_field: str = "message"`, `level_field: str = "log.level"` (validator: exactly one of `api_key` or `username`+`password`; field names fullmatch `[A-Za-z0-9_.@-]{1,128}`).
  - `LogBackendConfig = Annotated[LokiBackendConfig | DatadogBackendConfig | ElasticBackendConfig, Field(discriminator="type")]`
  - `LogParamConfig`: `type: Literal["string", "enum", "int"] = "string"`, `description: str = ""`, `max_length: int = Field(64, ge=1, le=256)`, `values: list[str] = []`, `minimum: int | None = None`, `maximum: int | None = None` (validator: enum needs ≥ 1 value, each passing `check_value`; `values` only for enum; `minimum`/`maximum` only for int and `minimum <= maximum`).
  - `LogQueryConfig`: `backend: str`, `description: str = Field(min_length=1, max_length=500)`, `template: str | dict[str, Any]`, `indexes: list[str] = []`, `params: dict[str, LogParamConfig] = {}`, `error_filter: str | dict[str, Any] | None = None`, `samples: int = Field(0, ge=0, le=10)`.
  - `LogsConfig`: `max_window_hours: int = Field(24, ge=1, le=168)`, `max_records: int = Field(1000, ge=1, le=10_000)`, `max_kinds: int = Field(10, ge=1, le=50)`, `timeout_seconds: float = Field(20.0, gt=0, le=120)`, `tenants: dict[str, str] = {}`, `backends: dict[str, LogBackendConfig]` (at least one), `queries: dict[str, LogQueryConfig] = {}`; method `tenant_for(self, reporter_org: str | None) -> str | None` (exact key match); method `is_tenant_scoped(self, name: str) -> bool`.
  - `LogsConfig` model validator (after): backend names fullmatch `[a-z][a-z0-9_-]{0,63}`; query and param names fullmatch `[a-z][a-z0-9_]{0,63}`; param name `tenant` is reserved; tenant values pass `check_value(max_length=128)`; each query's `backend` exists; template is `str` for loki/datadog and `dict` for elasticsearch; a loki template starts (after whitespace) with `{`; placeholders (`text_placeholders`/`json_placeholders`) equal `set(params)` plus optionally `tenant`; `error_filter` has the template's type and no placeholders; elasticsearch queries need ≥ 1 index, loki queries none; every index fullmatches `[a-z0-9*][a-z0-9._*-]{0,254}`.

- [ ] **Step 1: Write failing tests** in `tests/safety/test_logquery.py`:
  - `test_check_value_accepts_allowlist` (`"checkout"`, `"api/v1 orders"`, `"a.b:c@d+e=f,g-h_i"`).
  - `test_check_value_rejects_injection` parametrized over `'x" or 1=1'`, `'x\\'`, ``"x`"``, `"x}"`, `"{x"`, `"x|y"`, `"(x)"`, `"x*"`, `"x?"`, `"a\nb"`, `"a\tb"`, `"＂x"` (fullwidth quote), `"é"`, `""`, and `"a"*65` with `max_length=64` → `ValueError`; the message does not contain the value.
  - `test_text_placeholders_requires_quotes`: `'{app="${svc}"}'` → `{"svc"}`; `'{app=${svc}}'`, `'{app="x${svc}"}'`, `'{app="${svc}x"}'`, `'{app="${Svc}"}'`, `'{app="${svc"}'` → `ValueError`.
  - `test_json_placeholders_rules`: `{"term": {"service.name": "${svc}"}}` → `{"svc"}`; `{"term": {"m": "pre ${svc}"}}`, `{"query_string": {"query": "${q}"}}`, `{"bool": {"must": [{"wildcard": {"m": "${q}"}}]}}` → `ValueError`.
  - `test_render_text_quotes_and_escapes`: `render_text('{app="${svc}"} |= "${text}"', {"svc": "checkout", "text": "a OR b"})` == `'{app="checkout"} |= "a OR b"'`; ints render as decimal; a value with `"` raises `ValueError` (re-check), proving rendering cannot break out even if validation upstream were skipped.
  - `test_render_json_typed_values`: ints stay ints, strings replaced whole, input object unchanged.
  In `tests/test_config_logs.py` (build configs from dicts with `LogsConfig.model_validate` / `load_config` on a tmp YAML):
  - `test_minimal_logs_config_loads` (one loki backend, one query with a `string` param) and `FirstlineConfig` without `logs:` still loads with `logs is None`.
  - `test_tenant_for` (`{"Acme Example": "acme"}` → `tenant_for("Acme Example") == "acme"`, `tenant_for("acme example") is None`, `tenant_for(None) is None`) and `test_is_tenant_scoped`.
  - `test_rejects_bad_query_configs` parametrized: unknown backend; undeclared placeholder; declared-but-unused param; param named `tenant`; unquoted loki placeholder; loki template not starting with `{`; dict template for loki; str template for elasticsearch; elasticsearch without indexes; index `"../x"`; enum value `'a"b'`; `values` on a string param; `minimum > maximum`; error_filter containing `${x}`; tenant value `"acme corp\n"`; elasticsearch with both `api_key` and `username`; loki `username` without `token`; datadog site `"evil.example"`.
- [ ] **Step 2:** Run both files → FAIL.
- [ ] **Step 3:** Implement `safety/logquery.py`, then the config models and validator (call into `safety.logquery`; raise `ValueError` so `load_config` reports a `ConfigError`).
- [ ] **Step 4:** Gate green (existing `tests/test_config.py` still passes).
- [ ] **Step 5: Commit** `feat(config): logs section with injection-safe named queries`.

### Task 3: Log masking (`safety.logmask`)

**Files:**
- Create: `safety/logmask.py`
- Test: `tests/safety/test_logmask.py`

**Interfaces:**
- Consumes: `firstline.safety.redact.normalize`, `find_matches`, `Redactor`, `RedactionError`.
- Produces: `def template_of(message: str) -> str`; `def mask_sample(message: str, redactor: Redactor) -> str | None`; constants `UNPARSEABLE = "<UNPARSEABLE>"`, `MAX_TEMPLATE = 300`, `MAX_SAMPLE = 500`.

Rules are spec L13 (templates) and L14 (samples). The word rules apply to maximal `[A-Za-z0-9_-]+` runs that are not inside a `<...>` placeholder, in this order: `-?\d+` → `<NUM>`; `\d+(?:ms|us|ns|s|m|h|d|kb|mb|gb|b)` (case-insensitive) → `<NUM>` + suffix; `0x[0-9A-Fa-f]+` or 8+ hex chars with a digit → `<HEX>`; contains `sk-`, `ghp_`, `github_pat_`, `xoxb-`, `xoxp-` or `AKIA` → `<TOKEN>`; has a digit and a letter and length ≥ 4 → `<ID>`; letters/`_-` only and (length ≥ 32, or length ≥ 16 with mixed case and more than `len/4` case changes) → `<TOKEN>`; else kept. In samples, pure numbers are masked only at 6+ digits and words with a digit and a letter only at length ≥ 8.

- [ ] **Step 1: Write failing tests:**
  - `test_template_examples` parametrized (input → output):
    - `"payment declined for order 81234 user buyer1@acme.example from 203.0.113.10"` → `"payment declined for order <NUM> user <EMAIL> from <IP>"`
    - `"timeout after 3000ms calling https://billing.acme.example/v1/charges?token=tok1A9f8e7d6c5"` → `"timeout after <NUM>ms calling <URL>"`
    - `"request 0b5e1c1e-8a4f-4e8e-9d55-2f1b7c3e9a10 completed in 12ms"` → `"request <UUID> completed in <NUM>ms"`
    - `"cache miss key=sess_A1b2C3d4E5f6G7h8"` → `"cache miss key=<ID>"`
    - `"auth failed token sk-abcdefghijklmnop"` → `"auth failed token <SECRET>"`
    - `"retry 3 of 5 at 2026-12-01T08:05:00Z"` → `"retry <NUM> of <NUM> at <TS>"`
    - `"crc 0xDEADBEEF trace 9f8e7d6c5b4a3f2e"` → `"crc <HEX> trace <HEX>"`
    - `"peer 2001:db8::1 reset"` → `"peer <IP> reset"`
    - `"NullPointerException in OrderService"` → unchanged
    - `"line one\nline two"` → `"line one"`; `"  a   b  "` → `"a b"`
  - `test_template_groups_variants`: two lines differing only in ids/emails/ips give the same template.
  - `test_template_of_pathological_inputs`: `"x" * 100_000`, `"   "`, `"\x00\x01\x1b[31m"`, `"日本語のエラー 123"`, `"a​@acme.example"` (zero-width glued) → returns a `str` of length ≤ 300, no exception; the last one contains no `@`.
  - `test_template_fail_closed`: the redact-detector step is a module-level function `_replace_detected(text: str) -> str`; monkeypatch it to the identity and assert `template_of("mail buyer1@acme.example")` is `UNPARSEABLE`.
  - `test_mask_sample_uses_case_placeholders`: with `r = Redactor("SUP-1", b"k")`, `mask_sample("charge failed for buyer1@acme.example amount 42", r)` contains `"<EMAIL_"` and `"amount 42"`; `"buyer1@acme.example" in r.originals`.
  - `test_mask_sample_masks_identifiers`: UUID, 8+ hex, `sess_A1b2C3d4E5f6G7h8`, `1234567` and `10.1.2.3.4` are absent from the output.
  - `test_mask_sample_drops_on_redaction_error`: a `Redactor` whose `redact` raises `RedactionError` (monkeypatch) → `None`.
  - `test_template_never_leaks` (hypothesis, `deadline=None`, 300 examples): lines built by joining chunks drawn from {vocabulary words, emails from `st.from_regex(r"[a-z0-9._-]{1,12}@[a-z0-9-]{1,10}\.(example|test|com)", fullmatch=True)`, IPv4 strings, tokens (`sk-`+16..40 alnum, `ghp_`+36 alnum, random 16..40 alnum with ≥ 1 digit and ≥ 1 letter)} with separators from `" ,;:()[]{}'\"=/|\t"`; assert no sensitive chunk appears (casefolded) in `template_of(line)` or in `mask_sample(line, Redactor("K-1", b"k")) or ""`.
- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement. **Step 4:** Run, then the gate → green.
- [ ] **Step 5: Commit** `feat(safety): log line templates and masked samples`.

### Task 4: Backend base types and query preparation

**Files:**
- Create: `connectors/logs/__init__.py` (docstring only for now), `connectors/logs/base.py`, `connectors/logs/named.py`
- Test: `tests/connectors/logs/test_log_named.py`

**Interfaces:**
- Consumes: Task 1 port; Task 2 config and `safety.logquery`.
- Produces in `connectors/logs/base.py`:
  - `@dataclass(frozen=True) class LogRecord`: `timestamp: datetime`, `message: str`, `level: str | None = None`
  - `@dataclass(frozen=True) class PreparedQuery`: `name: str`, `backend: str`, `kind: str`, `query: str | dict[str, Any]`, `start: datetime`, `end: datetime`, `bucket_seconds: int`, `errors_only: bool`, `max_records: int`, `indexes: tuple[str, ...]`, `samples: int`
  - `@dataclass(frozen=True) class FetchResult`: `records: list[LogRecord]`, `bucket_counts: dict[datetime, int]`, `truncated: bool = False`
  - `class LogBackend(Protocol)`: `kind: str`; `def fetch(self, q: PreparedQuery) -> FetchResult`; `def check(self, now: datetime) -> str`
  - `class LogsRetryableError(RetryableError, LogSourceError)` (`retryable = True`), `class LogsPermanentError(PermanentError, LogSourceError)`
  - `@contextmanager def backend_errors(what: str) -> Iterator[None]`: re-raises `LogSourceError` and `LogQueryError` unchanged; `RetryableError` → `LogsRetryableError`; `PermanentError` → `LogsPermanentError`; `KeyError`, `TypeError`, `ValueError`, `IndexError`, `json.JSONDecodeError` → `LogsPermanentError(f"malformed response from {what}")`; always `from exc`.
  - `class HeaderAuth(httpx.Auth)`: `__init__(self, headers: Mapping[str, str])`, adds them in `auth_flow`.
  - `def make_client(base_url: str, auth: httpx.Auth, *, allowed_post_paths: frozenset[str], timeout: float) -> httpx.Client` (wraps `read_only_client`, then sets `client.timeout = httpx.Timeout(timeout)`).
  - `MAX_PAGES = 20`, `PAGE_LIMIT = 1000`, `ERROR_LEVELS = frozenset({"error", "fatal", "critical", "alert", "emergency"})` (casefolded level names, used by the fake).
- Produces in `connectors/logs/named.py`:
  - `BUCKET_LADDER = (60, 300, 900, 1800, 3600, 10800, 21600, 43200)`, `MAX_BUCKETS = 24`
  - `LOKI_ERROR_FILTER = '|~ "(?i)(error|exception|fatal|panic|critical)"'`, `DATADOG_ERROR_FILTER = "status:(error OR critical OR alert OR emergency)"`, `ELASTIC_ERROR_LEVELS = ["error", "ERROR", "Error", "fatal", "FATAL", "critical", "CRITICAL"]`
  - `def bucket_seconds_for(span: timedelta) -> int` (smallest ladder width with `ceil(span / width) <= MAX_BUCKETS`)
  - `def align(start: datetime, end: datetime, width: int) -> tuple[datetime, datetime]` (UTC; floor start, ceil end to epoch multiples)
  - `def prepare(cfg: LogsConfig, query: LogQuery, *, now: datetime) -> PreparedQuery`. Order: unknown name → coerce/validate args per `LogParamConfig` (string/enum: `int` input becomes `str`; int: `str` matching `-?\d{1,18}` becomes `int`, then bounds) → tenant (`${tenant}` used and `query.tenant is None` → error; value via `check_value(max_length=128)`) → window (clamp `end` to `now`; `end <= start` after clamp → error; span > `max_window_hours` → error) → align → render (`render_text`/`render_json` with args plus `tenant`) → compose error filter when `errors_only` (loki: `f"{rendered} {filter}"`; datadog: `f"({rendered}) {filter}"`; elasticsearch: `{"bool": {"filter": [rendered] + [filter]}}`, else `{"bool": {"filter": [rendered]}}`; default filters as above, the elasticsearch default being `{"terms": {backend.level_field: ELASTIC_ERROR_LEVELS}}`). All failures raise `LogQueryError` with a message naming the query and arg but never the arg value.

- [ ] **Step 1: Write failing tests** (a helper builds a `LogsConfig` with one loki, one datadog and one elasticsearch backend and a query on each):
  - `test_prepare_renders_each_backend`: loki `'{app="checkout"} |= "boom"'`; datadog `'service:checkout @msg:"boom"'`; elasticsearch `{"bool": {"filter": [{"term": {"service.name": "checkout"}}]}}`; `bucket_seconds == 300` for a 2 h window; `indexes == ("logs-app",)` for elasticsearch.
  - `test_prepare_errors_only_filters`: each backend's default filter is present exactly as in L12; a per-query `error_filter` replaces the default.
  - `test_prepare_rejects_injection` parametrized over the same hostile values as Task 2 → `LogQueryError`, and `str(exc)` does not contain the value.
  - `test_prepare_arg_rules`: unknown arg, missing arg, enum value not listed, int `"12x"`, int below `minimum`, string longer than `max_length` → `LogQueryError`; int param given `"7"` renders `7`; string param given `5` renders `"5"`.
  - `test_prepare_tenant_rules`: tenant-scoped query without tenant → `LogQueryError`; with `tenant="acme"` the rendered query contains `"acme"`; a non-scoped query ignores a given tenant; tenant `"acme corp\""` → `LogQueryError`.
  - `test_prepare_window_rules`: span 24 h + 1 s with default config → error; `max_window_hours=48` accepts 30 h; `end` in the future is clamped to `now`; `start >= now` → error.
  - `test_prepare_aligns_non_utc_window`: start `08:07+05:30`, end `10:02+05:30` on 2026-12-01 → `start == 2026-12-01T02:35Z`, `end == 2026-12-01T04:35Z`, both UTC, `bucket_seconds == 300`.
  - `test_bucket_seconds_for` table: 1 h → 300; 2 h → 300; 2 h 1 s → 900; 24 h → 3600; 7 days → 43200; 10 min → 60.
  - `test_backend_errors_wraps`: `RetryableError` → `LogsRetryableError` (also `isinstance` of `RetryableError` and `LogSourceError`, `retryable is True`); `PermanentError` → `LogsPermanentError`; `KeyError` → `LogsPermanentError` with "malformed"; `LogQueryError` passes through.
- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement. **Step 4:** Run, gate → green.
- [ ] **Step 5: Commit** `feat(logs): backend base types and named query preparation`.

### Task 5: Summary building, `NamedLogSource` and the fakes

**Files:**
- Create: `connectors/logs/summary.py`, `connectors/logs/source.py`, `connectors/logs/fake.py`
- Modify: `connectors/logs/__init__.py` (re-export `NamedLogSource`, `FakeLogSource`, `LogRecord`)
- Test: `tests/connectors/logs/test_log_summary.py`, `tests/connectors/logs/test_fake_logs.py`, `tests/connectors/logs/test_logs_property.py`

**Interfaces:**
- Consumes: Tasks 1–4.
- Produces:
  - `summary.py`: `def build_summary(q: PreparedQuery, fetched: FetchResult, *, source: str, max_kinds: int, redactor: Redactor | None) -> LogSummary`. Buckets: `n = (q.end - q.start) // width`; each point goes to `floor((t - q.start) / width)` when in `[0, n)`, else dropped; `total = sum`. Kinds: `template_of` per record, sorted by count desc then template asc, top `max_kinds`, first/last seen in UTC. `sampled = len(records)`; `truncated = fetched.truncated or sampled < total`. Samples (only when `q.samples > 0`; `redactor is None` → `LogQueryError`): for each top kind in order, the newest record of that kind through `mask_sample`, skipping `None`, until `q.samples` collected.
  - `source.py`: `def build_backend(name: str, cfg: LogsConfig) -> LogBackend` (dispatch on backend type, importing the backend module lazily; raises `NotImplementedError` for a type whose module is not written yet, until Tasks 7–9); `class NamedLogSource` with `__init__(self, cfg: LogsConfig, *, backends: Mapping[str, LogBackend] | None = None, clock: Callable[[], datetime] = utcnow)`, `summarize(self, query: LogQuery, *, redactor: Redactor | None = None) -> LogSummary` (prepare → samples-need-redactor check before any fetch → `with backend_errors(kind): backend.fetch(q)` → `build_summary(..., source=backend.kind, max_kinds=cfg.max_kinds)`), and `backend(self, name: str) -> LogBackend` (cached; injected ones win).
  - `fake.py`: `class FakeLogBackend` (`kind = "fake"`; `__init__(self, records: Mapping[str, Sequence[LogRecord]])`; `fetch` keeps the query name's records in `[q.start, q.end)`, filtered to `ERROR_LEVELS` (casefolded level) when `errors_only`, counts buckets over all of them, returns the newest `q.max_records` with `truncated` false; attribute `fetches: int`; `check` returns `"fake: OK"`); `def fake_logs_config(names: Iterable[str], *, samples: int = 0, max_records: int = 1000) -> LogsConfig` (backend `"fake"` as a loki config at `http://logs.invalid`, one query per name with template `'{app="fake"}'` and no params); `class FakeLogSource` (`__init__(self, records, *, config: LogsConfig | None = None, error: Exception | None = None, clock=utcnow)`; `calls: list[LogQuery]`; `summarize` appends the call, raises `error` if set, else delegates to a `NamedLogSource` over a `FakeLogBackend` registered under every backend name in the config).

- [ ] **Step 1: Write failing tests:**
  - `test_build_summary_counts_and_kinds`: hand-made `FetchResult` → expected buckets, `total`, kinds order and first/last seen, `distinct_kinds`, `sampled`, `truncated is False`.
  - `test_build_summary_maps_and_drops_points`: points at `q.start - 1s`, `q.end`, `q.start + 90s` (width 60) and `q.start + 60s` → the first two dropped, the others in buckets 1 and 1; `total == sum(b.count for b in buckets) == 2`.
  - `test_build_summary_truncated_when_fewer_lines_than_total` and `..._when_fetch_truncated`.
  - `test_build_summary_samples`: `samples=2`, a `Redactor` → two samples, newest record per top kind, each containing `<EMAIL_` or no PII; `redactor=None` → `LogQueryError`.
  - `test_build_summary_max_kinds`: 15 distinct templates, `max_kinds=10` → 10 kinds, `distinct_kinds == 15`.
  - `test_named_source_validates_before_fetch`: unknown query → `LogQueryError` and the injected fake backend's `fetches == 0`; samples enabled and no redactor → `LogQueryError`, `fetches == 0`.
  - `test_named_source_wraps_backend_errors`: a backend raising `RetryableError` → `LogsRetryableError`; raising `KeyError` → `LogsPermanentError`.
  - `test_fake_log_source_records_calls_and_errors`: `calls` holds the queries; `error=LogsRetryableError("down")` is raised after recording.
  - `test_fake_log_source_errors_only`: levels `"ERROR"`, `"warn"`, `None` → only the first counted.
  - `tests/connectors/logs/test_logs_property.py::test_summary_never_contains_raw_values` (hypothesis, `deadline=None`, 200 examples): 1–20 generated lines (generator as in Task 3, moved to a shared helper `tests/connectors/logs/log_strategies.py`), timestamps inside a fixed 1 h window, through `FakeLogSource` with `samples=10` and a `Redactor`; assert no sensitive chunk (casefolded) appears in `summary.model_dump_json().casefold()`.
- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement. **Step 4:** Run, gate → green.
- [ ] **Step 5: Commit** `feat(logs): summary builder, NamedLogSource and fakes`.

### Task 6: Shared contract suite and canonical dataset

**Files:**
- Create: `tests/contract/log_source_contract.py`, `tests/connectors/logs/log_support.py`
- Test: `tests/connectors/logs/test_fake_logs.py` (add `TestFakeLogSourceContract`)

**Interfaces:**
- Produces in `log_support.py`:
  - `START = datetime(2026, 12, 1, 8, 0, tzinfo=UTC)`, `END = START + 2h`, `NOW = START + 4h`, `TENANT = "acme"`
  - `def dataset() -> list[LogRecord]`, exactly: 12 × level `"error"` `f"payment declined for order {81230 + i} user buyer{i}@acme.example from 203.0.113.{10 + i}"` at `08:05 + 5 min × i`; 8 × `"error"` `f"timeout after 3000ms calling https://billing.acme.example/v1/charges?token=tok{i}A9f8e7d6c5"` at `09:02 + 7 min × i`; 6 × `"info"` `f"request {uuid_i} completed in {10 + i}ms"` (fixed synthetic UUIDs) at `08:10 + 15 min × i`; 4 × `"warn"` `f"cache miss key=sess_{i}A1b2C3d4E5f6G7h8"` at `08:30 + 20 min × i`; plus 2 `"error"` lines at `07:55` and `10:05` (outside the window).
  - Expected values: `TOTAL = 30`, `ERRORS = 20`, `KIND_PAYMENT = "payment declined for order <NUM> user <EMAIL> from <IP>"`, `KIND_TIMEOUT = "timeout after <NUM>ms calling <URL>"`, `KIND_REQUEST = "request <UUID> completed in <NUM>ms"`, `KIND_CACHE = "cache miss key=<ID>"`; `def expected_buckets(records, start, end, width) -> list[int]`.
  - `def logs_config(kind: str, *, max_records: int = 1000, samples: int = 0) -> LogsConfig` with backend `"main"` of that kind (loki `https://loki.example.com` with token `env:LOKI_TOKEN`; datadog site `datadoghq.com` with `env:DD_API_KEY`/`env:DD_APP_KEY`; elasticsearch `https://search.example.com:9200` with `env:ES_API_KEY`; `"fake"` → the loki-shaped config at `http://logs.invalid`, whose backend `FakeLogSource` replaces with a `FakeLogBackend` fed `{"checkout": dataset(), "tenant_lines": dataset()}`) and two queries (both apply `samples` and `max_records`): `checkout` (param `service`, string) and `tenant_lines` (tenant-scoped, no params), templates per kind: loki `'{app="${service}"}'` / `'{tenant="${tenant}"}'`; datadog `'service:"${service}"'` / `'@tenant:"${tenant}"'`; elasticsearch `{"term": {"service.name": "${service}"}}` / `{"term": {"tenant.id": "${tenant}"}}` with `indexes: ["logs-app"]`.
  - `def query(name: str = "checkout", **kw) -> LogQuery` (defaults: `args={"service": "checkout"}` for `checkout`, `start=START`, `end=END`).
- Produces in `log_source_contract.py`: `class LogSourceContract` (`__test__ = False`) needing fixtures `make_source: Callable[..., LogSource]` (kwargs `max_records`, `samples`, `fail_status`), `sent: Callable[[], int]` (backend requests made so far), `kind: str`. Tests:
  - `test_counts_and_buckets`: `total == TOTAL`; 24 buckets of 300 s from `START`; counts equal `expected_buckets(...)`; `start == START`, `end == END`; `source == kind`.
  - `test_error_kinds`: kinds `[KIND_PAYMENT 12, KIND_TIMEOUT 8, KIND_REQUEST 6, KIND_CACHE 4]` with first/last seen `08:05/09:00`, `09:02/09:51`, `08:10/09:25`, `08:30/09:30`; `distinct_kinds == 4`; `sampled == 30`; `truncated is False`.
  - `test_errors_only`: `total == ERRORS`; kinds `[KIND_PAYMENT, KIND_TIMEOUT]`.
  - `test_truncation`: `max_records=5` → `sampled == 5`, `truncated`, `total == TOTAL`.
  - `test_no_raw_values`: the JSON dump contains none of `"@acme.example"`, `"203.0.113."`, `"A9f8e7d6c5"`, `"sess_"`, `"billing.acme.example"`.
  - `test_samples`: default → `[]`; `samples=2` with `Redactor("SUP-1", b"k")` → 2 samples, `"<EMAIL_"` in the first, none of the raw values; `samples=2` without redactor → `LogQueryError` and `sent()` unchanged.
  - `test_invalid_queries_send_nothing`: unknown name, 25 h window, hostile arg `'x" or 1=1'`, tenant-scoped query without tenant → each `LogQueryError`; `sent() == 0`.
  - `test_tenant_scoped_query_runs_with_tenant`: `query("tenant_lines", args={}, tenant=TENANT)` succeeds.
  - `test_backend_failures`: `fail_status=503` → `LogsRetryableError`; `fail_status=401` → `LogsPermanentError`; both are `LogSourceError`.
- [ ] **Step 1:** Write `log_support.py` and the contract; add `TestFakeLogSourceContract(LogSourceContract)` in `test_fake_logs.py` using `FakeLogSource(..., config=logs_config("fake", ...), clock=lambda: NOW, error=...)` (fail_status ≥ 500 or 429 → `LogsRetryableError`, else `LogsPermanentError`) and `sent` reading the fake backend's `fetches`.
- [ ] **Step 2:** Run → the fake passes the contract (it is the reference). Fix the fake or the dataset if not, never the expected values from the spec.
- [ ] **Step 3:** Gate green. **Step 4: Commit** `test(logs): shared LogSource contract and canonical dataset`.

### Task 7: Loki backend

**Files:**
- Create: `connectors/logs/loki.py`
- Modify: `connectors/logs/source.py` (`build_backend` loki branch), `tests/connectors/logs/log_support.py` (add `loki_routes`)
- Test: `tests/connectors/logs/test_loki.py`

**Interfaces:**
- Produces: `QUERY_RANGE = "/loki/api/v1/query_range"`, `LABELS = "/loki/api/v1/labels"`; `class LokiBackend` (`kind = "loki"`; `__init__(self, cfg: LokiBackendConfig, *, timeout: float = 20.0, client: httpx.Client | None = None)`; `fetch`; `check(now) -> str` returning `f"OK ({n} labels in the last 5 minutes)"`).
- Requests (spec L16): counts `GET QUERY_RANGE` with `query=f"sum(count_over_time({q.query} [{w}s]))"`, `start=ns(q.start + w)`, `end=ns(q.end)`, `step=f"{w}s"`; each matrix value `[t, "n"]` adds `int(n)` to bucket `t - w`. Lines `GET QUERY_RANGE` with `query=q.query`, `start=ns(q.start)`, `end=ns(cursor)`, `limit=min(PAGE_LIMIT, remaining)`, `direction="backward"`; merge all streams, sort newest first; stop when a page is short, `max_records` is reached (then `truncated` if the page was full), `MAX_PAGES` is reached (`truncated`) or the oldest timestamp does not move (`truncated`). Auth per L16 via `HeaderAuth` or `httpx.BasicAuth`; the client sends no POST.
- `loki_routes(router: respx.MockRouter, records: list[LogRecord], *, fail_status: int | None = None) -> None`: one route on `GET /loki/api/v1/query_range` that parses the params, detects metric queries by the `count_over_time(` prefix and errors-only by `LOKI_ERROR_FILTER` in the query, filters `records` by window and level, and answers in Loki's shape (`{"status": "success", "data": {"resultType": "matrix"|"streams", "result": [...], "stats": {...}}}`, streams grouped by level label, ns timestamps as strings, honoring `limit`/`end`/`direction`); one route on `GET /loki/api/v1/labels`.

- [ ] **Step 1: Write failing tests:** `TestLokiContract(LogSourceContract)` (respx router on `https://loki.example.com`, `monkeypatch.setenv("LOKI_TOKEN", "synthetic")`, `NamedLogSource(logs_config("loki", ...), clock=lambda: NOW)`, `sent` = route call count, `fail_status` → router answers that status); plus `test_requests_are_read_only_and_shaped` (every call is GET; metric query string equals `'sum(count_over_time({app="checkout"} [300s]))'`; `step == "300s"`; bearer header present; `X-Scope-OrgID` sent when `org_id` set); `test_basic_auth_with_username`; `test_paging_walks_backwards` (monkeypatch `loki.PAGE_LIMIT = 7` → 5 line requests, 30 records, not truncated); `test_page_cap_truncates` (`MAX_PAGES = 2`); `test_paging_stops_without_progress` (every page returns the same timestamps → returns, `truncated`); `test_empty_response_gives_zero_summary` (`result: []` for both → `total == 0`, 24 zero buckets, no kinds); `test_timeout_is_retryable` (`side_effect=httpx.ReadTimeout`); `test_malformed_json_is_permanent`; `test_check_reports_labels`.
- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement `loki.py` and the `build_backend` branch. **Step 4:** Run, gate → green.
- [ ] **Step 5: Commit** `feat(logs): Grafana Loki log summarizer`.

### Task 8: Datadog backend

**Files:**
- Create: `connectors/logs/datadog.py`
- Modify: `connectors/logs/source.py`, `tests/connectors/logs/log_support.py` (add `datadog_routes`)
- Test: `tests/connectors/logs/test_datadog.py`

**Interfaces:**
- Produces: `SEARCH = "/api/v2/logs/events/search"`, `AGGREGATE = "/api/v2/logs/analytics/aggregate"`; `class DatadogBackend` (`kind = "datadog"`; `__init__(self, cfg: DatadogBackendConfig, *, timeout: float = 20.0, client: httpx.Client | None = None)`; base URL `f"https://api.{cfg.site}"`; `fetch`; `check(now)` → one `SEARCH` for the last minute with `page.limit = 1`, returning `"OK (logs search reachable)"`).
- Requests (spec L17): `POST AGGREGATE` `{"compute": [{"aggregation": "count", "type": "timeseries", "interval": "5m"}], "filter": {"query": q.query, "from": iso(q.start), "to": iso(q.end), "indexes": [...]}}` (`indexes` omitted when empty; interval `f"{w // 60}m"` below an hour, else `f"{w // 3600}h"`); response `data.buckets[*].computes.c0[*].{time, value}` where `time` is ISO 8601 or epoch milliseconds. `POST SEARCH` `{"filter": {...}, "sort": "-timestamp", "page": {"limit": n, "cursor"?: c}}`; records from `data[*].attributes.{timestamp, message, status}`; next cursor `meta.page.after`; a repeated cursor raises `PermanentError`; `MAX_PAGES`/`max_records` as in Task 7. Headers `DD-API-KEY`, `DD-APPLICATION-KEY` via `HeaderAuth`; POST allowed only to those two paths.
- `datadog_routes(router, records, *, fail_status=None)` simulates both endpoints (errors-only detected by `DATADOG_ERROR_FILTER` in `filter.query`; cursor = opaque string encoding the offset; response extras `meta.elapsed`, `meta.status: "done"`).

- [ ] **Step 1: Write failing tests:** `TestDatadogContract(LogSourceContract)`; `test_requests_are_read_only_and_shaped` (only POSTs to the two paths; aggregate body as above for the 2 h window; keys sent as headers); `test_cursor_paging` (`PAGE_LIMIT = 7`); `test_page_cap_truncates`; `test_paging_stops_without_progress` (repeated cursor → `LogsPermanentError`); `test_empty_response_gives_zero_summary` (`{"data": {"buckets": []}}` and `{"data": []}`); `test_epoch_ms_bucket_times`; `test_rate_limit_is_retryable` (429); `test_timeout_is_retryable`; `test_check`.
- [ ] **Step 2–4:** FAIL → implement → gate green.
- [ ] **Step 5: Commit** `feat(logs): Datadog log summarizer`.

### Task 9: Elasticsearch/OpenSearch backend

**Files:**
- Create: `connectors/logs/elastic.py`
- Modify: `connectors/logs/source.py`, `tests/connectors/logs/log_support.py` (add `elastic_routes`)
- Test: `tests/connectors/logs/test_elastic.py`

**Interfaces:**
- Produces: `class ElasticBackend` (`kind = "elasticsearch"`; `__init__(self, cfg: ElasticBackendConfig, *, index_groups: Iterable[tuple[str, ...]], timeout: float = 20.0, client: httpx.Client | None = None)`; allowed POST paths `{f"/{','.join(g)}/_search" for g in index_groups}`; `fetch`; `check(now)` → `POST` on the first group with `{"size": 0, "terminate_after": 1, "track_total_hits": False}`, returning `"OK (index reachable)"`). `build_backend` passes the index groups of every query on that backend.
- Requests (spec L18): `POST /<indexes>/_search` with `size`, `sort: [{ts_field: {"order": "desc"}}]`, `_source: [ts_field, message_field, level_field]`, `track_total_hits: False`, `query: {"bool": {"filter": [q.query, {"range": {ts_field: {"gte": iso(q.start), "lt": iso(q.end), "format": "strict_date_optional_time"}}}]}}`; first page adds `aggs: {"per_bucket": {"date_histogram": {"field": ts_field, "fixed_interval": f"{w}s", "min_doc_count": 0, "extended_bounds": {"min": ms(q.start), "max": ms(q.end) - 1}}}}`; next pages add `search_after` from the last hit's `sort`. Buckets from `aggregations.per_bucket.buckets[*].{key, doc_count}`. Dotted fields resolve flat key first, then nested; timestamps may be ISO strings or epoch ms. Auth: `Authorization: ApiKey <key>` via `HeaderAuth`, or `httpx.BasicAuth`.
- `elastic_routes(router, records, *, index="logs-app", fail_status=None)` simulates `_search` (errors-only detected by a `terms` clause on `log.level`; paging by `search_after`; extras `took`, `timed_out`, `_shards`, `hits.total`).

- [ ] **Step 1: Write failing tests:** `TestElasticContract(LogSourceContract)`; `test_requests_are_read_only_and_shaped` (POST only to `/logs-app/_search`; the body's filter holds the rendered term clause and the range; aggs only on the first page; `ApiKey` header); `test_basic_auth`; `test_nested_and_flat_fields` (`{"log": {"level": "error"}}` and `{"log.level": "error"}`; epoch-ms timestamps); `test_search_after_paging` (`PAGE_LIMIT = 7`); `test_page_cap_truncates`; `test_paging_stops_without_progress` (hits without `sort` → stop, `truncated`); `test_empty_response_gives_zero_summary` (no `aggregations`, `hits.hits: []`); `test_opensearch_shape` (OpenSearch-style `hits.total` as an int); `test_timeout_is_retryable`; `test_check`.
- [ ] **Step 2–4:** FAIL → implement → gate green.
- [ ] **Step 5: Commit** `feat(logs): Elasticsearch/OpenSearch log summarizer`.

### Task 10: Doctor check, CLI hook and example config

**Files:**
- Create: `connectors/logs/doctor.py`
- Modify: `cli.py` (doctor: about six lines after the sources loop), `firstline.example.yaml` and `_examples/firstline.example.yaml` (identical commented-out `logs:` block, matching the spec's config example plus comments)
- Test: `tests/connectors/logs/test_logs_doctor.py`

**Interfaces:**
- Produces: `def check_logs(cfg: LogsConfig | None, *, offline: bool, now: datetime, backends: Mapping[str, LogBackend] | None = None) -> tuple[list[str], list[str], list[str]]` returning `(lines, warnings, errors)`:
  - `None` → `(["logs: not configured"], [], [])`.
  - Line `f"logs: {b} backend(s), {q} named quer{'y' if q == 1 else 'ies'}, max window {h}h, {t} tenant mapping(s)"`; one line per query `f"logs query {name}: backend {backend} ({kind}), params [{', '.join(params)}]{', tenant-scoped' if scoped else ''}"`.
  - Each backend secret resolved (`token`, `api_key`, `app_key`, `password`): missing → warning offline, error online.
  - Offline: `f"logs backend {name} ({kind}): check skipped (--offline)"`. Online: `f"logs backend {name} ({kind}): {backend.check(now)}"`, or an error `f"logs backend {name}: {type(exc).__name__}: {str(exc)[:200]}"` (checks run under `backend_errors`; a backend whose secrets are missing is not called).
- `cli.py` addition inside `doctor`, after the sources loop and before warnings print:
  ```python
  from firstline.connectors.logs.doctor import check_logs

  log_lines, log_warnings, log_errors = check_logs(cfg.logs, offline=offline, now=datetime.now(UTC))
  for line in log_lines:
      typer.echo(line)
  warnings += log_warnings
  errors += log_errors
  ```

- [ ] **Step 1: Write failing tests:** `test_not_configured`; `test_offline_lists_config_and_warns_on_missing_secret` (no network: respx router with no routes would fail any call); `test_online_runs_one_cheap_read_per_backend` (respx: Loki labels, Datadog search, Elasticsearch `_search` with `size: 0` → three OK lines; exactly one request per backend); `test_online_backend_failure_is_error` (503 → errors list names the backend); `test_online_missing_secret_is_error_and_skips_call`; `test_cli_doctor_offline_with_logs` (copy the example config and pack via `firstline init` into `tmp_path`, append an uncommented logs block, run `firstline doctor --offline` → exit 0 and output contains `"logs: 1 backend(s)"`); `test_example_logs_block_is_valid` (take the commented `logs:` block from `firstline.example.yaml`, strip the leading `# ` from its lines, `yaml.safe_load` it and `LogsConfig.model_validate` it); the existing `test_packaged_examples_match_repo_copies` keeps the copies identical.
- [ ] **Step 2–4:** FAIL → implement → gate green.
- [ ] **Step 5: Commit** `feat(doctor): logs configuration and backend checks`.

---

## Self-review notes

- Spec coverage: port (T1), named queries + injection (T2, T4), masking (T3), summaries/fakes/property (T5), contract (T6), backends (T7–T9), config/example/doctor (T2, T10). L1–L20 each map to a task.
- Types: `PreparedQuery`, `FetchResult`, `LogRecord`, `LogBackend` defined in T4 and used unchanged in T5–T10; `LogsConfig` fields from T2 used by name in T4, T5, T10.
