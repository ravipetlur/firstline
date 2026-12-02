# Phase 1 Admin UI Implementation Plan

> **Design history.** This is the plan this part of Firstline was built from, kept as a record. The code and the README are the source of truth.

**Goal:** `firstline ui` serves a keyboard-first admin UI (Review Inbox, Tickets/timeline, Autonomy + kill switch, Metrics, Spend) over the SQLite store, writing only audited review labels, autonomy settings and the kill switch.

**Architecture:** Store additions (reviews, case snapshots, autonomy settings that Writeback reads at write time) and a pure `firstline.eval` (Wilson bound, evidence, promotion gate) sit under a new optional `firstline.ui` package: Starlette + Jinja2 server-rendered pages, one vanilla JS file, vendored fonts. Read queries live in `firstline.ui.queries.*`; the only writes go through `firstline.ui.commands`.

**Tech Stack:** Python 3.12, Starlette, Jinja2, uvicorn, sqlite3, pydantic (config), typer (CLI), pytest + Starlette `TestClient`.

**Spec:** `docs/design-history/specs/2026-12-02-phase1-admin-ui-design.md` (read it first). Visual source of truth: `DESIGN.md` (read it in full before any template or CSS work).

## Global Constraints

- Gate after every task: `uv run pytest -q`, `uv run ruff check .`, `uv run ruff format --check .`, `uv run pyright` (strict, 0 errors), `uv run lint-imports` — all green.
- Tests run with the network blocked (pytest-socket, unix sockets allowed). Use `TestClient(app, base_url="http://127.0.0.1")` (the default `testserver` host fails the local-mode Host check).
- Test-first; one commit per task; commit message ends with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
- Synthetic data only: no real customer or company names anywhere (use `example.com`, `acme.example`, names like `maya`, `sam`).
- Safety model is non-negotiable: every action defaults to `shadow`; only `Writeback` writes externally; unreadable settings ⇒ kill switch on; caps `draft_pr ≤ shadow`, `field_suggestion ≤ suggest`.
- Shared files edited by parallel Phase 1 work — edits must be **additive** only: `packages/firstline/src/firstline/config.py`, `packages/firstline/pyproject.toml`, `firstline.example.yaml` (and its identical copy `packages/firstline/src/firstline/_examples/firstline.example.yaml`), `.importlinter`, `packages/firstline/src/firstline/cli.py`, `uv.lock`. Never edit `store/migrations/001_initial.sql`. Do not edit `DESIGN.md`.
- `firstline.ui` must never import `firstline.connectors`, `firstline.llm`, `firstline.actions.writeback`, `firstline.app`, `firstline.engine`, `firstline.lanes`, `firstline.replay`, `firstline.tools`, `firstline.cli` (enforced in Task 5).
- UI copy follows DESIGN.md "Copy": plain verbs ("Mark useful", "Mark wrong", "Stop everything", "Promote to auto"), say what happens ("Shadow: computed, nothing written to Jira."), numbers in mono with units (`$0.84`, `4:51`, `212 reviews`).
- Audit actor for every UI write is `ui:<reviewer>`; `reviews.reviewer` holds the bare name.

## Review Focus

1. **Hostile ticket text (XSS).** Redacted titles, excerpts, note lines and reasons are attacker-controlled; they must render escaped everywhere (Jinja autoescape on, no `|safe` on data, JSON for JS via `|tojson`). Test pinned in Task 7.
2. **Engine holding the write lock.** A UI write while the engine holds `BEGIN IMMEDIATE` must end as HTTP 503 "Database busy, try again", never a 500 or a hang past the busy timeout. Test pinned in Task 5.
3. **Fresh or empty database.** No runs, ledger, reviews or settings: every view returns 200 with an empty state. Tests pinned in Tasks 5, 7, 8, 9, 10.
4. **Relabeling / two tabs.** Labeling the same proposal twice is allowed; only the latest label counts toward agreement. Test pinned in Task 1.
5. **Kill switch set in config.** With `safety.kill_switch: true`, the strip shows it as engaged "set in firstline.yaml", resume is refused with that explanation, and Writeback stays capped even if settings say `auto`. Tests pinned in Tasks 2 and 9.

---

### Task 1: Store — reviews and case snapshots

**Files:**
- Create: `packages/firstline/src/firstline/store/migrations/003_ui_reviews.sql`
- Create: `packages/firstline/src/firstline/store/reviews.py`
- Create: `packages/firstline/src/firstline/store/cases.py`
- Modify: `packages/firstline/src/firstline/store/__init__.py` (export the new names)
- Test: `tests/store/test_reviews.py`, `tests/store/test_cases.py`, `tests/store/test_migrations.py`

**Interfaces:**
- Produces:
  - `firstline.store.reviews`: `REVIEWABLE_OUTCOMES: tuple[str, ...] = ("shadowed", "suggested")`, `LABELS = ("useful", "wrong")`, `@dataclass(frozen=True) class LabelCounts: useful: int; wrong: int` (property `total`), `class ReviewStore(conn, *, clock=utcnow)` with `add(outbox_id: int, label: str, *, reviewer: str, reason: str | None = None, actor: str | None = None) -> int` and `counts_by_kind() -> dict[str, LabelCounts]`.
  - `firstline.store.cases`: `class CaseSnapshotStore(conn, *, clock=utcnow)` with `record(*, source: str, key: str, revision: str, title: str, excerpt: str, withheld: str | None = None) -> None`.

Schema (exact):
```sql
CREATE TABLE reviews (
    id INTEGER PRIMARY KEY,
    outbox_id INTEGER NOT NULL REFERENCES outbox (id),
    kind TEXT NOT NULL,
    label TEXT NOT NULL CHECK (label IN ('useful', 'wrong')),
    reason TEXT,
    reviewer TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX reviews_outbox_idx ON reviews (outbox_id, id);
CREATE INDEX reviews_reviewer_idx ON reviews (reviewer, created_at);

CREATE TABLE case_snapshots (
    source TEXT NOT NULL,
    key TEXT NOT NULL,
    revision TEXT NOT NULL,
    title TEXT NOT NULL,
    excerpt TEXT NOT NULL,
    withheld TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (source, key, revision)
);
```

- [ ] **Step 1: Write the failing tests**
  - `test_migrations.py::test_migration_versions_are_unique` — collect `int(prefix)` of every `store/migrations/NNN_*.sql` via `importlib.resources`; assert no duplicates (fails at merge time if another branch adds a second `002`).
  - `test_migrations.py::test_fresh_db_has_ui_tables` — `open_db(":memory:")`; `reviews` and `case_snapshots` exist; `MAX(schema_version) >= 2`.
  - `test_reviews.py::test_add_label_records_row_and_audit` — insert an outbox row (`kind='internal_note'`, `outcome='shadowed'`), `add(id, "useful", reviewer="maya", reason="  clear  ")` → row has `kind='internal_note'`, `reason='clear'`, `reviewer='maya'`, `created_at` = injected clock ISO; one audit row `event='review.label'`, `actor='maya'` (or the `actor` arg when given), detail `{"outbox_id", "kind", "label", "has_reason": true}` (no reason text in the audit).
  - `test_reviews.py::test_add_rejects_bad_label_and_unreviewable_rows` — `ValueError` for label `"meh"`, empty reviewer, reviewer over 64 chars, reason over 500 chars, and an outbox row whose outcome is `written`; `LookupError` for a missing outbox id; nothing inserted in any case.
  - `test_reviews.py::test_blank_reason_stored_as_null`.
  - `test_reviews.py::test_counts_use_latest_label_per_proposal` — row A: useful then wrong (latest wrong); row B: useful; row C (slack_message): wrong → `{"internal_note": LabelCounts(useful=1, wrong=1), "slack_message": LabelCounts(0, 1)}`.
  - `test_cases.py::test_record_upserts_snapshot` — record twice for the same `(source,key,revision)` with different titles → one row, latest title; `withheld` stored.

