# CodeReader (read-only code access) Implementation Plan

> **Design history.** This is the plan this part of Firstline was built from, kept as a record. The code and the README are the source of truth.

**Goal:** A read-only `CodeReader` port, a plain-git implementation over local bare mirrors, a fake, a repo catalog, a `code:` config section, `firstline code sync` and a doctor check.

**Architecture:** `firstline.ports.code` holds the Protocol, models and errors (no connector imports). `firstline.connectors.code.guarded.GuardedCodeReader` enforces every rule (catalog, fixed ref, path safety, deny-list, caps, redaction) over a small backend protocol; `InMemoryBackend` (fake) and `LocalGitBackend` (git CLI over bare mirrors) implement it. One contract suite runs against both.

**Tech Stack:** Python 3.12, pydantic 2, `regex` (timeouts), `git` CLI via `subprocess` (no shell), typer, pytest (+ pytest-socket, network blocked).

**Spec:** `docs/design-history/specs/2026-12-02-code-reader-design.md` (read it first; decisions C1-C13 are binding).

## Global Constraints

- Package root: `packages/firstline/src/firstline` (written `fl/` below).
- Gate (all must pass before each commit): `uv run pytest -q`, `uv run ruff check .`, `uv run ruff format --check .`, `uv run pyright` (strict, 0 errors), `uv run lint-imports`.
- Tests run with sockets blocked; git in tests uses only `file://` URLs and repos built under `tmp_path`. Git in tests: set `GIT_CONFIG_GLOBAL=/dev/null`, `GIT_CONFIG_NOSYSTEM=1`, author/committer name `fixture` and email `fixture@example.com` via env.
- Synthetic data only; no real customer or company names. Fake secrets must not trip gitleaks: use `AKIAFAKEFAKEFAKE0000`, `ghp_FAKEFAKEFAKEFAKEFAKE0000`, `FAKEFAKEFAKE0000`; build PEM markers at runtime (`"-----BEGIN " + "RSA PRIVATE KEY-----"`), never as one literal in source.
- `fl/lanes`, `fl/tools`, `fl/safety`, `fl/llm`, `fl/ports` must not import `fl.connectors` or `fl.actions.writeback`.
- Do not touch `DESIGN.md`. Shared files (`config.py`, `pyproject.toml`, `firstline.example.yaml`, `.importlinter`, `cli.py`, `ports/__init__.py`, `app.py`) get small additive edits only.
- Test files need globally unique basenames (pytest prepend import mode, no `__init__.py` outside `tests/contract`).
- One commit per task, message ending with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`. Commit only files this task changed.

## Review Focus

- Files with invalid UTF-8 bytes (Latin-1) and paths with spaces/unicode: search/read decode with replacement, list and read work; non-UTF-8 path names are skipped. Test in Task 6 (`test_latin1_and_unicode_paths`).
- A mirror whose default branch does not exist (empty or renamed upstream): every call raises `RepoUnavailableError`, sync reports an error. Test in Task 6 (`test_missing_branch_is_unavailable`).
- CRLF files: line numbers match `\n` lines and no snippet or slice contains `\r`. Test in Task 3 (`test_split_lines_crlf`) and contract (`test_crlf_file`).
- One huge line (minified file under the size cap): `read` replaces lines over 4000 chars with a marker; search snippets stay <= 240 chars. Contract (`test_long_line_marker_and_snippet_cap`).
- Queries and globs that look like git options (`-e`, `--output=x`, `:(top)`): treated as literal text, never as git arguments or pathspec magic. Test in Task 6 (`test_option_like_query_is_literal`).

---

### Task 1: Port and path rules

**Files:**
- Create: `fl/ports/__init__.py` (one-line docstring: read-only ports, protocols and models only, no connector imports)
- Create: `fl/ports/code.py`
- Create: `fl/connectors/code/__init__.py` (docstring only for now)
- Create: `fl/connectors/code/paths.py`
- Modify: `.importlinter` (add `firstline.ports` under `source_modules` of `writeback-boundary`)
- Test: `tests/ports/test_code_port.py`, `tests/connectors/code/test_code_paths.py`

**Interfaces:**
- Produces (`fl/ports/code.py`): frozen pydantic models (`ConfigDict(frozen=True, extra="forbid")`):
  - `RepoInfo(name: str, description: str, default_branch: str)`
  - `CodeHit(path: str, line: int (ge=1), snippet: str)`
  - `CodeSlice(path: str, commit: str, start_line: int, end_line: int, total_lines: int, text: str, truncated: bool)`
  - `CommitInfo(sha: str, date: datetime (tz-aware), subject: str, files: tuple[str, ...], files_total: int)`
  - Errors: `CodeReaderError(Exception)`; subclasses `UnknownRepoError`, `InvalidRequestError`, `PathNotAllowedError`, `PathNotFoundError`, `QueryTimeoutError`, `RepoUnavailableError`.
  - `class CodeReader(Protocol)` with exactly the five methods in the spec's "Port" section (keyword-only after the markers shown there). Module docstring states the guarantees (read-only, catalog-only repos, redacted output, paths/shas/dates verbatim).
- Produces (`fl/connectors/code/paths.py`):
  - `DENY_SEGMENTS: tuple[str, ...]` — the spec's deny-list as lowercase fnmatch patterns, applied to every path segment. Drop bare `credentials` (it would hide ordinary source dirs); include `.docker`.
  - `normalize_path(path: str) -> str` — strips leading `./`, collapses repeated `/`, strips one trailing `/`; raises `PathNotAllowedError` for empty, absolute (`/x`, `\\x`, `C:...`), any `..` segment, `\`, NUL or other control chars, length > 1024.
  - `validate_glob(glob: str) -> str` — strips one leading `/`; raises `InvalidRequestError` for empty, > 256 chars, `..` segment, `\`, NUL/control chars.
  - `glob_match(glob: str, path: str) -> bool` — glob already validated. No `/` in glob: match the basename. Otherwise segment-wise: `**` matches zero or more whole segments (DP over segments), other segments via `fnmatch.fnmatchcase`.
  - `is_denied(path: str) -> bool` — any segment, casefolded, matches any `DENY_SEGMENTS` pattern.
  - `is_included(path: str, include: Sequence[str], exclude: Sequence[str]) -> bool` — matches some include glob and no exclude glob.

- [ ] **Step 1: Write failing tests**

`tests/ports/test_code_port.py`:
- `test_models_are_frozen_and_reject_extra` — `CodeHit(path="a.py", line=1, snippet="x")`; assigning `.line` raises `ValidationError`; `CodeHit(..., author="x")` raises.
- `test_commit_info_has_no_author_fields` — `set(CommitInfo.model_fields) == {"sha", "date", "subject", "files", "files_total"}`.
- `test_errors_share_base` — every error class above `issubclass(..., CodeReaderError)`.

`tests/connectors/code/test_code_paths.py`:
- `test_normalize_accepts` — parametrize: `"src/a.py"->"src/a.py"`, `"./src//a.py"->"src/a.py"`, `"src/dir/"->"src/dir"`, `"dir with space/ü.py"` unchanged.
- `test_normalize_rejects` — parametrize `"", "/etc/passwd", "../x", "src/../.env", "src/..", "C:/x", "\\\\host\\x", "src\\a.py", "a\x00b", "a\nb"` → `PathNotAllowedError`.
- `test_glob_match` — parametrize (glob, path, expected): `("*.py","src/a.py",True)`, `("*.py","src/a.pyc",False)`, `("src/**","src/a/b.py",True)`, `("src/**/*.py","src/a.py",True)`, `("src/**/*.py","src/x/y/a.py",True)`, `("**/test_*.py","tests/unit/test_a.py",True)`, `("src/*.py","src/x/a.py",False)`, `("**","any/thing",True)`, `("docs/[ab].md","docs/a.md",True)`.
- `test_glob_no_catastrophic_backtracking` — `glob_match("*a*a*a*a*a*a*a*a*b", "a"*250)` is False in < 0.5 s.
- `test_validate_glob_rejects` — parametrize `"", "../**", "a/../b", "a\\b", "x"*257` → `InvalidRequestError`; `validate_glob("/src/**") == "src/**"`.
- `test_is_denied` — True for `.env`, `.env.production`, `config/.ENV`, `deploy/server.pem`, `tls/site.key`, `home/.ssh/id_rsa`, `keys/id_ed25519.pub`, `secrets/api.txt`, `app/secrets/x.yaml`, `gcp/service-account-prod.json`, `config/credentials.json`, `infra/prod.tfstate`, `.npmrc`, `.aws/config`; False for `src/secret_santa.py`, `src/keyboard.py`, `docs/env.md`, `src/credentials/manager.py`.
- `test_is_included` — `include=["**"], exclude=["vendor/**"]`: `src/a.py` True, `vendor/x.js` False; `include=["src/**"]`: `README.md` False.

- [ ] **Step 2: Run** `uv run pytest tests/ports tests/connectors/code -q` → FAIL (modules missing).
- [ ] **Step 3: Implement** the files above and the `.importlinter` line.
- [ ] **Step 4: Run** the tests → PASS; run the full gate → green.
- [ ] **Step 5: Commit** `feat(ports): CodeReader port and code path rules`.

---

### Task 2: Repo catalog

**Files:**
- Create: `fl/connectors/code/catalog.py`
- Test: `tests/connectors/code/test_code_catalog.py`

**Interfaces:**
- Consumes: `validate_glob` (Task 1), `UnknownRepoError`, `RepoInfo` (Task 1), `firstline.config.ConfigError`.
- Produces:
  - `REPOS_FILE = "repos.yaml"`
  - `validate_remote_url(url: str) -> str` — accepts `https://host[:port]/path` (no userinfo, query or fragment), `ssh://[user@]host[:port]/path`, scp-style `user@host:path` (regex `^[A-Za-z0-9._-]+@[A-Za-z0-9.-]+:[A-Za-z0-9._~/][A-Za-z0-9._~/-]*$`), `file:///abs/path`. Rejects anything else, whitespace/control chars, leading `-`. Raises `ValueError`.
  - `url_host(url: str) -> str | None` — lowercase host for https URLs, else None (used for credential matching).
  - `class RepoSpec(BaseModel)` frozen, extra forbid: `name` (`^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$`, must not end with `.git`), `url` (validated), `default_branch: str = "main"` (regex `^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$`, no `..`, no `//`, no `@{`, not ending in `/`, `.` or `.lock`), `description: str = ""` (single line, <= 200 chars), `include: tuple[str, ...] = ("**",)`, `exclude: tuple[str, ...] = ()` (each through `validate_glob`; error becomes `ValueError`). Method `info() -> RepoInfo`.
  - `class RepoCatalog(BaseModel)` frozen, extra forbid: `repos: tuple[RepoSpec, ...] = ()`; validator rejects duplicate names. Methods `get(name: str) -> RepoSpec` (raises `UnknownRepoError(f"unknown repo {name!r}; known: a, b")` — list at most 20 names), `names() -> list[str]`, classmethod `load(path: Path) -> RepoCatalog` (raises `ConfigError` for unreadable file, bad YAML, non-mapping, validation errors formatted `path.loc: msg; ...`).

