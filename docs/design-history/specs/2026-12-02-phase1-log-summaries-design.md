# Phase 1: log summaries (`LogSource` port + Loki, Datadog, Elasticsearch)

> **Design history.** This is the design spec this part of Firstline was built from, kept as a record. The code and the README are the source of truth.

Status: approved Phase 1 scope; the design decisions below were made by the builder and are
recorded as L1..L20.

## Goal

The `investigate` lane needs to see what a service logged around the time of a ticket, without
ever seeing raw log lines. This adds a read-only `LogSource` port that returns a `LogSummary`
(counts per time bucket, top repeated error kinds as masked templates, a truncation flag, and
optional masked samples), driven only by operator-defined **named queries**. Three summarizers
implement it over plain httpx: Grafana Loki, Datadog Logs and Elasticsearch/OpenSearch.

## Shape

```
lane ──LogQuery(name, args, window, errors_only, tenant)──▶ LogSource.summarize   (firstline.ports.logs)
                                                               │
                                     NamedLogSource (firstline.connectors.logs.source)
                                       1. prepare(): validate name/args/tenant/window, render template
                                       2. backend.fetch(PreparedQuery) -> FetchResult  (loki|datadog|elastic|fake)
                                       3. build_summary(): buckets, templates (safety.logmask), samples
```

Files:

| File | Responsibility |
| --- | --- |
| `firstline/ports/__init__.py` | Package marker (docstring only; other Phase 1 parts add ports too) |
| `firstline/ports/logs.py` | `LogQuery`, `LogSummary`, `TimeBucket`, `ErrorKind`, `LogSource`, `LogQueryError`, `LogSourceError` |
| `firstline/safety/logquery.py` | Injection-safe named-query templates: value allowlist, placeholder rules, rendering |
| `firstline/safety/logmask.py` | `template_of(message)` and `mask_sample(message, redactor)` |
| `firstline/config.py` | `logs:` section models (additive) |
| `firstline/connectors/logs/base.py` | `LogRecord`, `PreparedQuery`, `FetchResult`, `LogBackend`, error wrapping, header auth |
| `firstline/connectors/logs/named.py` | `prepare(cfg, query, now)`: validation, window alignment, rendering, error filters |
| `firstline/connectors/logs/summary.py` | `build_summary(...)` |
| `firstline/connectors/logs/source.py` | `NamedLogSource` (the `LogSource` implementation) and `build_backend` |
| `firstline/connectors/logs/{loki,datadog,elastic}.py` | Backends |
| `firstline/connectors/logs/fake.py` | `FakeLogBackend`, `FakeLogSource` |
| `firstline/connectors/logs/doctor.py` | `check_logs(...)` for `firstline doctor` |

## Port (`firstline.ports.logs`)

```python
class LogQueryError(ValueError): ...  # invalid for this config; nothing was sent


class LogSourceError(Exception):
    retryable: bool = False  # backend failed


class LogQuery(BaseModel):  # frozen, extra=forbid
    name: str  # [a-z][a-z0-9_]{0,63}
    args: dict[str, StrictStr | StrictInt] = {}
    start: datetime  # aware
    end: datetime  # aware, > start, end - start <= 7 days (hard cap)
    errors_only: bool = False
    tenant: str | None = None  # set by code from LogsConfig.tenant_for(case.reporter_org)


class TimeBucket(BaseModel):
    start: datetime
    count: int


class ErrorKind(BaseModel):
    template: str
    count: int
    first_seen: datetime
    last_seen: datetime


class LogSummary(BaseModel):
    query: str
    source: str
    start: datetime
    end: datetime
    errors_only: bool
    bucket_seconds: int
    total: int
    buckets: list[TimeBucket]
    error_kinds: list[ErrorKind]
    distinct_kinds: int
    sampled: int
    truncated: bool
    samples: list[str] = []


class LogSource(Protocol):
    def summarize(self, query: LogQuery, *, redactor: Redactor | None = None) -> LogSummary: ...
```

## Decisions

- **L1 One router, many backends.** The lane gets a single `LogSource` (`NamedLogSource`); the
  named query decides the backend. Backends implement an internal `LogBackend` protocol
  (`fetch(PreparedQuery) -> FetchResult`, `check(now) -> str`) under `firstline.connectors.logs`.
  Validation, window handling and summarization are written once and shared, including by the fake.