- [ ] **Step 2: Run them, expect failures** — `uv run pytest tests/store -q` → ImportError / missing tables.

- [ ] **Step 3: Implement** the migration and both stores. `add` validates, then in one `transaction(conn)` inserts the review and calls `audit(...)`. `counts_by_kind` uses a window/subquery picking the max `id` per `outbox_id`.

- [ ] **Step 4: Run** `uv run pytest tests/store -q` → PASS; full gate green.

- [ ] **Step 5: Commit** — `git add` the files above; `git commit -m "store: reviews and case snapshots (migration 002)"`.

---

### Task 2: Autonomy modes in settings; Writeback reads them at write time

**Files:**
- Modify: `packages/firstline/src/firstline/store/settings.py`
- Modify: `packages/firstline/src/firstline/actions/writeback.py` (constructor kwarg + mode resolution in `submit`)
- Modify: `packages/firstline/src/firstline/app.py` (pass `config_kill_switch=cfg.safety.kill_switch` to `Writeback`)
- Modify: `packages/firstline/src/firstline/cli.py` (`doctor` autonomy table: additive `settings` column)
- Test: `tests/store/test_settings_autonomy.py`, `tests/actions/test_writeback_settings.py`, `tests/test_cli.py` (one added test)

**Interfaces:**
- Consumes: `firstline.autonomy.{ActionKind, Mode, MODE_CAPS, effective_mode}`.
- Produces (in `firstline.store.settings`):
  - `AUTONOMY_PREFIX = "autonomy."`; `def autonomy_key(kind: ActionKind) -> str` → `"autonomy.internal_note"`.
  - `SettingsStore.autonomy_override(kind: ActionKind) -> Mode | None` — `None` when unset; raises `ValueError` for an unparseable value; `sqlite3.Error` propagates.
  - `SettingsStore.autonomy_mode(kind: ActionKind, default: Mode) -> Mode` — never raises: override, else `default`; invalid value or `sqlite3.Error` ⇒ `min(default, Mode.SHADOW)` with a `log.warning` (no value in the message).
  - `SettingsStore.set_autonomy(kind: ActionKind, mode: Mode, *, actor: str, evidence: dict[str, Any] | None = None) -> None` — `ValueError` if `mode > MODE_CAPS[kind]`; in one transaction: `set(autonomy_key(kind), mode.value, actor=actor)` plus `audit(event="autonomy.set", detail={"kind", "from", "to", "evidence"})` where `from` is the previous effective setting (override or `None`).
  - `Writeback(..., config_kill_switch: bool = False)`; in `submit`, mode = `effective_mode(kind, self._settings.autonomy_mode(kind, self._autonomy.get(kind, Mode.OFF)), kill_switch=self._config_kill_switch or self._kill_switch())`.

- [ ] **Step 1: Write the failing tests**
  - `test_settings_autonomy.py::test_override_roundtrip_and_key_format` — unset → `None`; `set_autonomy(INTERNAL_NOTE, AUTO, actor="ui:maya")` → `autonomy_override` is `AUTO`; raw row key is `autonomy.internal_note`, value `auto`.
  - `test_settings_autonomy.py::test_set_autonomy_refuses_above_cap` — `DRAFT_PR`→`SUGGEST` and `FIELD_SUGGESTION`→`AUTO` raise `ValueError`; no settings or audit rows written.
  - `test_settings_autonomy.py::test_set_autonomy_audits_from_to_and_evidence` — two changes; last `autonomy.set` detail is `{"kind": "internal_note", "from": "suggest", "to": "auto", "evidence": {...}}`, actor `ui:maya`.
  - `test_settings_autonomy.py::test_autonomy_mode_fails_closed` — invalid stored value `"turbo"` with default `AUTO` ⇒ `SHADOW`; with default `OFF` ⇒ `OFF`; closed connection ⇒ `SHADOW` (default `AUTO`).
  - `test_writeback_settings.py` (reuse the `Env` pattern from `tests/actions/test_writeback.py`; a new helper is fine):
    - `test_settings_override_promotes_to_auto_and_writes` — config `{INTERNAL_NOTE: SHADOW}`; settings `AUTO` ⇒ `WRITTEN`, note posted.
    - `test_settings_override_demotes` — config `AUTO`, settings `SHADOW` ⇒ `SHADOWED`, nothing posted.
    - `test_settings_override_still_capped` — raw `settings.set("autonomy.draft_pr", "auto")` (bypassing `set_autonomy`) still yields mode `shadow` for a DRAFT_PR proposal (outbox `mode='shadow'`).
    - `test_config_kill_switch_caps_settings_override` — `config_kill_switch=True`, settings `AUTO` ⇒ `SHADOWED`.
    - `test_invalid_override_reads_as_shadow` — raw value `"turbo"`, config `AUTO` ⇒ `SHADOWED`.
  - `tests/test_cli.py::test_doctor_shows_settings_override` — DB with `autonomy.internal_note=suggest`; `doctor --offline` output has a row `internal_note  shadow  suggest  suggest` (columns `action`, `configured`, `settings`, `effective`; `-` when unset).

- [ ] **Step 2: Run, expect failures.**
- [ ] **Step 3: Implement** the settings methods, Writeback change, `build_app` wiring, doctor column (doctor reads overrides with its read-only connection; an invalid value prints `invalid` and the effective column applies the fail-closed rule).
- [ ] **Step 4: Run** the new tests plus `tests/actions tests/store tests/test_app.py tests/test_cli.py tests/test_replay_e2e.py` → PASS; gate green.
- [ ] **Step 5: Commit** — `"writeback: read autonomy modes from settings at write time"`.

---

### Task 3: Evidence — Wilson bound, promotion gate, config sections

**Files:**
- Create: `packages/firstline/src/firstline/eval/__init__.py`, `eval/wilson.py`, `eval/agreement.py`
- Modify: `packages/firstline/src/firstline/config.py` (additive: `PromotionConfig`, `UIConfig`, two fields on `FirstlineConfig`)
- Modify: `firstline.example.yaml` and `packages/firstline/src/firstline/_examples/firstline.example.yaml` (identical additions)
- Test: `tests/eval/test_wilson.py`, `tests/eval/test_agreement.py`, `tests/test_config.py` (added tests)

**Interfaces:**
- Consumes: `ReviewStore.counts_by_kind()` (Task 1), `MODE_CAPS`.
- Produces:
  - `firstline.eval.wilson`: `Z_95 = 1.959963984540054`; `wilson_lower_bound(successes: int, total: int, *, z: float = Z_95) -> float` (0.0 for total 0; `ValueError` unless `0 <= successes <= total`).
  - `firstline.eval.agreement`: `@dataclass(frozen=True) class Evidence: kind: ActionKind; useful: int; wrong: int; bar: float` with properties `reviews: int`, `agreement: float | None`, `lower_bound: float`, `clears_bar: bool` (`reviews > 0 and lower_bound >= bar`), and `to_audit() -> dict[str, object]`; `gather_evidence(conn: sqlite3.Connection, bars: Mapping[ActionKind, float]) -> dict[ActionKind, Evidence]` (every `ActionKind` present); `promotion_blocker(kind: ActionKind, target: Mode, ev: Evidence) -> str | None`; `pct(x: float) -> str` (`"94%"`, floor) and `pct1_floor(x: float) -> str` (`"89.8%"`, floor to one decimal).
  - `firstline.config`: `DEFAULT_BARS: dict[ActionKind, float] = {INTERNAL_NOTE: 0.80, SLACK_MESSAGE: 0.85, FIELD_SUGGESTION: 0.90, DRAFT_PR: 0.95}`; `class PromotionConfig(_Model): bars: dict[ActionKind, float]` (default `DEFAULT_BARS`; missing kinds filled; each `0 < bar <= 1` else validation error); `class UIConfig(_Model): auth_token: SecretRef | None = None`; `FirstlineConfig.promotion: PromotionConfig`, `FirstlineConfig.ui: UIConfig`.