- [ ] **Step 1: Write failing tests**
- `test_load_valid_catalog(tmp_path)` — two repos YAML; `names() == ["web-app", "billing"]`; `get("web-app").include == ("**",)`; `get("web-app").info() == RepoInfo(...)`.
- `test_unknown_repo` — `get("nope")` raises `UnknownRepoError` whose message contains `web-app`.
- `test_duplicate_names_rejected`, `test_unknown_keys_rejected` → `ConfigError`.
- `test_url_accepted` — parametrize `https://git.example.com/team/app.git`, `https://git.example.com:8443/app`, `ssh://git@git.example.com/team/app.git`, `git@git.example.com:team/app.git`, `file:///srv/git/app.git`.
- `test_url_rejected` — parametrize `http://git.example.com/a`, `git://git.example.com/a`, `https://user:pw@git.example.com/a`, `https://tok@git.example.com/a`, `https://git.example.com/a?x=1`, `ext::sh -c x`, `-uhttps://x`, `/srv/git/app.git`, `https://git.example.com/a b`, `""` → `ValueError` from `validate_remote_url` and `ConfigError` through `RepoCatalog.load`.
- `test_branch_rules` — `main`, `release/2026.12` ok; `-x`, `a..b`, `a//b`, `x.lock`, `a@{1}`, `x/` rejected.
- `test_bad_glob_rejected` — `exclude: ["../x"]` → `ConfigError`.
- `test_url_host` — `url_host("https://Git.Example.com:8443/a") == "git.example.com"`; ssh/file → None.

- [ ] **Step 2: Run** → FAIL. **Step 3: Implement.** **Step 4: Run** → PASS; gate green.
- [ ] **Step 5: Commit** `feat(code): repo catalog (repos.yaml) with URL and branch validation`.

---

### Task 3: Code pre-scrub and text helpers

**Files:**
- Create: `fl/connectors/code/text.py`
- Test: `tests/connectors/code/test_code_text.py`