- **L2 Errors.** Invalid queries raise `LogQueryError(ValueError)` before any network call. Backend
  failures raise `LogsRetryableError(RetryableError, LogSourceError)` or
  `LogsPermanentError(PermanentError, LogSourceError)`: the worker keeps its retry/dead-letter
  behaviour, and a lane can catch `LogSourceError` from `firstline.ports` without importing
  connectors (import-linter). Malformed responses are permanent.
- **L3 Redactor is a keyword argument.** `summarize(query, *, redactor=None)`. Samples need the
  case's `Redactor` so log values get the same `<KIND_xxxxxx>` placeholders as the ticket and are
  recorded as originals for the post-model scrub. Samples enabled without a redactor is a
  `LogQueryError` (fail closed).
- **L4 Samples are an operator switch.** `samples: 0..10` per named query, default 0. The model
  cannot turn them on. One sample per top error kind (most recent record), up to `samples`.
- **L5 Named queries are config.** `logs.queries.<name>`: `backend`, `description` (shown to the
  model), `template`, `params`, optional `indexes`, `error_filter`, `samples`. Model output picks a
  name and typed args only.
- **L6 Placeholders.** `${name}`. In Loki and Datadog (string) templates every placeholder must be
  written inside double quotes exactly as `"${name}"`; any other `${` is a config error. In
  Elasticsearch templates (a JSON/YAML object) a placeholder must be a whole string value
  (`"${name}"`) and may not appear under `query_string`, `simple_query_string`, `regexp`,
  `wildcard`, `intervals`, `script`, `script_score` or `runtime_mappings`. Every declared param must
  be used, every placeholder declared. `tenant` is reserved for the tenant value.
- **L7 Value allowlist.** String and enum values, and tenant values, must fullmatch
  `[A-Za-z0-9 _.:/@+=,-]+` (ASCII only: no quotes, backslash, backtick, braces, pipes, parens,
  `*`, `?`, newlines) and respect `max_length` (default 64, at most 256; tenant 128). Rendering
  re-checks every value and escapes `\` and `"` for string templates (defence in depth); JSON
  templates take typed values (ints stay ints). Types: `string`, `enum` (operator `values`, also
  allowlisted), `int` (`minimum`/`maximum`; a decimal string is accepted). Unknown or missing args
  are errors. All params are required (no defaults: YAGNI).
- **L8 Tenant.** `LogsConfig.tenants` maps `Case.reporter_org` (exact string) to a tenant value;
  `LogsConfig.tenant_for(org)` returns it or `None`. A query whose template uses `${tenant}` is
  tenant-scoped and raises `LogQueryError` when `LogQuery.tenant` is `None`; it never runs
  unscoped. The summary does not echo the tenant or the args.
- **L9 Window.** `LogQuery` hard-caps the window at 7 days; `prepare` enforces
  `logs.max_window_hours` (default 24, at most 168) and clamps `end` to now. The window is then
  aligned outward to whole buckets (UTC epoch multiples) so all three backends agree on bucket
  edges. The summary reports the aligned window actually queried.
- **L10 Buckets.** Width is the smallest of 60s, 5m, 15m, 30m, 1h, 3h, 6h, 12h giving at most 24
  buckets. `total == sum(bucket counts)` always; counts come from the backend's aggregation, so they
  stay exact when line fetching is truncated. Bucket points are mapped to the bucket that contains
  them; points outside the window are dropped.
- **L11 Lines are capped.** `logs.max_records` (default 1000, at most 10 000) newest lines are
  fetched (page size at most 1000, at most 20 pages) to group into error kinds. `truncated` is true
  when fewer lines were grouped than `total`, or when a page cap stopped fetching.
- **L12 Error-only filter.** Per-query `error_filter`, else a backend default: Loki
  `|~ "(?i)(error|exception|fatal|panic|critical)"` appended to the pipeline; Datadog
  `(<query>) status:(error OR critical OR alert OR emergency)`; Elasticsearch
  `{"terms": {<level_field>: [error, ERROR, Error, fatal, FATAL, critical, CRITICAL]}}`. Error
  filters may not contain placeholders.