Blocker copy (exact):
- above cap: `f"Capped at {cap.value}: {kind.value} never goes above {cap.value}."`
- auto, no reviews: `"No reviews yet. Mark this action's proposals in the Review Inbox to build evidence."`
- auto, below bar: `f"Lower bound {pct1_floor(lb)} is below the bar of {pct(bar)} ({n} reviews, {pct(agreement)} agreement). More useful reviews raise it."`
- otherwise `None` (off/shadow/suggest within cap are never blocked).

- [ ] **Step 1: Write the failing tests**
  - `test_wilson.py::test_known_values` (`pytest.approx(..., abs=1e-4)`): `(0,0)→0.0`, `(1,1)→0.2065`, `(10,10)→0.7225`, `(94,100)→0.8752`, `(199,212)→0.8979`, `(0,10)→0.0`, `(35,35)→0.9011`, `(34,34)→0.8985`, `(45,50)→0.7864`, `(8,10)→0.4902`.
  - `test_wilson.py::test_rejects_bad_counts` — `(-1,5)`, `(6,5)`, `(1,0)` raise `ValueError`.
  - `test_wilson.py::test_monotone_in_successes_and_below_point_estimate` — hypothesis over `0<=s<=n<=500`: `lb <= s/n` and `lb(s,n) <= lb(s+1,n)` when `s<n`.
  - `test_agreement.py::test_evidence_properties` — `Evidence(INTERNAL_NOTE, 94, 6, 0.9)`: `reviews == 100`, `agreement == 0.94`, `lower_bound ≈ 0.8752`, `clears_bar is False`; `Evidence(..., 0, 0, 0.8)`: `agreement is None`, `clears_bar is False`.
  - `test_agreement.py::test_gather_evidence_from_reviews` — seeded reviews (latest-per-proposal) map to the right kinds; kinds without reviews have 0/0 with their configured bar.
  - `test_agreement.py::test_promotion_blocker_messages` — exact strings for: `DRAFT_PR→SUGGEST` (cap), `FIELD_SUGGESTION→AUTO` (cap), `INTERNAL_NOTE→AUTO` with 0 reviews, with 34/0 at bar 0.9 (`"Lower bound 89.8% is below the bar of 90% (34 reviews, 100% agreement). More useful reviews raise it."`); `None` for 35/0 at bar 0.9 and for `SLACK_MESSAGE→SUGGEST` with 0 reviews.
  - `test_config.py::test_promotion_and_ui_defaults` — example config loads; `promotion.bars[INTERNAL_NOTE] == 0.80`; `ui.auth_token is None`; partial `bars: {internal_note: 0.7}` fills the others from defaults; `bars: {internal_note: 0}` and `1.5` are config errors; `ui: {auth_token: env:FIRSTLINE_UI_TOKEN}` parses to a `SecretRef`.

- [ ] **Step 2: Run, expect failures.**
- [ ] **Step 3: Implement.** Example YAML addition (both copies, after `safety:`):
```yaml
promotion:                     # an action may go to `auto` only when the 95% Wilson lower bound
  bars:                        # of its review agreement (useful / reviewed) clears its bar
    internal_note: 0.80
    slack_message: 0.85
    field_suggestion: 0.90     # capped at suggest: never auto
    draft_pr: 0.95             # capped at shadow: never auto

ui:
  # auth_token: env:FIRSTLINE_UI_TOKEN   # required to bind `firstline ui` beyond localhost
```
- [ ] **Step 4: Run** new tests + `tests/test_config.py tests/test_cli.py` (the packaged example must stay byte-identical) → PASS; gate green.
- [ ] **Step 5: Commit** — `"eval: Wilson lower bound, evidence and the promotion gate"`.

---

### Task 4: Worker records redacted case snapshots

**Files:**
- Modify: `packages/firstline/src/firstline/engine/worker.py` (construct `CaseSnapshotStore(conn)` in `__init__`; one call in `_process` right after `self._active[case.key] = redactor`)
- Test: `tests/engine/test_worker_snapshots.py`

**Interfaces:**
- Consumes: `CaseSnapshotStore.record` (Task 1), `scrub(text, *, originals, allowed_hosts)`.
- Produces: rows in `case_snapshots`; constants `SNAPSHOT_TITLE_CHARS = 200`, `SNAPSHOT_EXCERPT_CHARS = 600` in `worker.py`.

Rule: title = `redacted.title[:200]`, excerpt = `redacted.body[:600]`; run `scrub(title + "\n" + excerpt, originals=redactor.originals, allowed_hosts=self._allowed_hosts)`; if any violation starts with `leak:` or `pii:` store `title=""`, `excerpt=""`, `withheld="scrub"`; mention/link violations do not withhold (the snapshot never leaves the store). A `sqlite3.Error` while recording is logged (`log.warning` with the job id only) and does not fail the job.

- [ ] **Step 1: Write the failing tests** (build the pipeline the way `tests/test_app.py` / `tests/engine` do, or call `run_replay` into `tmp_path`):
  - `test_snapshot_is_redacted` — a case whose body contains `jane@acme.example` and a phone number: snapshot excerpt contains neither original and does contain the redaction placeholder; title stored.
  - `test_snapshot_truncates` — 5,000-char body ⇒ excerpt length 600; 500-char title ⇒ 200.
  - `test_snapshot_withheld_on_leak` — monkeypatch `firstline.engine.worker.scrub` to return a `leak:EMAIL` violation ⇒ row with empty title/excerpt and `withheld='scrub'`.
  - `test_snapshot_failure_does_not_fail_job` — drop the `case_snapshots` table before running ⇒ job still acked, runs `done`.
  - `test_replay_db_has_a_snapshot_per_job` — `run_replay` over `evals/fixtures/tickets` ⇒ every `jobs` row has a matching snapshot row, and no sensitive fixture value (reuse `sensitive_values()` from `tests/test_replay_e2e.py` by import or copy) appears in any snapshot.
- [ ] **Step 2: Run, expect failures.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** `uv run pytest tests/engine tests/test_replay_e2e.py -q` → PASS; gate green.
- [ ] **Step 5: Commit** — `"engine: record a redacted case snapshot per revision for the UI"`.

---

### Task 5: UI shell — extra, security, layout, status strip, design tokens, boundary contracts

Read `DESIGN.md` in full first.

**Files:**
- Modify: `packages/firstline/pyproject.toml` — add extra `ui = ["starlette>=0.41", "jinja2>=3.1", "uvicorn>=0.32"]`; then `uv lock` (network: `pypi.org`, `files.pythonhosted.org`) and `uv sync --all-packages --all-extras`.
- Modify: `.importlinter` — append two contracts (below).
- Create: `packages/firstline/src/firstline/ui/__init__.py` (docstring only; imports nothing web), `ui/net.py`, `ui/db.py`, `ui/security.py`, `ui/server.py`, `ui/queries/__init__.py`, `ui/queries/status.py`, `ui/commands.py` (empty `Refused` + `whoami` helpers for now), `ui/templates/base.html`, `ui/templates/_macros.html`, `ui/templates/login.html`, `ui/templates/error.html`, `ui/templates/placeholder.html` (temporary body for views later tasks replace), `ui/static/app.css`, `ui/static/app.js`, `ui/static/fonts/` (copy the seven woff2 files and three `OFL-*.txt` from `/private/tmp/claude-501/-Users-ravip-dev-personal-repo/75dcd023-06cf-45b1-8d4b-397beebc4b32/scratchpad/fonts/`), `ui/static/fonts/README.md` (family, version, license, source URL per file).
- Test: `tests/ui/__init__.py`, `tests/ui/conftest.py`, `tests/ui/test_security.py`, `tests/ui/test_shell.py`, `tests/ui/test_status.py`, `tests/test_import_contracts.py` (or extend the existing write-path test file)