**Interfaces:**
- Produces:
  - `MARK_PRIVATE_KEY = "<REDACTED_PRIVATE_KEY>"`, `MARK_CREDENTIAL = "<REDACTED_CREDENTIAL>"`
  - `prescrub(text: str, path: str) -> str` — line-preserving (same number of `\n`). (a) PEM: stdlib `re`, DOTALL, from `-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?-----` to the matching `-----END ...-----` or end of text; every line piece of the span becomes `MARK_PRIVATE_KEY`. (b) Quoted credential literals, `regex` package, case-insensitive, possessive quantifiers, `timeout=1.0`: a key containing one of `secret|passw(or)?d|passwd|pwd|token|api[_-]?key|apikey|access[_-]?key|private[_-]?key|credential|auth`, optional closing quote, `:`/`=`/`:=`/`=>`, then a quoted (`'`, `"`, `` ` ``) value of 8-512 non-space, non-quote chars → value replaced by `MARK_CREDENTIAL` (quotes kept). (c) Only when `path` ends with `.yaml .yml .ini .cfg .conf .properties .toml`: the same keys followed by `:`/`=` and an unquoted value of 8+ chars up to end of line or `#`/`;` → value replaced. A `regex` `TimeoutError` raises `firstline.safety.redact.RedactionError` (fail closed).
  - `is_binary(data: bytes) -> bool` — `b"\0" in data[:8000]`.
  - `decode(data: bytes) -> str` — UTF-8 with `errors="replace"`, leading BOM dropped.
  - `split_lines(text: str) -> list[str]` — split on `\n`; drop the final empty item when text ends with `\n`; strip one trailing `\r` per line; `""` → `[]`.
  - `line_starts(text: str) -> list[int]` and `line_of(starts: list[int], pos: int) -> int` (1-based, `bisect`) — must agree with `split_lines` numbering.
  - `snippet_window(line: str, pos: int, width: int) -> str` — if `len(line) <= width` return `line.strip()`; else a `width`-char window starting `max(0, pos - width // 4)` (clamped to the end), stripped.

- [ ] **Step 1: Write failing tests**
- `test_prescrub_pem_block_line_preserving` — text = `"a\n" + "-----BEGIN " + "RSA PRIVATE KEY-----\nMIIFAKE\nFAKE==\n-----END " + "RSA PRIVATE KEY-----\nb\n"`; result has the same `count("\n")`, contains no `MIIFAKE`, no `PRIVATE KEY-----`, keeps `a` and `b` lines.
- `test_prescrub_unterminated_pem_runs_to_end` — no END marker: everything after BEGIN is marked.
- `test_prescrub_inline_pem_in_string` — `KEY = "-----BEGIN ...-----\\nMIIFAKE\\n-----END ...-----"` on one line → line still present, `MIIFAKE` gone.
- `test_prescrub_credential_literals` — parametrize lines: `DB_PASSWORD = "FAKEFAKEFAKE0000"`, `"api_key": 'FAKEFAKEFAKE0000'`, `client_secret := "FAKEFAKEFAKE0000"`, `:auth_token => "FAKEFAKEFAKE0000"` → `FAKEFAKEFAKE0000` absent, `MARK_CREDENTIAL` present.
- `test_prescrub_leaves_code_alone` — `token = get_token()`, `password = request.form["password"]`, `x = "short"` unchanged.
- `test_prescrub_unquoted_only_in_config_files` — `db.password=FAKEFAKEFAKE0000`: redacted for `app.properties` and `config.yaml` (`password: FAKEFAKEFAKE0000`), unchanged for `notes.py`.
- `test_split_lines_crlf` — `"a\r\nb\r\n" -> ["a","b"]`; `"a\nb" -> ["a","b"]`; `"" -> []`; `"\n" -> [""]`.
- `test_line_of_matches_split_lines` — for `"x\ny\r\nz"`, positions of `x`,`y`,`z` map to 1,2,3.
- `test_is_binary_and_decode` — `b"PNG\0..."` binary; `b"caf\xe9"` decodes to `"caf\ufffd"`; BOM stripped.
- `test_snippet_window` — 1000-char line, pos 500, width 240 → length <= 240 and contains the char at 500.

- [ ] **Step 2: Run** → FAIL. **Step 3: Implement.** **Step 4: Run** → PASS; gate green.
- [ ] **Step 5: Commit** `feat(code): code pre-scrub for private keys and credential literals`.

---

### Task 4: Guarded reader, fake and contract suite

**Files:**
- Create: `fl/connectors/code/guarded.py`, `fl/connectors/code/fake.py`
- Create: `tests/contract/code_repo.py` (synthetic repo definition shared with Task 6), `tests/contract/code_reader_contract.py`
- Test: `tests/connectors/code/test_code_fake.py`

**Interfaces:**
- Consumes: Tasks 1-3; `firstline.safety.redact.Redactor`, `RedactionError`.
- Produces (`guarded.py`):
  - `@dataclass(frozen=True) class Entry: path: str; kind: Literal["file", "symlink", "other"]; size: int; oid: str`
  - `@dataclass(frozen=True) class Snapshot: commit: str; entries: Mapping[str, Entry]`
  - `@dataclass(frozen=True) class RawCommit: sha: str; date: datetime; subject: str; files: tuple[str, ...]`
  - `class CodeBackend(Protocol)`:
    - `snapshot(self, spec: RepoSpec) -> Snapshot` (raises `RepoUnavailableError`)
    - `blob(self, spec: RepoSpec, oid: str) -> bytes`
    - `blobs(self, spec: RepoSpec, entries: Sequence[Entry], deadline: float) -> Iterator[tuple[Entry, bytes]]` (deadline is `time.monotonic()` based; raises `QueryTimeoutError` when passed)
    - `files_containing(self, spec: RepoSpec, commit: str, literal: str, deadline: float) -> set[str] | None` (None = no prefilter)
    - `log(self, spec: RepoSpec, commit: str, path: str | None, since: datetime | None, limit: int) -> list[RawCommit]` (newest first, first-parent)
  - `@dataclass(frozen=True) class CodeLimits` with the defaults: `max_file_bytes=512*1024, search_timeout_s=5.0, max_hits=100, max_paths=1000, max_commits=100, max_read_lines=400, max_read_bytes=64*1024, max_line_chars=4000, snippet_chars=240, max_files_per_commit=50, max_query_chars=256`.
  - `class GuardedCodeReader` (satisfies `CodeReader`): `__init__(self, catalog: RepoCatalog, backend: CodeBackend, *, redaction_secret: bytes, limits: CodeLimits = CodeLimits())`.
- Produces (`fake.py`):
  - `@dataclass class FakeRepo: spec: RepoSpec; files: dict[str, bytes | str] = {}; symlinks: dict[str, str] = {}; commits: list[RawCommit] = []` (newest first); `commit: str = "f" * 40`; `synced: bool = True`.
  - `class InMemoryBackend` (a `CodeBackend`; oid = `sha1` of the content; `files_containing` returns None; `log` filters by `path` equal to a file or a directory prefix, `since` inclusive, `limit`).
  - `class FakeCodeReader(GuardedCodeReader)`: `__init__(self, repos: Sequence[FakeRepo], *, redaction_secret: bytes = b"fake-code-reader", limits: CodeLimits = CodeLimits())`; builds the catalog from the specs.

Guard behaviour (all in `GuardedCodeReader`; spec "Rules the guard enforces" is normative):
- `visible(spec, entry)`: `kind == "file"`, `size <= max_file_bytes`, `is_included(path, spec.include, spec.exclude)`, not `is_denied(path)`.
- `repos()`: `[s.info() for s in catalog.repos]`.
- `search`: query 1..`max_query_chars`, no `\n`, `\r`, `\0` else `InvalidRequestError`; pattern = `regex.compile(query if regex else regex.escape(query), regex.MULTILINE)` (compile error → `InvalidRequestError`); `path_glob` through `validate_glob`; `max_hits` clamped to `1..limits.max_hits`; deadline = now + `search_timeout_s`; candidates = visible entries matching the glob, sorted by path, minus `files_containing` result when literal and not None; for each `(entry, data)` from `backend.blobs`: skip binary; `text = prescrub(decode(data), path)`; `finditer(text, timeout=remaining)`; one hit per line; `red = Redactor(f"code:{repo}", secret).redact(line)` (one `Redactor` per call; `RedactionError` → skip the line); require `pattern.search(red, timeout=remaining)`; snippet = `snippet_window(red, m.start(), snippet_chars)`; stop at `max_hits`. Any `TimeoutError` or remaining <= 0 → `QueryTimeoutError("search did not finish within Ns; narrow it with path_glob or a more specific query")`.
- `read`: `normalize_path`; `is_denied` or not `is_included` → `PathNotAllowedError` (before any lookup); missing → `PathNotFoundError` (message says "is a directory" when it is a prefix of an entry); symlink/other → `PathNotAllowedError`; size > cap or binary → `PathNotAllowedError`; `start_line >= 1` and `end_line is None or end_line >= start_line` else `InvalidRequestError`; `start_line > total_lines` (and total > 0) → `InvalidRequestError`; lines = `split_lines(prescrub(decode(data), path))`; take lines from `start_line` while count < `max_read_lines`, line <= `end_line` and raw UTF-8 bytes so far <= `max_read_bytes`; a line over `max_line_chars` becomes `f"[line {n} omitted: {len} characters]"`; `text = Redactor(...).redact("\n".join(taken))` (`RedactionError` → `PathNotAllowedError("could not be safely redacted")`); `truncated` = stopped before `min(end_line or total, total)`.
- `list_paths`: glob validated (None = all), visible only, sorted, first `max_paths` (clamped `1..limits.max_paths`).
- `recent_changes`: `since` must be tz-aware else `InvalidRequestError`; `path` through `normalize_path` and `is_denied` (→ `PathNotAllowedError`); `max_commits` clamped; files = those passing `is_included` and not `is_denied`, first `max_files_per_commit`, `files_total` = count after filtering; subject: control chars → space, redacted, cut to 200 chars (redaction failure → `"[subject withheld]"`).

`tests/contract/code_repo.py` (data, used by Tasks 4 and 6):
- `REPO = "web-app"`; `DESCRIPTION = "Synthetic web app used by the code reader tests."`
- `TEST_LIMITS = CodeLimits(max_file_bytes=4096, search_timeout_s=1.0, max_read_lines=50)`
- `COMMITS`: list (oldest first) of `(iso_date, subject, changes: dict[str, bytes | None])`, three commits:
  1. `2026-11-01T10:00:00+00:00`, `"Initial import"`: `README.md`, `src/billing/__init__.py`, `src/billing/invoice.py` (contains `raise InvoiceError("currency mismatch")` and `def total_cents(`), `src/api/handlers.py` (contains `log.error("export failed: %s", err)`), `config/settings.py` (contains `AWS_ACCESS_KEY_ID = "AKIAFAKEFAKEFAKE0000"`, `GITHUB_TOKEN = "ghp_FAKEFAKEFAKEFAKEFAKE0000"`, `DB_PASSWORD = "FAKEFAKEFAKE0000"`, a runtime-built PEM block whose body line is `MIIFAKE`, `ADMIN = "ops@example.com"`, and a comment line `# legacy keys: AKIAFAKEFAKEFAKE0000 ghp_FAKEFAKEFAKEFAKEFAKE0000` that only the existing `Redactor` (not the pre-scrub) can catch), `src/long.py` (80 lines `x_N = N`), `.env` (`FLAG=dotenvonly`), `deploy/server.pem` (`pemonly`), `secrets/api.txt` (`secretdironly`), `keys/id_rsa` (`keyonly`), `config/credentials.json` (`{"x": "credjsononly"}`), `vendor/lib.js` (`vendoronly`), `assets/logo.png` (`b"\x89PNG\0\0pngonly"`), `big/data.txt` (5000 bytes containing `bigonly`), `src/fixtures/aaa.txt` (`"a" * 3000 + "b"`), `src/web/app.min.js` (a single 4090-char line containing `needle` at position 2000; stays under the 4096-byte test cap), `docs/crlf.txt` (`"one\r\ntwo needle\r\n"`).
  2. `2026-11-10T09:00:00+00:00`, `"Fix currency rounding (reported by ops@example.com)"`: changes `src/billing/invoice.py`.
  3. `2026-11-20T15:30:00+00:00`, `"Add retry to export handler"`: changes `src/api/handlers.py` and `secrets/api.txt`.
- `SYMLINKS = {"src/link_to_env": "../.env"}`
- `CATALOG_EXCLUDE = ("vendor/**",)`
- `def spec(url: str) -> RepoSpec`, `def final_files() -> dict[str, bytes]`, `def fake_repo() -> FakeRepo` (commits newest first as `RawCommit` with fake shas `f"{i:040x}"`).

`tests/contract/code_reader_contract.py`: `class CodeReaderContract` (`__test__ = False`, abstract `reader` fixture returning a reader built with `TEST_LIMITS`). Tests (each asserts through the public `CodeReader` methods only):
- `test_repos_lists_catalog` — `reader.repos() == [RepoInfo(name=REPO, description=DESCRIPTION, default_branch="main")]`.
- `test_unknown_repo_everywhere` — all five data methods with `"nope"` → `UnknownRepoError`.
- `test_search_literal` — `"currency mismatch"` → one hit at `src/billing/invoice.py`, line = index in `final_files()` content + 1, snippet contains the phrase.
- `test_search_regex_and_glob` — `r"export\s+failed"`, `regex=True` → `src/api/handlers.py`; `"def "` with `path_glob="src/api/**"` → only handlers paths; `"fixture"` with `path_glob="*.md"` → at least one hit and every hit path ends with `.md` (README.md is `"# Web app\nSynthetic fixture repo.\n"`).
- `test_search_max_hits` — `"def "`, `max_hits=1` → 1 hit.
- `test_search_hides_invisible_files` — each of `dotenvonly`, `pemonly`, `secretdironly`, `keyonly`, `credjsononly`, `vendoronly`, `pngonly`, `bigonly` → `[]` (also with `regex=True`).
- `test_search_rejects_bad_queries` — `""`, `"a\nb"`, `"x"*257`, regex `"("` → `InvalidRequestError`.
- `test_regex_timeout` — `"(a|a)+$"`, `regex=True`, `path_glob="src/fixtures/*"` → `QueryTimeoutError` in < 3 s.
- `test_read_slice` — `read(REPO, "README.md", 1, 1)` text == first line; `total_lines` right; `commit` non-empty; `truncated is False` (an explicit in-range request is not truncation; `truncated` only means a cap cut the requested range).
- `test_read_caps_lines` — a file of > 50 lines (add `src/long.py` with 80 lines to commit 1) → `end_line - start_line + 1 == 50`, `truncated`.
- `test_read_rejects_escape` — `"../x"`, `"/etc/passwd"`, `"src/../.env"` → `PathNotAllowedError`.
- `test_read_refuses_symlink_denied_excluded_binary_big` — `src/link_to_env`, `.env`, `.env.production` (absent), `deploy/server.pem`, `secrets/api.txt`, `keys/id_rsa`, `config/credentials.json`, `vendor/lib.js`, `assets/logo.png`, `big/data.txt` → `PathNotAllowedError`.
- `test_read_missing` — `"src/nope.py"` → `PathNotFoundError`; `"src/billing"` → `PathNotFoundError` mentioning directory.
- `test_read_bad_range` — `start_line=0`, `end_line < start_line`, `start_line=10_000` → `InvalidRequestError`.
- `test_planted_secrets_never_returned` — `read(config/settings.py)` text and every snippet from searches `"AKIA"`, `"ghp_"`, regex `r"ghp_\w+"`, `"FAKEFAKE"`, `"BEGIN"`, `"example.com"` contain none of `AKIAFAKEFAKEFAKE0000`, `ghp_FAKEFAKEFAKEFAKEFAKE0000`, `FAKEFAKEFAKE0000`, `MIIFAKE`, `ops@example.com`.
- `test_search_is_not_a_secret_oracle` — `reader.search(REPO, "AKIAFAKEFAKEFAKE0000") == []`.
- `test_crlf_file` — `read("docs/crlf.txt").text == "one\ntwo needle"`; search `"needle"` with `path_glob="docs/*"` → line 2, snippet without `\r`.
- `test_long_line_marker_and_snippet_cap` — search `"needle"` with `path_glob="src/web/*"` → snippet <= 240 chars containing `needle`; `read("src/web/app.min.js").text.startswith("[line 1 omitted:")`.
- `test_list_paths` — default list is sorted and equals the visible set (no `.env`, `deploy/server.pem`, `secrets/...`, `vendor/...`, `assets/logo.png`, `big/data.txt`, `src/link_to_env`); `glob="src/**/*.py"` only python under src; `max_paths=2` → 2.
- `test_recent_changes` — 3 commits newest first with the subjects (commit 2 subject redacted: no `ops@example.com`); dates tz-aware and equal to `COMMITS` dates; commit 3 `files == ("src/api/handlers.py",)` and `files_total == 1` (secret path filtered).
- `test_recent_changes_filters` — `path="src/api"` → subjects of commits 3 and 1; `since=2026-11-05T00:00Z` → commits 3 and 2; `max_commits=1` → commit 3 only.
- `test_recent_changes_rejects` — naive `since` → `InvalidRequestError`; `path="../x"` → `PathNotAllowedError`; `path="secrets"` → `PathNotAllowedError`.

`tests/connectors/code/test_code_fake.py`: `class TestFakeContract(CodeReaderContract)` with `reader` = `FakeCodeReader([fake_repo()], limits=TEST_LIMITS)`; plus `test_unsynced_fake_is_unavailable` (`FakeRepo(..., synced=False)` → `RepoUnavailableError` on `read`).

- [ ] **Step 1: Write** `code_repo.py`, the contract and `test_code_fake.py`. **Step 2: Run** → FAIL (imports).
- [ ] **Step 3: Implement** `guarded.py` and `fake.py`. **Step 4: Run** → PASS; gate green.
- [ ] **Step 5: Commit** `feat(code): guarded CodeReader, FakeCodeReader and contract suite`.

---

### Task 5: Git runner, mirror sync and code config

**Files:**
- Create: `fl/connectors/code/git.py`
- Modify: `fl/config.py` (add `GitCredentialConfig`, `CodeConfig`, field `code: CodeConfig = CodeConfig()` on `FirstlineConfig`)
- Test: `tests/connectors/code/test_code_git.py`, `tests/connectors/code/test_code_config.py`

**Interfaces:**
- Produces (`config.py`):
  - `class GitCredentialConfig(_Model)`: `host: str` (lowercase hostname without port or scheme, regex `^[a-z0-9][a-z0-9.-]{0,252}$`; compared with `url_host(url)`, which drops the port), `username: str = "x-access-token"` (non-empty, no whitespace/control), `token: SecretRef`.
  - `class CodeConfig(_Model)`: `mirror_dir: Path | None = None`, `fetch_timeout_seconds: int = Field(300, ge=10, le=3600)`, `credentials: list[GitCredentialConfig] = []` (duplicate hosts rejected). Method `mirror_path(self, store_path: Path) -> Path` → `mirror_dir` or `store_path.parent / "code-mirrors"`.
- Produces (`git.py`):
  - `class GitError(Exception)` (message already sanitised), `class GitTimeoutError(GitError)`.
  - `ENV_ALLOWLIST = ("PATH", "HOME", "LANG", "TMPDIR", "SSH_AUTH_SOCK", "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "NO_PROXY", "no_proxy", "SSL_CERT_FILE", "SSL_CERT_DIR", "GIT_SSL_CAINFO")`
  - `git_env(extra: Mapping[str, str] | None = None) -> dict[str, str]` — allowlisted vars from `os.environ` plus `GIT_TERMINAL_PROMPT=0`, `GIT_CONFIG_NOSYSTEM=1`, `GIT_CONFIG_GLOBAL=os.devnull`, `GIT_ALLOW_PROTOCOL=https:ssh:file`, `GIT_SSH_COMMAND="ssh -o BatchMode=yes"`, `GIT_OPTIONAL_LOCKS=0`, `LC_ALL=C`, then `extra`.
  - `BASE_ARGS = ("-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", "-c", "credential.helper=", "-c", "gc.autoDetach=false", "-c", "submodule.recurse=false")`
  - `run_git(args: Sequence[str], *, git_dir: Path | None, timeout_s: float, env_extra: Mapping[str, str] | None = None, stdin: bytes | None = None, ok_codes: Container[int] = (0,)) -> bytes` — argv = `["git", *BASE_ARGS, f"--git-dir={git_dir}"?, *args]`; `subprocess.run(..., shell=False, capture_output=True, timeout=timeout_s)`; `TimeoutExpired` → `GitTimeoutError`; exit code not in `ok_codes` → `GitError(f"git {args[0]} failed (exit {rc}): {first stderr line, sanitised, <= 200 chars}")`; `FileNotFoundError` (no git) → `GitError("git executable not found")`. Sanitise: `re.sub(r"://[^/@\s]*@", "://***@", s)`.
  - `CREDENTIAL_HELPER = '!f() { test "$1" = get && printf "username=%s\\npassword=%s\\n" "$FIRSTLINE_GIT_USERNAME" "$FIRSTLINE_GIT_PASSWORD"; }; f'`
  - `credential_for(url: str, credentials: Sequence[GitCredentialConfig]) -> tuple[list[str], dict[str, str]]` — https URL whose `url_host` equals a credential host: `(["-c", f"credential.helper={CREDENTIAL_HELPER}"], {"FIRSTLINE_GIT_USERNAME": c.username, "FIRSTLINE_GIT_PASSWORD": c.token.resolve(...)})`; otherwise `([], {})`.
  - `mirror_path(mirror_dir: Path, name: str) -> Path` → `mirror_dir / f"{name}.git"`.
  - `@dataclass(frozen=True) class SyncResult: name: str; ok: bool; commit: str | None = None; error: str | None = None`
  - `sync_mirror(spec: RepoSpec, mirror_dir: Path, *, credentials: Sequence[GitCredentialConfig] = (), timeout_s: float = 300) -> SyncResult` — resolve credentials first (a missing env var fails before any git call); `mkdir(parents=True, mode=0o700)`; `git init --bare -q <path>` if `<path>/HEAD` missing; `fetch --no-tags --prune --no-recurse-submodules --quiet <url> +refs/heads/<b>:refs/heads/<b>`; `rev-parse --verify --quiet refs/heads/<b>^{commit}`; any `GitError`/`ConfigError` → `ok=False` with the message. Never raises for git or credential failures.
  - `ls_remote(spec: RepoSpec, *, credentials: Sequence[GitCredentialConfig] = (), timeout_s: float = 30) -> str` — `ls-remote <url> refs/heads/<b>` (no git dir); returns the sha; raises `GitError` when the branch is absent.
  - `resolve_commit(git_dir: Path, branch: str, timeout_s: float) -> str | None`.

- [ ] **Step 1: Write failing tests**

`test_code_config.py`:
- `test_code_defaults` — minimal config (copy of what `tests/test_config.py` uses) → `cfg.code.mirror_dir is None`, `cfg.code.mirror_path(Path("/x/fl.db")) == Path("/x/code-mirrors")`.
- `test_code_credentials_parse_and_validate` — valid entry ok; `host: "https://x"`, duplicate hosts, `token: "plain"` → `ConfigError`.

`test_code_git.py` (helpers in the test file: `make_source(tmp_path) -> Path` builds a small repo with `git init -b main`, two commits; `GIT_TEST_ENV`):
- `test_git_env_is_minimal(monkeypatch)` — `monkeypatch.setenv("FIRSTLINE_TEST_LEAK", "x")`; not in `git_env()`; `GIT_TERMINAL_PROMPT == "0"`, `GIT_CONFIG_GLOBAL == os.devnull`.
- `test_sync_creates_bare_mirror(tmp_path)` — `sync_mirror(spec(file://src), tmp_path/"m")` ok, commit == source head; mirror has `HEAD`, `objects`, no `src/` files, `core.bare` true; nothing under the mirror besides git internals.
- `test_sync_is_incremental` — new commit in source, sync again → new commit.
- `test_sync_failure_is_reported(tmp_path)` — URL to a missing `file://` path → `ok False`, error starts with `git fetch failed`.
- `test_hooks_never_run(tmp_path)` — after the first sync, write an executable `hooks/reference-transaction` in the mirror that touches `tmp_path/"ran"`; sync a new commit; marker absent.
- `test_credentials_reach_git_only_via_env(monkeypatch)` — `monkeypatch.setenv("FL_TEST_TOKEN", "tok-FAKE")`; `args, env = credential_for("https://git.example.com/a.git", [cred])`; `"tok-FAKE"` not in any arg; `env["FIRSTLINE_GIT_PASSWORD"] == "tok-FAKE"`; then `run_git([*args, "credential", "fill"], git_dir=None, timeout_s=10, env_extra=env, stdin=b"protocol=https\nhost=git.example.com\n\n")` returns output containing `password=tok-FAKE` (proves the helper works offline). `run_git` must therefore place caller args before the subcommand, i.e. argv = `["git", *BASE_ARGS, *(--git-dir=...), *args]`. Also `credential_for("ssh://...")` and a different host → `([], {})`.
- `test_missing_credential_env_fails_sync(monkeypatch, tmp_path)` — https URL with credential whose env var is unset → `ok False`, error mentions the env var name; no network attempted (credential resolution happens before fetch).
- `test_timeout_maps_to_git_timeout(monkeypatch)` — monkeypatch `subprocess.run` to raise `TimeoutExpired` → `run_git` raises `GitTimeoutError`.
- `test_ls_remote_file_url(tmp_path)` — returns the source head.

- [ ] **Step 2: Run** → FAIL. **Step 3: Implement.** **Step 4: Run** → PASS; gate green.
- [ ] **Step 5: Commit** `feat(code): hardened git runner, read-only mirror sync and code config`.

---

### Task 6: LocalGit backend and reader

**Files:**
- Create: `fl/connectors/code/localgit.py`
- Test: `tests/connectors/code/test_code_localgit.py` (and add `build_git_repo(dest: Path) -> Path` to `tests/contract/code_repo.py`, building `COMMITS` and `SYMLINKS` with committer/author dates from `COMMITS`)

**Interfaces:**
- Consumes: Tasks 1-5.
- Produces:
  - `class LocalGitBackend` (a `CodeBackend`): `__init__(self, mirror_dir: Path, *, timeout_s: float = 30.0)`.
    - `snapshot`: `resolve_commit`; None or missing mirror → `RepoUnavailableError(f"repo {name!r} is not synced yet; run `firstline code sync`")`; `ls-tree -r -l -z --full-tree <commit>` parsed (mode `120000` → symlink, `100644`/`100755` → file, else other; size `-` → 0; paths that are not valid UTF-8 skipped); cache the last snapshot per repo keyed by commit.
    - `blob`: `cat-file blob <oid>`.
    - `blobs`: `cat-file --batch` fed oids in chunks whose summed sizes stay <= 8 MiB; each chunk's `timeout_s` = remaining time to `deadline`; `GitTimeoutError` or remaining <= 0 → `QueryTimeoutError`; parse `<oid> blob <size>\n<data>\n`.
    - `files_containing`: `grep -l -z -F -I -e <literal> <commit>` with `ok_codes=(0, 1)`, timeout to deadline; strip the `<commit>:` prefix.
    - `log`: `--literal-pathspecs log -z --first-parent --diff-merges=first-parent --name-only --no-renames --format=%x1e%H%x1f%cI%x1f%s -n <limit> [--since=<UTC ISO>] <commit> [-- <path>]`; parse NUL tokens: a token starting with `\x1e` (optionally after `\n`) that matches `\x1e([0-9a-f]{40,64})\x1f([^\x1f]+)\x1f(.*)` starts a commit; other non-empty tokens (leading `\n` stripped) are its files.
    - Any other `GitError` → `RepoUnavailableError(f"git failed for repo {name!r}")` (details only in the log, sanitised).
  - `class LocalGitCodeReader(GuardedCodeReader)`: `__init__(self, catalog: RepoCatalog, *, mirror_dir: Path, redaction_secret: bytes, limits: CodeLimits = CodeLimits(), timeout_s: float = 30.0)`.

- [ ] **Step 1: Write failing tests**
- `class TestLocalGitContract(CodeReaderContract)` — fixture builds the source with `build_git_repo(tmp_path/"src")`, catalog with `spec("file://...")`, `sync_mirror`, returns `LocalGitCodeReader(..., limits=TEST_LIMITS)`.
- `test_reads_fixed_ref_until_sync` — commit a change to `README.md` in the source; reader still returns the old text; after `sync_mirror` the new text.
- `test_unsynced_repo_is_unavailable` — catalog repo never synced → `RepoUnavailableError` from `read`, `search`, `list_paths`, `recent_changes`.
- `test_missing_branch_is_unavailable` — catalog `default_branch="release"` (absent upstream): `sync_mirror` returns `ok False`; reader raises `RepoUnavailableError`.
- `test_latin1_and_unicode_paths` — repo with `docs/café notes.md` (UTF-8 name) containing `caf\xe9 au lait` (Latin-1 bytes) → listed, `search("au lait")` hit, `read` text contains `\ufffd`.
- `test_option_like_query_is_literal` — files containing `-e` and `--output=x`; `search("-e")` and `search("--output=x")` return hits and create no files; `list_paths(glob=":(top)*")` → `[]` without error.
- `test_literal_prefilter_used` — monkeypatch `LocalGitBackend.blobs` to record entries; literal `"currency mismatch"` search only passes `src/billing/invoice.py`.

- [ ] **Step 2: Run** → FAIL. **Step 3: Implement.** **Step 4: Run** → PASS; gate green.
- [ ] **Step 5: Commit** `feat(code): LocalGitCodeReader over read-only bare mirrors`.

---

### Task 7: CLI sync, doctor, examples and wiring

**Files:**
- Create: `fl/connectors/code/admin.py`; update `fl/connectors/code/__init__.py` to re-export `FakeCodeReader`, `LocalGitCodeReader`, `RepoCatalog`, `open_code_reader`.
- Modify: `fl/cli.py` (add `code_app = typer.Typer(help=...)`, `app.add_typer(code_app, name="code")`, command `sync`; doctor: call `doctor_report` after the context-pack check and add code credential refs to `refs`), `fl/app.py` (`resolve_paths` also resolves a relative `code.mirror_dir`), docstring of `cli.py` lists `code sync`.
- Create: `context-packs/example-saas/repos.yaml` and identical `fl/_examples/context-packs/example-saas/repos.yaml`; add a `repos.yaml` row to both pack `README.md`s.
- Modify: `firstline.example.yaml` and identical `fl/_examples/firstline.example.yaml` (commented `code:` block from the spec, after `store_path`).
- Test: `tests/test_cli_code.py`

**Interfaces:**
- Produces (`admin.py`):
  - `catalog_path(cfg: FirstlineConfig) -> Path` → `cfg.context_pack / REPOS_FILE`.
  - `open_code_reader(cfg: FirstlineConfig, *, redaction_secret: bytes) -> LocalGitCodeReader | None` — None when no `repos.yaml`; `ConfigError` when invalid.
  - `sync_repos(cfg: FirstlineConfig, only: str | None = None) -> list[SyncResult]` — `UnknownRepoError` for an unknown `only`.
  - `@dataclass class DoctorReport: lines: list[str]; warnings: list[str]; errors: list[str]`
  - `doctor_report(cfg: FirstlineConfig, *, offline: bool) -> DoctorReport` — lines `code: no repos.yaml in context pack (code reading off)` or `code: {n} repo(s), mirrors in {dir}`; per repo `code repo {name}: mirror at {sha[:12]}` or warning `code repo {name}: not synced yet (run: firstline code sync)`; when not offline, `code repo {name}: remote reachable` or error `code repo {name}: remote check failed: {msg}`; invalid catalog → error `repos.yaml: {msg}`.
- CLI output: `{name}: synced {sha[:12]}` / `{name}: error: {msg}`, then `code sync: {ok} ok, {failed} failed`; exit 1 if any failed or `--repo` unknown; no `repos.yaml` → `code sync: no repos.yaml in {pack}; nothing to sync`, exit 0.
- Example `repos.yaml`: one repo `web-app`, `url: https://git.example.com/northwind/web-app.git`, `default_branch: main`, description `Customer-facing web app and REST API (Python).`, `exclude: ["vendor/**", "**/*.min.js"]`, with a header comment explaining the file and the deny-list.

- [ ] **Step 1: Write failing tests** (`tests/test_cli_code.py`, reuse the `invoke`/`init_dir` pattern from `tests/test_cli.py` by copying the two small helpers):
- `test_example_pack_has_valid_catalog` — `RepoCatalog.load(PACK / "repos.yaml").names() == ["web-app"]`.
- `test_doctor_offline_reports_unsynced_repo_as_warning(tmp_path)` — `init` then `doctor --offline` exits 0, output contains `code: 1 repo(s)` and `warning: code repo web-app: not synced yet`.
- `test_code_sync_and_doctor_after_sync(tmp_path)` — init; replace pack `repos.yaml` with a `file://` repo built by `build_git_repo`; `code sync --config` exits 0 with `web-app: synced`; doctor offline shows `mirror at`; mirror lives under `tmp_path/"code-mirrors"`.
- `test_code_sync_failure_exits_1(tmp_path)` — `file://` URL to a missing path → exit 1, `web-app: error:`.
- `test_code_sync_unknown_repo_exits_1`, `test_code_sync_without_catalog_exits_0`.
- `test_doctor_online_checks_remote(tmp_path)` — `file://` catalog, doctor without `--offline` and with the Jira/LLM network checks monkeypatched out (patch `firstline.cli._capability` to return `"ok"`) → `remote reachable`.
- `test_relative_mirror_dir_resolves_against_config_dir(tmp_path)` — `code: {mirror_dir: ./mirrors}` → `resolve_paths(...).code.mirror_dir == (tmp_path/"mirrors").resolve()`.
- `test_open_code_reader` — returns a reader for the synced example; None without `repos.yaml`.
- Existing `tests/test_cli.py::test_packaged_examples_match_repo_copies` and `test_doctor_offline_ok` must still pass unchanged.

- [ ] **Step 2: Run** → FAIL. **Step 3: Implement.** **Step 4: Run** → PASS; full gate green.
- [ ] **Step 5: Commit** `feat(cli): firstline code sync, doctor code checks and example repos.yaml`.

---

### Task 8: Redacted snapshot export (scope addition)

Spec: the "Addendum (2 Dec 2026): redacted snapshot export" section is normative for this task.

**Files:**
- Modify: `fl/ports/code.py` (add `SkipReason` Literal, `SkippedPath`, `SnapshotInfo`, `SnapshotExporter` Protocol exactly as in the addendum)
- Create: `fl/connectors/code/snapshot.py` (the filesystem writer: layout, safe exclusive create, permissions) — the guard decides what to write and redacts; the writer only writes
- Modify: `fl/connectors/code/guarded.py` (`GuardedCodeReader.export_snapshot`; `CodeLimits.export_timeout_s: float = 600.0`; at most 1000 `skipped` entries listed)
- Test: `tests/contract/code_reader_contract.py` (new contract tests, so they run on the fake, the grep-prefilter fake and real git), `tests/connectors/code/test_code_snapshot.py` (writer unit tests)

**Interfaces:**
- Consumes: `GuardedCodeReader.visible`, `_redacted_lines`, backend `snapshot`/`blobs`, `normalize_path`, `is_denied`, `is_included`, `is_binary`, `RedactionError`.
- Produces: `GuardedCodeReader.export_snapshot(repo, root, *, ref=None, max_total_bytes=256 * 1024 * 1024) -> SnapshotInfo`, satisfying `SnapshotExporter` structurally (pyright-checked assignment in a test).
- Skip reason precedence for every tree entry: denied > excluded > symlink > not_a_file > unsafe_path > too_large > binary > redaction_failed; `over_total_cap` for files not written because a cap stopped the export.

- [ ] **Step 1: Write failing tests** (contract unless noted; a fresh `tmp_path / "run"` root per test; a fixture makes the tree writable again on teardown so pytest can clean up):
  - `test_export_layout_and_files` — `info.repo_dir == root / REPO`; `info.files` equals `reader.list_paths(REPO, max_paths=1000)` minus binaries, sorted; every listed file exists; `file_count == len(files)`; `total_bytes` equals the sum of written sizes; `commit` equals `read(REPO, "README.md").commit`.
  - `test_export_redacts_planted_secrets` — no exported file contains `AKIAFAKEFAKEFAKE0000`, `ghp_FAKEFAKEFAKEFAKEFAKE0000`, `FAKEFAKEFAKE0000`, `MIIFAKE` or `ops@example.com`; `config/settings.py` exists and contains a placeholder or marker.
  - `test_export_is_line_preserving` — for every exported file, `len(split_lines(exported)) == len(split_lines(decode(source)))` with `source` from `code_repo.final_files()`; every source line that contains no planted value and no `@` is identical in the export; a source ending with `\n` exports ending with `\n`; `docs/crlf.txt` exports as `"one\ntwo needle\n"`; `src/web/app.min.js` keeps its single long line (no marker).
  - `test_export_leaves_out_secrets_symlinks_and_binaries` — absent on disk: `.env`, `deploy/server.pem`, `secrets/api.txt`, `keys/id_rsa`, `config/credentials.json`, `vendor/lib.js`, `assets/logo.png`, `big/data.txt`, `src/link_to_env`; `skipped` has them with reasons `denied` ×5, `excluded`, `binary`, `too_large`, `symlink`.
  - `test_export_permissions` — every file `0o444`, every directory including `repo_dir` `0o555` (`stat.S_IMODE`).
  - `test_export_size_cap_truncates` — `max_total_bytes=200` → `truncated is True`, `truncated_reason == "size"`, `total_bytes <= 200`, some `skipped` entry has reason `over_total_cap`, `skipped_total >= len(skipped)`.
  - `test_export_refuses_existing_repo_dir_and_bad_ref` — a second export into the same root → `InvalidRequestError` and the first export is untouched; `ref="0" * 40` → `InvalidRequestError`; `ref=info.commit` into a new root works; unknown repo → `UnknownRepoError`.
  - Writer unit tests (`test_code_snapshot.py`): a symlink planted inside the destination is never followed (the write fails, nothing is written outside the root); a path with `..` or an absolute path is refused by the writer even if handed one; directories are only created under `repo_dir`.
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement.** **Step 4: Run** → PASS; full gate green.
- [ ] **Step 5: Commit** `feat(code): redacted, line-preserving snapshot export` (+ Co-Authored-By trailer).