- **L13 Templates (error kinds).** `safety.logmask.template_of`: NFKC + drop format characters,
  first non-blank line, at most 1000 chars in; URLs → `<URL>`; every `safety.redact` detector hit →
  `<EMAIL>`, `<PHONE>`, `<SECRET>`, `<CARD>`, `<IP>`; then timestamps `<TS>`, UUIDs `<UUID>`, IPv6
  and dotted quads `<IP>`, and per word (`[A-Za-z0-9_-]+`): numbers `<NUM>` (a short unit suffix is
  kept: `3000ms` → `<NUM>ms`), hex of 8+ or `0x…` → `<HEX>`, words holding a known secret prefix →
  `<TOKEN>`, other words with a digit and a letter of length ≥ 4 → `<ID>`, letter-only words of
  16+ chars with many case changes, or 32+ chars, → `<TOKEN>`. Whitespace collapsed, at most 300
  chars out. Fail closed: if any redact detector still matches, the template is `<UNPARSEABLE>`.
- **L14 Samples.** `mask_sample`: normalised, first 500 chars, newlines as ` | `, URLs → `<URL>`,
  then `redactor.redact` (case placeholders), then UUID/HEX/TOKEN/ID masking that leaves
  `<KIND_xxxxxx>` placeholders alone, numbers of 6+ digits and dotted runs of 4+ numbers → `<NUM>`.
  Any `RedactionError` or residual detector hit drops the sample.
- **L15 Read-only HTTP.** Built on `connectors.http.read_only_client`. Loki: GET only
  (`/loki/api/v1/query_range`, `/loki/api/v1/labels`). Datadog: POST only to
  `/api/v2/logs/events/search` and `/api/v2/logs/analytics/aggregate` (search endpoints).
  Elasticsearch/OpenSearch: POST only to `/<indexes>/_search` for the indexes the named queries
  declare. Timeout `logs.timeout_seconds` (default 20). Secrets go through an `httpx.Auth`
  (headers), never into the client's default headers.
- **L16 Loki.** Counts: `sum(count_over_time(<query> [<w>s]))` over `query_range` with
  `step=<w>s`, evaluated at bucket ends (a point at `t` counts `(t-w, t]` and goes to bucket
  `t-w`). Lines: `direction=backward`, pages by moving `end` to the oldest timestamp seen; level
  from the `level` or `detected_level` stream label. Auth: bearer `token`, or basic
  `username` + `token` (Grafana Cloud); optional `org_id` → `X-Scope-OrgID`.
- **L17 Datadog.** Counts from the aggregate API (`count`, `timeseries`, interval `Nm`/`Nh`);
  lines from events search, `sort: -timestamp`, cursor paging (`meta.page.after`); a repeated
  cursor is a permanent error. `site` is one of the Datadog sites; keys via `DD-API-KEY` and
  `DD-APPLICATION-KEY`.
- **L18 Elasticsearch/OpenSearch.** One `_search` per page: `bool.filter` = rendered template
  (+ error filter) + `range` on `timestamp_field`; first page carries a `date_histogram`
  (`fixed_interval`, `min_doc_count: 0`, `extended_bounds`); paging by `search_after` on the
  timestamp sort. `_source` limited to timestamp/message/level fields (dotted paths resolved flat
  or nested). Auth: `api_key` (`Authorization: ApiKey`) or basic `username` + `password`.
- **L19 Doctor.** `firstline doctor` prints the logs section (backends, named queries, tenant
  mappings), checks backend secrets (warning offline, error online), and online makes one cheap
  read per backend: Loki `labels` for the last 5 minutes, Datadog an events search for the last
  minute with limit 1, Elasticsearch `_search` with `size: 0, terminate_after: 1` on the first
  index group. The logic lives in `connectors/logs/doctor.py`; `cli.py` gains a few lines.
- **L20 Fakes and tests.** `FakeLogBackend` filters in-memory `LogRecord`s; `FakeLogSource` wraps
  it in `NamedLogSource` with an auto-built config, records calls, and can raise a given error.
  One contract suite (`tests/contract/log_source_contract.py`) runs against Loki, Datadog,
  Elasticsearch (respx routes serving synthetic, realistically shaped responses rendered from one
  canonical dataset) and the fake, and asserts the same summary. Hypothesis checks that no email,
  token or IP from raw lines reaches a summary, with samples on.

## Config (`logs:`)