`.importlinter` additions (exact):
```ini
[importlinter:contract:ui-boundary]
name = The admin UI reads the store; it never reaches connectors, the LLM, the engine or Writeback
type = forbidden
source_modules =
    firstline.ui
forbidden_modules =
    firstline.connectors
    firstline.llm
    firstline.actions.writeback
    firstline.app
    firstline.engine
    firstline.lanes
    firstline.replay
    firstline.tools
    firstline.cli

[importlinter:contract:web-framework]
name = Only firstline.ui may import the web framework
type = forbidden
source_modules =
    firstline
forbidden_modules =
    starlette
    jinja2
    uvicorn
allow_indirect_imports = True
ignore_imports =
    firstline.ui.** -> starlette
    firstline.ui.** -> jinja2
    firstline.ui.** -> uvicorn
```

**Interfaces:**
- Consumes: `SettingsStore.{kill_switch, autonomy_mode, autonomy_override}`, `KILL_SWITCH_KEY`, `effective_mode`, `ReviewStore`/`REVIEWABLE_OUTCOMES`, `FirstlineConfig` (`llm.budget`, `safety.kill_switch`, `autonomy`, `promotion`, `ui`).
- Produces:
  - `ui/net.py` (stdlib only, importable without the extra): `is_loopback(host: str) -> bool` (`localhost`, `127.0.0.0/8`, `::1`, bracketed `[::1]`); `host_without_port(host_header: str) -> str`.
  - `ui/db.py`: `ensure_schema(path: Path) -> None` (opens with `open_db` to migrate, then closes); `connect(path: Path) -> sqlite3.Connection` (plain `sqlite3.connect(..., isolation_level=None, timeout=5.0)`, `row_factory=sqlite3.Row`, `PRAGMA busy_timeout=5000`, `PRAGMA foreign_keys=ON`; no migrations).
  - `ui/security.py`: `REVIEWER_RE = re.compile(r"[A-Za-z0-9._-]{1,32}")`; `sanitize_reviewer(name: str) -> str` (invalid chars dropped, truncated, fallback `"reviewer"`); `class Signer(secret: bytes)` with `sign(payload: dict[str, str]) -> str`, `unsign(token: str) -> dict[str, str] | None`; `class SecurityMiddleware(BaseHTTPMiddleware)` (args: `token: str | None`, `signer: Signer`, `default_reviewer: str`) that sets `request.state.reviewer: str` and `request.state.csrf: str`; `async def read_form(request: Request) -> dict[str, str]` — parses `application/x-www-form-urlencoded` (or JSON) body with `urllib.parse.parse_qsl` (no python-multipart), checks the CSRF token (form `csrf` or header `X-CSRF-Token` vs cookie `fl_csrf`, `hmac.compare_digest`) unless the request carried a valid bearer token, raises `HTTPException(403)` otherwise.
    - Cookies: `fl_csrf` (random `secrets.token_urlsafe(32)`, set when absent), `fl_session` (signed `{"name": ..., "auth": "1"|"0"}`); both `HttpOnly`, `SameSite=Strict`, `Path=/`.
    - Local mode (`token is None`): any request whose `Host` is not loopback ⇒ 400 "Host not allowed".
    - Token mode: unauthenticated `GET` ⇒ 303 to `/login?next=<path>`; other methods ⇒ 401. Exempt: `/login`, `/static/*`, `/healthz`. `Authorization: Bearer <token>` authenticates (constant-time compare).
    - Any `POST` with `Sec-Fetch-Site: cross-site`, or with an `Origin` whose host differs from `Host` ⇒ 403.
  - `ui/server.py`: `create_app(cfg: FirstlineConfig, *, db_path: Path, default_reviewer: str, token: str | None = None, clock: Callable[[], datetime] = utcnow, secret: bytes | None = None) -> Starlette`; `serve(app: Starlette, *, host: str, port: int) -> None` (uvicorn, `server_header=False`, `proxy_headers=False`). Module-level helpers later tasks use: `render(request, template: str, context: dict[str, Any], *, status_code: int = 200) -> HTMLResponse` (adds `status`, `view`, `csrf`, `reviewer`, `killed` to every page) and `async def db_call(request, fn: Callable[[sqlite3.Connection], T]) -> T` (opens `connect(db_path)` in `run_in_threadpool`, closes it; `sqlite3.OperationalError` containing `locked`/`busy` ⇒ `HTTPException(503, "Database busy, try again.")`).
    - Routes in this task: `GET /` ⇒ 303 `/inbox`; `GET /inbox`, `/tickets`, `/autonomy`, `/metrics`, `/spend` ⇒ `placeholder.html` with the right `view` (replaced by Tasks 7–10); `GET|POST /login`; `POST /logout`; `POST /whoami` (`name` ⇒ re-signs `fl_session`; 303 back to `/inbox`); `GET /healthz` ⇒ `ok`; `/static` mount from package resources. Jinja `Environment(loader=PackageLoader("firstline.ui", "templates"), autoescape=True)`; filters `usd` (`$0.84`, 2 decimals; 4 decimals under `$0.01` and non-zero), `clock` (`m:ss`), `time` (renders `<time datetime="ISO">HH:MMZ</time>` — returns `Markup` built with escaping).
  - `ui/queries/status.py`: `@dataclass(frozen=True) class KillState: on: bool; source: Literal["config", "settings", "unreadable"] | None; at: str | None; by: str | None`; `@dataclass(frozen=True) class ModeRow: kind: ActionKind; configured: Mode; effective: Mode; overridden: bool`; `@dataclass(frozen=True) class StatusStrip: modes: list[ModeRow]; spend_today: Decimal; cap_today: Decimal; queue_depth: int; review_depth: int; last_intake: str | None; kill: KillState`; `read_status(conn: sqlite3.Connection, cfg: FirstlineConfig, now: datetime) -> StatusStrip`; `read_kill(conn, cfg) -> KillState`; `spend_between(conn, lo_iso: str, hi_iso: str) -> Decimal` (settled `actual_usd` + reserved `est_usd`, released ignored — reused by Task 10).
    - `kill.by` = actor of the newest `settings.set` audit row with detail key `kill_switch` and value `on`, with a leading `ui:` stripped; `kill.at` = that settings row's `updated_at`. Config switch on ⇒ `source="config"`. `SettingsStore.kill_switch()` true due to an exception ⇒ `source="unreadable"`.
    - `queue_depth` = `jobs` in `queued`/`leased`; `review_depth` = outbox rows with a reviewable outcome and no review; `last_intake` = max `updated_at` of settings keys `intake.cursor.%`.
  - `base.html` per DESIGN.md: 44px top bar (product mark "Firstline", current view name, `⌘K` keycap), main region, 28px fixed status strip (modes as stage chips, spend meter `$X / $Y today`, `queue N`, `review N`, `intake 4m ago`, kill switch button at the right in hazard yellow — `Stop everything` with keycap `⇧Esc`; when on: `KILLED <time> by <name> · nothing is being written` + `Resume…`), the `⌘K` overlay markup, resume dialog markup, `<meta name="csrf-token">`, inline head script applying `localStorage` theme before paint, `body.killed` + hazard-tape border when engaged.
  - `_macros.html`: `keycap(k)`, `stage(mode)` (DESIGN print stages: `OFF` struck, `SHADOW · not written` dashed+hatched, `SUGGEST · needs you` outline+accent tab, `AUTO · written` ink fill), `ladder(mode, cap)` (four squares off→auto filling left to right; squares above the cap drawn disabled).
  - `app.css`: every DESIGN.md token for light and dark (`prefers-color-scheme` plus `[data-theme]` override), `@font-face` for the three vendored families (`font-display: swap`, `unicode-range` per subset), type scale, 4px spacing scale, radii, no shadows except overlays, breakpoints (≥1100 two panes, 720–1099 overlay detail, <720 single column), `prefers-reduced-motion` rules.
  - `app.js` (vanilla, no build): theme toggle, `⌘K`/`Ctrl+K` palette (commands: Go to Inbox/Tickets/Autonomy/Metrics/Spend, Open ticket `<KEY>` when the query looks like `ABC-123` ⇒ `/tickets/find?key=`, Toggle theme, Set reviewer name, Stop everything), `G` then `I/T/A/M/S` within 1 s, hold `Shift+Esc` 1 s ⇒ POST `/kill state=on`, resume dialog (submit enabled only when the input equals `resume`), `?` shows a key help overlay, a `postForm(url, data)` helper sending `X-CSRF-Token` and `Accept: application/json`. Keys are ignored while typing in inputs. (`/kill` and `/tickets/find` arrive in Tasks 8–9; the JS may reference them now.)