```yaml
logs:
  max_window_hours: 24
  max_records: 1000
  max_kinds: 10
  timeout_seconds: 20
  tenants: { "Acme Example": acme }
  backends:
    loki-main: { type: loki, url: https://loki.example.com, token: env:LOKI_TOKEN }
    dd: { type: datadog, site: datadoghq.com, api_key: env:DD_API_KEY, app_key: env:DD_APP_KEY }
    es: { type: elasticsearch, url: https://search.example.com:9200, api_key: env:ES_API_KEY }
  queries:
    checkout_errors:
      backend: loki-main
      description: Checkout service lines for the ticket's customer
      template: '{app="checkout", tenant="${tenant}"} |= "${text}"'
      params: { text: { type: string, max_length: 64 } }
```

`FirstlineConfig.logs: LogsConfig | None = None`. Deviation from the PLAN sketch (a list with
`tenant_label`): named backends plus named queries, with tenant placement explicit in each template.

## Amendments made during the build

Reviews and automated security reviews tightened several decisions. The code follows these;
the ledger rulings are listed in the hand-over note.

- L7 / L8: `render_text`/`render_json` take the tenant only through a `tenant=` keyword. A
  `tenant` key in the args is rejected, by both the renderers and `LogQuery`. Values must be
  `str` or non-bool `int`. Placeholders must be the whole content of a double-quoted literal. The
  scanner honours backslash escapes, and in LogQL a backtick string holding `"` is rejected.
- L13 / L14 (masking):
  - URLs of any scheme become `<URL>`.
  - Base64-like runs (20+ characters with upper, lower and digit) become `<TOKEN>`.
  - Credential values after secret-like keys become `<SECRET>`. Keys can be quoted or
    unquoted, use `=`, `:` or `=>`, and be camelCase or compound. The whole value is masked
    unless another `key=` pair follows.
  - `%40` is decoded before detection.
  - Digit groups joined by `-` or `_` become `<NUM>`.
  - MAC addresses become `<MAC>`.
  - IPv6 is masked by hex-only colon runs. A run glued to a non-hex letter is an identifier
    unless it has 3+ colons.
  - Control characters and ANSI sequences are dropped. `\r` is a line break.
  - When the 1000-character window is cut, any trailing digit-group run is trimmed first.
  - A value split across a line break makes the template `<UNPARSEABLE>` or drops the sample.
    Samples are also dropped when a masked value ends at a line break and the next line
    continues.
- L16: Loki counts are evaluated 1 ns before each bucket end, so Loki's `(t-w, t]` range equals
  the summary's `[start, end)` bucket.
- L2: once validation passes, `summarize` raises only `LogQueryError` or `LogSourceError`. That
  includes a missing secret, malformed data and transport `OSError`. `LogsRetryableError`
  carries `retry_after`, from `Retry-After` or, for Datadog, `X-RateLimit-Reset`.
- L10: partial backend results raise instead of being summarised. Elasticsearch `timed_out` and
  Datadog `meta.status: timeout` are retryable. Elasticsearch `_shards.failed > 0` is permanent.
- Backends tolerate individual malformed records. A missing message becomes `""`. Records and
  buckets without a usable timestamp or count are skipped.

## Known limits

- Unprefixed lower-case-only tokens shorter than 32 chars are not recognised as tokens.
- Short IPv6 forms (≤ 2 colons) glued directly to a word, such as `payment::1`, are left alone,
  because they look like scope operators.
- `safety.redact` does not see dot-separated card numbers, spaced SSNs, or a phone area code
  split across a line. Samples (opt-in) can show them. Templates mask every digit.
- A credential key at the end of a line does not mask a value on the next line, in samples.
- OPEN, fix recommended before merge: credential keys written with escaped quotes (JSON inside a
  JSON string, `\"password\":\"letmein\"`) are not masked in templates or samples. The fix is
  one line, `_CREDENTIAL_SEPARATOR = r"(?:\\*[\"'])?\s*(?:=>|[=:])\s*"`, with the full suite
  passing.
- Over-masking is accepted:
  - mixed-case paths with a digit become `<TOKEN>`;
  - all-hex colon chains such as `A::B::C` and `12:34:56:789` become `<IP>`;
  - loggers named like `*Token*` or `*Password*` lose their message;
  - Rust panics and tracebacks often yield no sample.
- Loki and Elasticsearch paging can skip lines that share the boundary timestamp. Counts stay
  exact.
- `reporter_org` is not set by the Jira reader yet, so tenant-scoped queries need a source that
  fills it.