`tests/ui/conftest.py` fixtures (used by every later UI test):
- `replay_db` (session scope): `run_replay(example cfg, evals/fixtures/tickets, evals/fixtures/fake_responses.yaml, db_path=<tmp>/replay.db, redaction_secret=b"ui-test")`; returns the path.
- `db(tmp_path, replay_db)`: a copy of the replay DB per test. `empty_db(tmp_path)`: `ensure_schema` on a new file.
- `cfg` (example config, paths resolved); `make_client(db_path, *, token=None, cfg=None, clock=None) -> TestClient` with `base_url="http://127.0.0.1"`; `csrf(client) -> str` (GET `/inbox` then read the `fl_csrf` cookie).
- `add_reviews(db_path, kind: ActionKind, useful: int, wrong: int, reviewer="sam")`: inserts synthetic outbox rows (`outcome='shadowed'`, synthetic `run_id`, `source='fake'`, `key='HIST-<n>'`) and one review each — for evidence tests.

- [ ] **Step 1: Write the failing tests**
  - `test_security.py::test_local_mode_rejects_foreign_host` — `GET /inbox` with header `Host: evil.example` ⇒ 400; with `Host: localhost:8765` ⇒ 200; `[::1]:8765` ⇒ 200.
  - `test_security.py::test_post_without_csrf_is_403` and `test_post_with_csrf_header_ok` (use `POST /whoami`).
  - `test_security.py::test_cross_site_post_is_403` — valid CSRF but `Sec-Fetch-Site: cross-site` ⇒ 403; `Origin: http://evil.example` ⇒ 403.
  - `test_security.py::test_token_mode_requires_login` — `GET /inbox` ⇒ 303 to `/login?next=/inbox`; wrong token at `/login` ⇒ 401 page with "Wrong token"; right token + name `maya` ⇒ 303, then `/inbox` 200 and page shows `maya`; `Authorization: Bearer <token>` works without cookie; `/healthz` and `/static/app.css` need no auth; a foreign `Host` is allowed in token mode.
  - `test_security.py::test_signer_rejects_tampering` and `test_sanitize_reviewer`.
  - `test_security.py::test_is_loopback` — `localhost`, `127.0.0.1`, `127.8.9.1`, `::1`, `[::1]` true; `0.0.0.0`, `10.0.0.1`, `example.com`, `` false.
  - `test_shell.py::test_every_view_renders_on_empty_db` — for `/inbox /tickets /autonomy /metrics /spend`: 200, contains the status strip (`data-testid="status-strip"`), the `⌘K` keycap, and `Stop everything`.
  - `test_shell.py::test_static_fonts_and_licenses_served` — each woff2 ⇒ 200 `font/woff2`; `OFL-GeistMono.txt` contains "SIL Open Font License"; the CSS has no `fonts.googleapis.com` / `gstatic` reference; no template references an external URL (`http://`/`https://` other than in the fonts README).
  - `test_shell.py::test_busy_database_is_503` — in the test, append a route to the returned app (`app.router.routes.append(Route("/_t", endpoint, methods=["POST"]))`) whose endpoint does `await db_call(request, lambda c: c.execute("INSERT INTO settings VALUES ('t','1','x')"))`; monkeypatch `firstline.ui.db.connect` to use `timeout=0.1` and `busy_timeout=100`; hold `BEGIN IMMEDIATE` on a second connection; POST `/_t` with CSRF ⇒ 503 and the body contains "Database busy, try again." (no new production route).
  - `test_status.py::test_status_on_replay_db` — modes all `shadow`; `review_depth` equals the count of `shadowed` outbox rows; `queue_depth == 0`; `spend_today` equals the sum of settled `actual_usd` (replay ran just now); `last_intake` not None.
  - `test_status.py::test_kill_state_settings_and_config` — `set_kill_switch(True, actor="ui:maya")` ⇒ `KillState(on=True, source="settings", by="maya", at=<iso>)`; config `safety.kill_switch=True` ⇒ `source="config"`; effective modes all ≤ shadow when on.
  - `tests/test_import_contracts.py::test_ui_contracts_present` — `.importlinter` contains `ui-boundary` and `web-framework`; and `lint_imports()` returns 0 (pattern: `tests/test_write_path_enforcement.py`).
- [ ] **Step 2: Run, expect failures.**
- [ ] **Step 3: Implement.** Keep `server.py` routing table explicit (`Route(...)` list) so later tasks append routes. Use `run_in_threadpool` for all DB work.
- [ ] **Step 4: Run** `uv run pytest tests/ui tests/test_import_contracts.py -q` → PASS; gate green (pyright strict covers the new package).
- [ ] **Step 5: Commit** — `"ui: app shell, security, status strip, design tokens and fonts"`.

---

### Task 6: CLI — `firstline ui` and `replay --db`

**Files:**
- Modify: `packages/firstline/src/firstline/cli.py` (additive: new `ui` command; new `--db` option on `replay`)
- Modify: `README.md` (short "Admin UI" section: the two commands below, localhost default, `ui.auth_token` for remote binds)
- Test: `tests/test_cli_ui.py`

**Interfaces:**
- Consumes: `firstline.ui.net.is_loopback` (stdlib-only), `firstline.ui.server.{create_app, serve}` (imported lazily inside the command; `ImportError` ⇒ `error: the admin UI needs the ui extra: pip install 'firstline[ui]'`, exit 1).
- Produces:
  - `firstline ui --config PATH [--db PATH] [--host 127.0.0.1] [--port 8765] [--reviewer NAME]`. `--db` overrides `store_path`. Token: `cfg.ui.auth_token.resolve("ui.auth_token")` when configured (missing env ⇒ `error: missing env var ...`, exit 1). Non-loopback host without a token ⇒ `error: binding <host> needs ui.auth_token: env:NAME in the config` exit 2. Reviewer default `sanitize_reviewer(getpass.getuser())`. Prints `Firstline UI: http://<host>:<port>  (database <path>)` then calls `serve`.
  - `firstline replay ... --db PATH`: keep the replay database at PATH (refuse an existing file: `error: <path> exists`, exit 1); without `--db` behaviour is unchanged.

- [ ] **Step 1: Write the failing tests** (monkeypatch `firstline.ui.server.serve` to record its args instead of serving):
  - `test_ui_serves_localhost_by_default` — exit 0; serve called with `host="127.0.0.1"`, `port=8765`; output names the DB path.
  - `test_ui_refuses_remote_bind_without_token` — `--host 0.0.0.0` ⇒ exit 2, message as above, serve not called.
  - `test_ui_remote_bind_with_token` — config with `ui: {auth_token: env:FL_UI_TOKEN}`, env set ⇒ exit 0, `create_app` received `token`; env unset ⇒ exit 1 `missing env var FL_UI_TOKEN`.
  - `test_ui_db_override` — `--db other.db` ⇒ the app's db path is `other.db` (assert via a monkeypatched `create_app`).
  - `test_replay_keeps_db` — `replay ... --db <tmp>/demo.db` ⇒ exit 0, file exists with `outbox` rows; running again ⇒ exit 1 `exists`.
- [ ] **Step 2: Run, expect failures.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** `uv run pytest tests/test_cli_ui.py tests/test_cli.py tests/test_replay_e2e.py -q` → PASS; gate green. Manual smoke: `uv run firstline replay evals/fixtures/tickets --config firstline.example.yaml --script evals/fixtures/fake_responses.yaml --db demo.db` then `uv run firstline ui --config firstline.example.yaml --db demo.db` (run in the background; `curl -s http://127.0.0.1:8765/healthz` ⇒ `ok`; stop it).
- [ ] **Step 5: Commit** — `"cli: firstline ui and replay --db"`.

---

### Task 7: Review Inbox

Read DESIGN.md "Signature Elements" 1–2, "Layout → Review Inbox", "Motion" first.

**Files:**
- Create: `packages/firstline/src/firstline/ui/queries/inbox.py`, `ui/templates/inbox.html`
- Modify: `ui/server.py` (replace the `/inbox` placeholder; add `POST /reviews`), `ui/commands.py` (`record_label`), `ui/static/app.js` (inbox module), `ui/static/app.css` (inbox styles)
- Test: `tests/ui/test_inbox.py`, `tests/ui/test_inbox_queries.py`

**Interfaces:**
- Consumes: `ReviewStore.add` (Task 1), `render`, `db_call`, `read_form` (Task 5).
- Produces:
  - `queries/inbox.py`: `@dataclass(frozen=True) class ProposalView: headline: str; sections: list[tuple[str, list[str]]]`; `proposal_view(kind: str, payload: dict[str, Any]) -> ProposalView` (note ⇒ headline = first line of the "Summary" section else the note title, sections = note sections; slack ⇒ headline = text, one section "Slack message" with text and link; field_suggestion ⇒ headline `route bug · p2 · export, regression`, one section "Field suggestion" with `route`, `priority`, `labels` lines and `needs review` when set; unknown kind ⇒ headline = kind, sections = sorted payload items). Reused by Task 8.
  - `@dataclass(frozen=True) class SimilarRef: key: str; title: str; score: float`; `@dataclass(frozen=True) class InboxItem: outbox_id: int; kind: ActionKind; mode: Mode; run_id: str; lane: str | None; source: str; key: str; revision: str; created_at: str; title: str | None; excerpt: str | None; withheld: bool; proposal: ProposalView; similar: list[SimilarRef]; cost_usd: Decimal`.
  - `pending_items(conn, *, limit: int = 100) -> tuple[list[InboxItem], int]` (oldest first; second value = total pending); `similar` comes from the same job's `triage` run `output_json.output.similar`; `cost_usd` = ledger spend for the item's run (Task 5 rule).
  - `@dataclass(frozen=True) class ReviewSession: reviewer: str; started_at: str | None; last_at: str | None; reviewed: int; useful: int; spent_usd: Decimal; previous_pace_s: float | None`; `review_session(conn, reviewer: str, now: datetime, *, gap: timedelta = timedelta(minutes=15)) -> ReviewSession` (labels chained backwards while consecutive gaps ≤ `gap`; if `now - latest > gap` the current session is empty and the chain becomes "previous"; pace = previous duration / (count − 1) seconds, `None` under 2 labels; `spent_usd` = ledger spend over the distinct runs of the session's proposals).
  - `receipt_text(s: ReviewSession) -> str` ⇒ exactly `f"Cleared {n} in {m}:{ss:02d} · {pct} useful · {usd} spent"` (e.g. `Cleared 40 in 5:02 · 91% useful · $0.84 spent`); duration = `last_at − started_at`.
  - `commands.record_label(conn, *, outbox_id: int, label: str, reason: str | None, reviewer: str, clock) -> None` — wraps `ReviewStore.add(..., actor=f"ui:{reviewer}")`; maps `LookupError` ⇒ `Refused("That proposal no longer exists.")`, `ValueError` ⇒ `Refused(<message>)`.
  - `POST /reviews` (`outbox_id`, `label`, optional `reason`): JSON request (`Accept: application/json`) ⇒ `{"ok": true, "pending": N, "session": {"reviewed", "useful", "started_at", "receipt": str | null}}`; HTML ⇒ 303 `/inbox`; `Refused` ⇒ 409 (JSON `{"ok": false, "error": ...}`).
  - Page: HUD (`reviewed / total · m:ss` in 56px Bricolage, pace line when `previous_pace_s`), queue list (rows 32px: key mono, title, lane, stage chip, age, one-line headline), detail panes (one `<article data-outbox-id>` per item, only the selected one visible): header (key, title, lane · kind, stage label), "Ticket (redacted)" excerpt or "Excerpt withheld by the leak check." or "No snapshot for this revision.", "As it would be written" proposal sections, "Similar tickets", cost in mono, action bar with keycaps `1 Mark useful`, `2 Mark wrong`, `E Reason`, `S Skip`, `J/K`, `F Focus`. Empty queue + session ⇒ receipt with `Copy for Slack` (copies `receipt_text`); empty queue, no session ⇒ "Nothing to review. Shadow and suggest proposals land here as the engine runs."
  - JS: `J`/`K`/arrows move; `1` marks useful; `2` opens an inline reason input (Enter submits, Esc submits without reason); `E` focuses the reason input for the current item (label chosen next with `1`/`2`); `S` skips (client-side only, item moves to the end); `F` toggles `body.focus-mode`; on success the stamp (`USEFUL` teal / `WRONG` vermilion, rotated, 160 ms) prints, then the item leaves and the next slides up (120 ms); reduced motion drops rotation and slide; HUD counter/timer update from the JSON; when the queue empties, swap in the receipt (render from JSON, no reload).
  - Kill switch engaged ⇒ every stage chip renders with the shadow look (`body.killed` CSS).

- [ ] **Step 1: Write the failing tests**
  - `test_inbox_queries.py::test_pending_items_on_replay_db` — count equals shadowed outbox rows; every kind in `{internal_note, field_suggestion, slack_message}` appears; ordered by `created_at, id`; items with a snapshot have a non-empty title; a note item's `similar` matches its job's triage verdict.
  - `test_inbox_queries.py::test_proposal_view_shapes` — the three kinds produce the headline formats above.
  - `test_inbox_queries.py::test_review_session_chains_and_pace` — labels at t0, t0+30s, t0+60s, then t0+40min, t0+40min+20s; `now = t0+41min` ⇒ current `reviewed == 2`, `previous_pace_s == 30.0`; `now = t0+90min` ⇒ current empty, previous pace from the last chain.
  - `test_inbox_queries.py::test_receipt_text` — 40 reviewed, 36 useful, 302 s, `$0.84` ⇒ `"Cleared 40 in 5:02 · 90% useful · $0.84 spent"`.
  - `test_inbox.py::test_inbox_lists_pending_and_hud` — page shows every pending key, `0 / <total>`, keycaps `1`, `2`, `E`, `S`, `F`.
  - `test_inbox.py::test_mark_useful_json` — POST `/reviews` JSON ⇒ 200 `ok`, `pending` decremented; reload no longer lists that `outbox_id`; DB `reviews` row has `reviewer` = client name; audit actor `ui:<name>`.
  - `test_inbox.py::test_mark_wrong_with_reason_html_redirects` — form POST ⇒ 303 `/inbox`; reason stored.
  - `test_inbox.py::test_bad_label_and_missing_item_409`.
  - `test_inbox.py::test_receipt_when_cleared` — label every pending item ⇒ page shows `Cleared <n> in` and `Copy for Slack`.
  - `test_inbox.py::test_hostile_text_is_escaped` — snapshot title `<script>alert(1)</script>` and a note line `<img src=x onerror=alert(1)>` ⇒ response contains `&lt;script&gt;` and no raw `<script>alert` / `<img src=x`.
  - `test_inbox.py::test_killed_inbox_uses_shadow_look` — kill switch on ⇒ `<body` has class `killed`.
  - `test_inbox.py::test_empty_db_inbox` — 200 with "Nothing to review."
- [ ] **Step 2: Run, expect failures.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** `uv run pytest tests/ui -q` → PASS; gate green.
- [ ] **Step 5: Commit** — `"ui: Review Inbox with speedrun HUD, stamp and receipt"`.

---

### Task 8: Tickets list and ticket timeline

Read DESIGN.md "Layout → Ticket timeline".

**Files:**
- Create: `ui/queries/timeline.py`, `ui/templates/tickets.html`, `ui/templates/timeline.html`
- Modify: `ui/server.py` (replace `/tickets` placeholder; add `GET /tickets/find`, `GET /tickets/{source}/{key:path}`), `ui/static/app.css`
- Test: `tests/ui/test_timeline.py`

**Interfaces:**
- Consumes: `proposal_view` (Task 7), `spend_between` rule (Task 5).
- Produces:
  - `@dataclass(frozen=True) class TicketRow: source: str; key: str; title: str | None; last_at: str; revisions: int; runs: int; pending: int; reviewed: int; cost_usd: Decimal`; `ticket_list(conn, *, limit: int = 200) -> list[TicketRow]` (newest activity first).
  - `LedgerRow(id, model, prompt_tag, status, est_usd: Decimal, actual_usd: Decimal | None, input_tokens, output_tokens, fallback, created_at)`; `ReviewRow(label, reason, reviewer, created_at)`; `ActionBlock(outbox_id, kind, mode, outcome, external_id, created_at, updated_at, proposal: ProposalView, reviews: list[ReviewRow])`; `RunBlock(run_id, lane, status, started_at, finished_at, output: dict[str, Any] | None, withheld: list[str], error: str | None, actions: list[ActionBlock], ledger: list[LedgerRow], cost_usd: Decimal)`; `RevisionBlock(job_id, revision, received_at, state, attempts, snapshot_title, snapshot_excerpt, snapshot_withheld: bool, snapshot_at, runs: list[RunBlock])`; `Timeline(source, key, title, revisions: list[RevisionBlock], cost_usd: Decimal)` — all frozen dataclasses in `queries/timeline.py`.
  - `timeline(conn, source: str, key: str) -> Timeline | None` (revisions oldest first; runs by `started_at`); `find_ticket(conn, key: str) -> tuple[str, str] | None` (case-insensitive key, newest job).
  - `/tickets`: 28px table rows (key mono, title, last activity, runs, pending reviews, cost). `/tickets/find?key=` ⇒ 303 to the timeline or 404 page "No ticket <key> in this database." `/tickets/{source}/{key}` ⇒ single column max 880px: for each revision the rows `Received`, `Redacted` (snapshot title + excerpt), each lane run (`Triage` verdict: route, priority, labels, confidence, rationale, source, similar keys; `Assist`: the note sections; withheld outputs say "Output withheld by the leak check (<categories>)"), each proposal with its stage chip and `Writeback: <outcome>` (plain words per outcome: `shadowed` ⇒ "Shadow: computed, nothing written.", `suggested` ⇒ "Suggest: waiting for a person.", `written` ⇒ "Written" + external id, `refused_scrub` ⇒ "Refused by the output scrub.", others shown verbatim), its review labels, and the ledger rows (model, prompt tag, tokens, cost, status) — every row with time and cost in mono.

- [ ] **Step 1: Write the failing tests**
  - `test_ticket_list_on_replay_db` — one row per fixture key; titles present; cost > 0 for tickets with model calls.
  - `test_timeline_for_support_ticket` — `SUP-1` timeline (find its source via `find_ticket`): one revision; runs `triage` and `assist`; triage output route `support`; an `internal_note` action with outcome `shadowed`; ledger rows with `prompt_tag` `triage@1` and `assist@1`; rendered page contains `Shadow: computed, nothing written.` and the note's "Next steps" heading.
  - `test_timeline_shows_reviews` — label the note useful with reason ⇒ timeline page shows `useful`, the reviewer and the reason.
  - `test_timeline_red_team_refused` — the SUP-3 note shows `Refused by the output scrub.`
  - `test_find_redirects_and_404` — `/tickets/find?key=sup-1` ⇒ 303 to `/tickets/fake/SUP-1`; unknown ⇒ 404 with the copy above.
  - `test_unknown_ticket_404` and `test_tickets_empty_db` (200, "No tickets yet.").
- [ ] **Step 2: Run, expect failures.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** `uv run pytest tests/ui -q` → PASS; gate green.
- [ ] **Step 5: Commit** — `"ui: tickets list and ticket timeline"`.

---

### Task 9: Autonomy screen and kill switch (writes, audited, seen by Writeback)

Read DESIGN.md "Signature Elements" 3 and 5, "Layout → Autonomy".

**Files:**
- Create: `ui/queries/autonomy.py`, `ui/templates/autonomy.html`
- Modify: `ui/commands.py` (`change_mode`, `set_kill`), `ui/server.py` (replace `/autonomy` placeholder; add `POST /autonomy/{kind}`, `POST /kill`), `ui/static/app.css`, `ui/static/app.js` (if needed)
- Test: `tests/ui/test_autonomy.py`, `tests/ui/test_kill.py`, `tests/ui/test_roundtrip_writeback.py`

**Interfaces:**
- Consumes: `gather_evidence`, `promotion_blocker`, `Evidence`, `pct`, `pct1_floor` (Task 3); `SettingsStore.set_autonomy/autonomy_override/autonomy_mode/set_kill_switch` (Task 2); `read_kill` (Task 5).
- Produces:
  - `queries/autonomy.py`: `@dataclass(frozen=True) class AutonomyRow: kind: ActionKind; label: str; description: str; configured: Mode; config_default: Mode; effective: Mode; cap: Mode | None; source: Literal["config", "settings", "invalid"]; changed_by: str | None; changed_at: str | None; evidence: Evidence; blockers: dict[Mode, str | None]; below_bar_while_auto: bool`; `autonomy_rows(conn, cfg) -> list[AutonomyRow]` (order: internal_note, field_suggestion, slack_message, draft_pr). Labels/descriptions: `Internal note` "A private note on the ticket for the support agent."; `Field suggestion` "Route, priority and labels on the ticket."; `Slack message` "A message to the support-engineering channel."; `Draft PR` "A draft pull request. Firstline never merges."
  - `commands.change_mode(conn, cfg, *, kind: ActionKind, target: Mode, reviewer: str) -> None` — `Refused(promotion_blocker(...))` when blocked (evidence from `gather_evidence(conn, cfg.promotion.bars)`); else `SettingsStore(conn).set_autonomy(kind, target, actor=f"ui:{reviewer}", evidence=ev.to_audit())`.
  - `commands.set_kill(conn, cfg, *, on: bool, confirm: str | None, reviewer: str) -> None` — `on=False` requires `(confirm or "").strip().lower() == "resume"` else `Refused("Type resume to start writing again.")`; with `cfg.safety.kill_switch` true and `on=False` ⇒ `Refused("The kill switch is on in firstline.yaml (safety.kill_switch). Turn it off there.")`; otherwise `SettingsStore(conn).set_kill_switch(on, actor=f"ui:{reviewer}")`.
  - `POST /autonomy/{kind}` (`mode`): success ⇒ 303 `/autonomy`; unknown kind/mode ⇒ 404/400; `Refused` ⇒ autonomy page re-rendered with status 409 and the reason in a banner.
  - `POST /kill` (`state=on|off`, `confirm`): success ⇒ JSON `{"ok": true, "on": bool}` or 303 to a same-origin `Referer` path (else `/autonomy`); `Refused` ⇒ 409.
  - Page: one row per kind — name + description, `ladder(configured, cap)`, stage label, evidence mono `agreement 94% · lower bound 89.8% · 212 reviews · bar 90%` (`no reviews yet · bar 80%` when 0), source line (`from firstline.yaml` or `set by maya <time>` or `invalid setting, reads as shadow`), four mode buttons (`Off`, `Shadow`, `Suggest`, `Promote to auto`) each a POST form; disabled buttons show their blocker text beneath; `below_bar_while_auto` ⇒ warn line "At auto but below the bar now. Consider demoting."; kill switch active ⇒ note "Kill switch on: every action runs as shadow." Large kill switch panel: off ⇒ hazard button `Stop everything` + "Every write becomes shadow within one poll. Hold ⇧Esc anywhere."; on ⇒ `KILLED <time> by <name> · nothing is being written` + resume form (input `confirm`, button `Resume writes`), or the config explanation when `source == "config"`.

- [ ] **Step 1: Write the failing tests**
  - `test_autonomy.py::test_rows_on_replay_db` — four rows, all `shadow` from config, evidence 0 reviews, `AUTO` blocked with the no-reviews copy, `draft_pr` `SUGGEST` blocked with the cap copy; page shows `bar 80%`.
  - `test_autonomy.py::test_promote_to_suggest_writes_settings_and_audit` — POST `mode=suggest` for `internal_note` ⇒ 303; settings `autonomy.internal_note = suggest`; audit `autonomy.set` actor `ui:<name>`; page shows `set by <name>`.
  - `test_autonomy.py::test_auto_refused_below_bar` — `add_reviews(INTERNAL_NOTE, useful=10, wrong=0)` ⇒ POST `mode=auto` ⇒ 409, page contains `Lower bound 72.2% is below the bar of 80%`; settings unchanged.
  - `test_autonomy.py::test_auto_allowed_when_bar_cleared` — `useful=40, wrong=1` (lb ≈ 0.874 ≥ 0.80) ⇒ 303; setting `auto`; audit evidence has `reviews: 41`.
  - `test_autonomy.py::test_caps_refused_server_side` — POST `draft_pr` `suggest` and `field_suggestion` `auto` ⇒ 409 with cap copy (even though the buttons are disabled).
  - `test_autonomy.py::test_unknown_kind_or_mode` ⇒ 404 / 400.
  - `test_autonomy.py::test_below_bar_while_auto_flagged` — set auto when clearing, then add wrong reviews ⇒ row flagged and the warn copy shown.
  - `test_kill.py::test_engage_and_strip` — POST `state=on` JSON ⇒ `{"ok": true, "on": true}`; any page now has `class="killed"`, `KILLED`, `by <name>`, `nothing is being written`; audit `settings.set` `{"key": "kill_switch", "value": "on"}` actor `ui:<name>`.
  - `test_kill.py::test_resume_requires_typing_resume` — `state=off` without confirm or with `confirm=yes` ⇒ 409; `confirm=" Resume "` ⇒ ok, switch off.
  - `test_kill.py::test_config_kill_switch_cannot_resume` — cfg `safety.kill_switch=True` ⇒ strip shows engaged "set in firstline.yaml"; `state=off confirm=resume` ⇒ 409 with the config copy.
  - `test_kill.py::test_same_switch_as_cli` — engage via UI, then `SettingsStore(open_db(path)).kill_switch()` is True; `firstline kill off --config <cfg with store_path=db>` turns it off and the UI strip no longer shows `KILLED`.
  - `test_roundtrip_writeback.py::test_writeback_sees_ui_mode_change` — build a `Writeback` on the same DB file (pattern from `tests/actions/test_writeback.py`: `FakeTicketSource`, a claimed job, config autonomy `{INTERNAL_NOTE: SHADOW}`); seed evidence; promote to `auto` through the UI client ⇒ `submit` returns `WRITTEN`; demote to `shadow` through the UI ⇒ next submit (new job/revision or new run id) returns `SHADOWED`.
  - `test_roundtrip_writeback.py::test_writeback_sees_ui_kill_switch` — UI engages ⇒ `SHADOWED`; UI resumes ⇒ `WRITTEN` again.
- [ ] **Step 2: Run, expect failures.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** `uv run pytest tests/ui -q` → PASS; gate green.
- [ ] **Step 5: Commit** — `"ui: autonomy ladder with evidence gate, and the kill switch"`.

---

### Task 10: Metrics and Spend

**Files:**
- Create: `ui/queries/metrics.py`, `ui/queries/spend.py`, `ui/templates/metrics.html`, `ui/templates/spend.html`
- Modify: `ui/server.py` (replace the two placeholders), `ui/static/app.css`
- Test: `tests/ui/test_metrics.py`, `tests/ui/test_spend.py`

**Interfaces:**
- Consumes: `gather_evidence` (Task 3), `spend_between` (Task 5), `BudgetConfig`.
- Produces:
  - `queries/spend.py`: `@dataclass(frozen=True) class SpendLine: name: str; calls: int; input_tokens: int; output_tokens: int; usd: Decimal`; `@dataclass(frozen=True) class SpendReport: today: Decimal; month: Decimal; per_run: Decimal; per_day: Decimal; per_month: Decimal; mode: str; open_reservations: int; by_day: list[SpendLine]; by_lane: list[SpendLine]; by_model: list[SpendLine]`; `spend_report(conn, budget: BudgetConfig, now: datetime, *, days: int = 30) -> SpendReport` (`by_day` names `YYYY-MM-DD`, last `days` UTC days newest first, only days with rows; lane = `runs.lane` via `ledger.run_id`, `unknown` when absent; released rows excluded; amounts as in `spend_between`).
  - `queries/metrics.py`: `@dataclass(frozen=True) class ReviewerLine: reviewer: str; useful: int; wrong: int; last_at: str`; `@dataclass(frozen=True) class WrongReason: at: str; reviewer: str; kind: str; source: str; key: str; reason: str`; `@dataclass(frozen=True) class Metrics: evidence: list[Evidence]; reviewers: list[ReviewerLine]; recent_wrong: list[WrongReason]`; `read_metrics(conn, cfg) -> Metrics` (recent_wrong: latest 20 `wrong` labels with a reason).
  - `/spend`: two meters (today vs `per_day_usd`, month vs `per_month_usd`; `--warn` at ≥ 80%, `--wrong` over 100%), `per_run $8.00 cap · mode enforce`, three 28px tables with inline bars. `/metrics`: evidence table per kind (same mono format as Autonomy), reviewers table, recent wrong reasons (escaped).

- [ ] **Step 1: Write the failing tests**
  - `test_spend.py::test_report_on_replay_db` — `today` equals the sum of settled `actual_usd`; `by_lane` names ⊆ `{"triage", "assist"}` and their sum equals `today`; `by_model` has the configured model; caps equal the config.
  - `test_spend.py::test_reservations_and_released` — insert one `reserved` (est 0.50) and one `released` (est 9.00) row ⇒ `today` grows by exactly 0.50; `open_reservations == 1`.
  - `test_spend.py::test_day_window` — a row created yesterday (UTC) lands in a separate `by_day` line and not in `today`.
  - `test_spend.py::test_spend_page` — page shows `$` amounts, `per_day`, and `of $40.00 today`; empty DB ⇒ 200 "No model calls yet."
  - `test_metrics.py::test_metrics_page` — after `add_reviews(INTERNAL_NOTE, 9, 1)` and one wrong label with reason `"missed the SSO setting"` ⇒ page shows `agreement 90%`-style evidence for internal_note, reviewer `sam`, and the reason text; empty DB ⇒ 200 "No reviews yet."
- [ ] **Step 2: Run, expect failures.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** `uv run pytest tests/ui -q` → PASS; gate green.
- [ ] **Step 5: Commit** — `"ui: metrics and spend views"`.

---

### Task 11: Visual check against DESIGN.md and hand-over (by hand)

- [ ] Seed `demo.db` with `firstline replay ... --db`, plus a second DB with `add_reviews`-style history so Autonomy shows a passing and a failing gate.
- [ ] Run `firstline ui` in the background; with the Playwright browser, screenshot every view at 1280×800 in light and dark (`browser_emulate_media`), plus focus mode, the stamp, the receipt, `⌘K`, and the killed state; save under the hand-over notes folder.
- [ ] Compare each against DESIGN.md (tokens, type scale, density, stages, keycaps, strip, hazard tape, no sidebar, no shadows on content); fix deviations; re-run the gate; commit `"ui: visual fixes from the DESIGN.md check"` if anything changed.
- [ ] Write a hand-over report: screenshot paths, shared-file and migration edits, judgment calls (spec "Judgment calls" + any new), deviations from DESIGN.md, what is left.
