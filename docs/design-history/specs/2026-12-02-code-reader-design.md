# CodeReader: read-only code access for the investigate lane

> **Design history.** This is the design spec this part of Firstline was built from, kept as a record. The code and the README are the source of truth.

Status: approved scope (Phase 1), designed 2 Dec 2026; built and updated
2 Dec 2026 to match the shipped behaviour (review rulings are folded in; see C14-C27).

## Goal

The `investigate` lane needs to search and read a team's source code and see what changed
recently, on any git host (GitHub, GitLab, Bitbucket, self-hosted). This adds a read-only
`CodeReader` port, a plain-git implementation over local bare mirrors, a fake for tests, a
repo catalog in the context pack, a `code:` config section, `firstline code sync` and a
`doctor` check. Nothing here writes to a git host or to a working tree.

## Shape

```
firstline/ports/code.py              CodeReader Protocol, pydantic models, error types
firstline/connectors/code/
  paths.py                           path normalisation, globs, deny-list, include/exclude
  catalog.py                         RepoSpec / RepoCatalog, loaded from <pack>/repos.yaml
  text.py                            code secret pre-pass, binary check, line helpers
  guarded.py                         CodeLimits, CodeBackend, GuardedCodeReader (all rules)
  fake.py                            InMemoryBackend + FakeCodeReader
  git.py                             hardened git runner, sync_mirror, ls_remote
  localgit.py                        LocalGitBackend, LocalGitCodeReader
  admin.py                           open_code_reader / sync_repos / doctor_report
```

`GuardedCodeReader` owns every safety rule; a backend only lists a snapshot, returns blob
bytes, optionally prefilters literal searches and returns raw commits. The fake and the git
implementation share the same guard, so the contract tests run the same rules through both
and lane tests get a fake that behaves like production.

Lanes import only `firstline.ports.code`. `firstline.ports` is added to the import-linter
writeback-boundary contract, so it can never import connectors or `actions.writeback`.

## Port

```python
class CodeReader(Protocol):
    def repos(self) -> list[RepoInfo]: ...
    def search(
        self,
        repo: str,
        query: str,
        *,
        regex: bool = False,
        path_glob: str | None = None,
        max_hits: int = 20,
    ) -> list[CodeHit]: ...
    def read(
        self, repo: str, path: str, start_line: int = 1, end_line: int | None = None
    ) -> CodeSlice: ...
    def list_paths(
        self, repo: str, glob: str | None = None, *, max_paths: int = 200
    ) -> list[str]: ...
    def recent_changes(
        self,
        repo: str,
        path: str | None = None,
        *,
        since: datetime | None = None,
        max_commits: int = 20,
    ) -> list[CommitInfo]: ...
```

Models (frozen pydantic): `RepoInfo(name, description, default_branch)` (no URL),
`CodeHit(path, line, snippet)`, `CodeSlice(path, commit, start_line, end_line, total_lines,
text, truncated)`, `CommitInfo(sha, date, subject, files, files_total)` (no author name or
email). Errors: `CodeReaderError` and its subclasses `UnknownRepoError`,
`InvalidRequestError`, `PathNotAllowedError`, `PathNotFoundError`, `QueryTimeoutError`,
`RepoUnavailableError`. Every message is safe to show the model (no URLs, no stderr).

## Rules the guard enforces

- **Catalog only.** `repo` must be a catalog name; anything else is `UnknownRepoError`.
- **Fixed ref.** Each call resolves `refs/heads/<default_branch>` to one commit and reads
  everything at that commit.
- **Paths.** Reject empty, absolute (`/x`, `C:`, `\\`), any `..` segment, backslash, NUL or
  control characters (C0, DEL, C1, U+2028/U+2029) and paths over 1024 chars
  (`PathNotAllowedError`). A leading `./`, repeated `/` and a trailing `/` are normalised.
  Symlinks (mode 120000) and submodules are never listed, searched or read. Tree entries
  whose path would not survive normalisation unchanged are invisible everywhere.
- **Visibility.** A file is visible when it is a regular blob, its size is at most
  `max_file_bytes` (512 KiB), it matches a catalog `include` glob and no `exclude` glob, and
  no path segment hits the deny-list. Denied or excluded paths raise `PathNotAllowedError`
  whether or not they exist (no existence oracle). Binary blobs (NUL in the first 8000
  bytes) are refused by `read` and skipped by search; `list_paths` may list them (a path is
  not content, and visibility is decided without reading blobs).
- **Deny-list** (case-insensitive, on any segment): `.env`, `.env.*`, `*.env`, `*.pem`,
  `*.key`, `*.p12`, `*.pfx`, `*.jks`, `*.keystore`, `*.kdbx`, `*.gpg`, `*.ppk`, `*.tfstate`,
  `*.tfstate.*`, `*.tfvars`, `*.tfvars.json`, `.terraform`, `*id_rsa*`, `*id_dsa*`,
  `*id_ecdsa*`, `*id_ed25519*`, `secrets`, `.secrets`, `*credentials*.json`,
  `*service-account*.json`, `*.dockerconfigjson`, `.npmrc`, `.pypirc`, `.netrc`, `.pgpass`,
  `.boto`, `.git-credentials`, `.htpasswd`, `.dockercfg`, `.docker`, `.aws`, `.ssh`,
  `.gnupg`, `.kube`, `kubeconfig*`, `.git`. (A bare `credentials` directory is not denied:
  it would hide ordinary source code.)
- **Globs.** `**` crosses directories, `*` and `?` stay in one segment, `[...]` classes work.
  A glob without `/` matches the basename (so `./*.py` normalises to a basename glob).
  Matching is per segment with `fnmatch` plus a DP over `**`, so no glob can backtrack
  catastrophically.
- **Search.** Literal by default (`regex=False` escapes the query); `regex=True` compiles with
  the `regex` package. Queries are 1-256 characters with no newline or NUL. Regex mode is
  "simple regex", checked conservatively on the pattern text before compiling: every
  unescaped brace group counts (inside a class too, and after `\p`/`\P`/`\N` when its body
  is a repeat); digit groups are counted repeats with bounds <= 100, at most two per query,
  and a product of upper bounds <= 1000; other brace groups (fuzzy constraints) are
  rejected unless they are `\p{..}`/`\N{..}` names; `(?#` comments, verbose and
  `V0`/`V1` flag groups and NUL-matching escapes are rejected (`InvalidRequestError`).
  Patterns are compiled with `cache_pattern=False`, so compilation cannot exhaust memory
  and compiled model input is not retained. A literal `{` in a regex must be escaped.
  Every match runs under one per-call deadline
  (`code.search_timeout_seconds`, default 5 s) through `regex`'s `timeout=`; pre-scrub and
  redaction are bounded by the same deadline; overrunning raises `QueryTimeoutError`.
- **Matching never sees secrets.** Each candidate file is pre-scrubbed and redacted as a
  whole, then matched on a masked view of the redacted lines in which every placeholder and
  pre-scrub marker is replaced by NULs of the same length. A query can therefore never
  match inside or across a replacement, and hits depend only on text that is shown anyway.
  Snippets come from the unmasked redacted line.
- **Literal prefilter.** Literal searches narrow candidates with the backend's
  `files_containing`, which must return a superset that does not depend on secret content:
  every file whose raw bytes contain the literal plus every text file holding a byte >= 0x80
  (NFKC and format-character stripping only change non-ASCII text). For a non-ASCII
  candidate the guard first checks the literal against the normalised pre-scrubbed text and
  skips the file without redacting it when that check fails (normalising the raw text
  instead would let a combining character inside a hidden value decide the outcome). Both steps only narrow; the masked
  redacted text decides hits. Regex searches have no prefilter.
- **Redaction.** Every snippet, slice and commit subject leaves the reader redacted:
  first a line-preserving code pre-pass (PEM private-key blocks; quoted credential literals
  such as `password = "..."`, `cfg["api_key"] = '...'`; unquoted `key: value` /
  `KEY=value` to end of line in config-like files: `.yaml .yml .ini .cfg .conf .properties
  .toml .env .envrc .sh .bash .zsh`, `Dockerfile*`, `*.dockerfile`, `.env.*`), which also
  sweeps every other copy of each value it replaced anywhere in the file (fail closed past
  500 values or when the whole scrub exceeds its timeout); then the existing `firstline.safety.redact.Redactor` over the
  whole file in two passes (the first records every detectable value, the second sweeps
  glued copies), one `Redactor` per file with case key `code:<repo>` (placeholders are
  HMAC-derived, so they match across files). Redaction happens before any slicing,
  capping or matching. A file that cannot be redacted safely is refused by `read` and
  skipped (and logged by path) by search.
- **Caps.** `max_hits` <= 100, `max_paths` <= 1000, `max_commits` <= 100 (clamped to 1..cap);
  `read` returns at most 400 lines and 64 KiB of redacted text (a single first line over the
  byte cap is cut at the cap); redacted lines over 4000 characters are replaced by a marker
  in `read`; snippets are at most 240 characters; at most 50 files per commit.
- **History.** `recent_changes(path)` rejects denied or excluded paths, lists only files
  under `path`, drops commits with no visible file under `path`, and never lists symlinks.
  Subjects get the pre-pass and the Redactor; control characters become spaces; at most
  200 characters; `[subject withheld]` when redaction fails.

## Git implementation

- Requires git >= 2.32 (`GIT_CONFIG_GLOBAL` isolation); `doctor` checks it.
- Mirror per repo: `<mirror_dir>/<name>.git`, created with `git init --bare --template=
  --initial-branch=<branch> -- <path>` (no sample hooks) and updated with `git fetch
  --no-tags --prune --no-recurse-submodules --no-write-fetch-head <url>
  +refs/heads/<branch>:refs/heads/<branch>`. No remotes are configured, the URL is never
  stored in the mirror, no working tree is ever checked out, nothing is ever pushed. A
  successful sync writes `<mirror>/firstline-sync.json` (UTC time and commit).
- Every git call: fixed argv, no shell, a timeout (on timeout the whole process group is
  killed), `--git-dir` explicit where a repository is involved, a neutral empty cwd with
  `GIT_CEILING_DIRECTORIES` (no repository discovery from the caller's directory), a
  minimal allowlisted environment (PATH, HOME, LANG, TMPDIR, proxies incl. ALL_PROXY, SSH
  agent, CA bundle) plus `GIT_TERMINAL_PROMPT=0`, `GIT_CONFIG_NOSYSTEM=1`,
  `GIT_CONFIG_GLOBAL=/dev/null`, `GIT_ALLOW_PROTOCOL=https:ssh:file`,
  `GIT_SSH_COMMAND="ssh -o BatchMode=yes"`, `GIT_OPTIONAL_LOCKS=0`, `LC_ALL=C`, and
  `-c core.hooksPath=/dev/null -c core.fsmonitor=false -c credential.helper=
  -c http.followRedirects=false -c gc.autoDetach=false -c submodule.recurse=false`. Reads
  also set `GIT_NO_LAZY_FETCH=1`.
- Credentials: https only, matched by host from `code.credentials`. The token travels in
  the child environment and is handed to git by a fixed inline credential helper scoped to
  `credential.https://<host[:port]>.helper`, so it never answers for another host; it is
  never in argv, the URL, the mirror or logs. SSH URLs use the operator's SSH agent.
- Reads use `git rev-parse`, `git ls-tree -r -l -z` (cached per commit), `git cat-file
  blob`, `git cat-file --batch` (chunked by known sizes), `git grep -l -z -F -I` plus a
  bytewise `[\x80-\xff]` grep for the non-ASCII superset, and `git --literal-pathspecs log
  --first-parent --diff-merges=first-parent --name-only --no-renames -z` with each header
  framed by a per-call random nonce (file names cannot forge commits) and
  `--since-as-filter` on git >= 2.39 (`--since` before that, which can stop early on
  non-monotonic committer dates; an exact date filter runs in Python either way). A git
  timeout on a read is `QueryTimeoutError`; any other git failure is
  `RepoUnavailableError` with details only in the log.

## Catalog and config

`<context_pack>/repos.yaml`:

```yaml
repos:
  - name: web-app                       # [A-Za-z0-9][A-Za-z0-9._-]{0,63}
    url: https://git.example.com/northwind/web-app.git
    default_branch: main
    description: Customer-facing web app and REST API (Python).
    include: ["**"]
    exclude: ["vendor/**"]
```

URLs: `https://host[:port]/...` without userinfo, query, fragment or empty port;
`ssh://[user@]host/...`; scp-style `user@host:path`; `file:///<path>`. Schemes must be
lowercase and usernames must start with a letter or digit. Everything else (http, git://,
ext::, URLs with passwords, IPv6 literals) is rejected at load time.

`firstline.yaml`:

```yaml
code:
  mirror_dir: ./code-mirrors     # default: <store_path dir>/code-mirrors
  fetch_timeout_seconds: 300
  search_timeout_seconds: 5
  credentials:
    - { host: git.example.com, username: x-access-token, token: env:GIT_TOKEN }
```

## CLI

- `firstline code sync [--config] [--repo NAME]`: fetch every catalog repo into its mirror;
  one line per repo; exit 1 if any failed.
- `firstline doctor`: git present and >= 2.32; catalog valid; per repo mirror commit and
  time since last sync (warning past 48 h, or when the mirror exists but the branch is
  missing) or a warning to run sync; credential env refs checked like other secrets; when
  not `--offline`, `git ls-remote` reachability per repo.
- Wiring for lanes: `firstline.connectors.code.open_code_reader(cfg, redaction_secret=...)`
  returns a `LocalGitCodeReader` (or None without `repos.yaml`).

## Decisions (made here, recorded for the parent)

| # | Decision | Why |
|---|----------|-----|
| C1 | Added `repos()` to the port | The lane must tell the model which repos exist; returns names and descriptions only |
| C2 | `search(..., regex=False)` flag; literal by default | Most queries are error strings or identifiers; regex is opt-in |
| C3 | `max_paths` / `max_commits` instead of `max` | Avoid shadowing the builtin; explicit at call sites |
| C4 | One guard (`GuardedCodeReader`) over two backends | Fake and git share every safety rule; contract tests cover both |
| C5 | Redact with the full `Redactor` (all kinds), plus a code pre-pass for PEM keys and quoted credential literals | The existing detector misses private keys and hard-coded passwords, the most common secrets in repos |
| C6 | Hits must still match after redaction | Search is not an oracle for secret values |
| C7 | Denied paths raise `PathNotAllowedError` even if absent | No existence oracle for secret files |
| C8 | Paths, shas and dates are not redacted | They are identifiers the lane needs verbatim; content and subjects are redacted |
| C9 | First-parent history | "What landed on the default branch" is what an investigation needs |
| C10 | Committer date | When the change reached the branch, not when it was written |
| C11 | No `http://` or `git://` remotes | Cleartext transport; use https or ssh |
| C12 | Reads never touch the network; a missing mirror is `RepoUnavailableError` | Sync is an explicit operator step (`firstline code sync`) |
| C13 | Missing mirror is a doctor warning, not an error | A fresh `init` + `doctor --offline` must stay green |
| C14 | `truncated` means a cap cut the requested range | An explicit in-range request is not truncation |
| C15 | Credential `host` is a bare hostname | Matched against the URL host; the helper key carries the real port |
| C16 | Regex mode matches only redacted text | Lookaround patterns would otherwise turn the re-check into a secret oracle |
| C17 | Whole-file two-pass redaction, one `Redactor` per file | Glued copies of a secret are caught only by the sweep of values seen elsewhere in the file; a per-call `Redactor` would hit its 2000-value cap |
| C18 | Matching on a masked view (replacements become NULs) | Queries cannot touch placeholder text, so the raw prefilter is safe for every literal query |
| C19 | Prefilter superset includes every non-ASCII file, narrowed by a normalised-text check | NFKC/format-char stripping can create matches that raw bytes only hold inside a secret |
| C20 | Pre-scrub sweeps every copy of a value it replaced | A password redacted on one line must not survive in a DSN or comment on another |
| C21 | Regex limits (counted repeats <= 100, at most two, no fuzzy, no NUL) | `regex.compile` expands repeats eagerly and holds the GIL; the deadline cannot cover compilation |
| C22 | Host-scoped credential helper, `http.followRedirects=false` | A redirect or `insteadOf` rewrite must never receive the token |
| C23 | Neutral cwd + `GIT_CEILING_DIRECTORIES` for every git call | The caller's checkout config (`insteadOf`, proxies) must not apply |
| C24 | Per-call nonce framing of `git log` headers | Crafted file names could otherwise forge commits |
| C25 | `--since-as-filter` on git >= 2.39, `--since` fallback | Exact semantics where available without a hard floor above 2.32 |
| C26 | `list_paths` may list binaries | Visibility is decided from the tree; reading is refused |
| C27 | git >= 2.32 required, checked by doctor | Older git silently ignores `GIT_CONFIG_GLOBAL` |

Known limits: unquoted values in config-like files are scrubbed to end of line (trailing
non-secret text on that line is lost); the pre-scrub sweep is per file, so a copy of a
pre-scrubbed value in another file (or a zero-width/fullwidth look-alike copy) stays
visible unless the Redactor detects it; weak values such as `postgres` are over-redacted
wherever they appear and can be guessed from context; paths may reveal names of files whose content is
hidden (C8); on git < 2.39 `since` can drop commits on skewed histories;
`GIT_NO_LAZY_FETCH` needs git >= 2.44 (mirrors made by `sync` never use partial clone).

## Addendum (2 Dec 2026): redacted snapshot export

Requested by the investigate lane's design: the investigate lane runs on the Claude Agent SDK, whose
Read/Grep/Glob tools work on a plain directory, so the lane needs a redacted filesystem copy
of a repo.

```python
class SkippedPath(BaseModel):
    path: str
    reason: SkipReason


class SnapshotInfo(BaseModel):
    repo: str
    commit: str
    repo_dir: Path  # <root>/<repo>
    files: tuple[str, ...]  # repo-relative, sorted, written
    file_count: int
    total_bytes: int  # bytes written
    skipped: tuple[SkippedPath, ...]  # listed up to 1000
    skipped_total: int
    truncated: bool
    truncated_reason: Literal["size", "time"] | None


class SnapshotExporter(Protocol):
    def export_snapshot(
        self,
        repo: str,
        root: Path,
        *,
        ref: str | None = None,
        max_total_bytes: int = 256 * 1024 * 1024,
    ) -> SnapshotInfo: ...
```

`SkipReason` is one of `denied`, `excluded`, `symlink`, `not_a_file`, `unsafe_path`,
`too_large`, `binary`, `redaction_failed`, `unwritable`, `over_total_cap`.

- **Unclean paths are escaped.** Any `skipped` entry whose path is unclean (whatever its
  reason) lists it with every backslash and every non-printable or non-ASCII character
  escaped (`unicode_escape`), so it is one printable ASCII line; it is the only place such
  a name appears.
- **Unwritable names are skipped, not fatal.** A file whose name the local filesystem
  cannot hold (a case or Unicode-normalisation clash on macOS, a name over 255 bytes, a
  file/directory clash) is skipped as `unwritable` and the export continues. A symlink
  found inside the destination aborts with `PathNotAllowedError` (something else is
  writing there). Problems with `root` itself are `InvalidRequestError`. The writer creates
  `root` with mode `0700`; `repo_dir` is absolute.
- **Lane note.** A repo whose top level looks like a git dir (`HEAD`, `config`, `objects/`,
  `refs/`) exports into a directory git would recognise as a bare repository; the lane
  must not run git inside a snapshot. Long lines are exported in full, so the Redactor's
  documented gaps (e.g. a prefixed secret glued to a preceding letter) reach minified lines
  that `read` would have replaced by a marker.

- **Layout.** The repo goes to `<root>/<repo>/` (the catalog name; `root` is created if
  missing) with repo-relative paths unchanged. `<root>/<repo>` must not already exist
  (`InvalidRequestError`), so a run never mixes or overwrites snapshots.
- **Same rules as `read`.** Catalog only; tree at the catalog commit (`ref` may be None or
  the full sha of that commit, e.g. a `CodeSlice.commit` from earlier in the run; anything
  else is `InvalidRequestError`); include/exclude globs, deny-list, size cap, binaries,
  symlinks, submodules and unclean paths are left out and listed in `skipped` with a reason.
- **Redaction, line-preserving.** Each file is pre-scrubbed and redacted as a whole exactly
  as for `read` (no line markers; long lines are kept). Placeholders only replace text
  within a line: the written file has exactly the source's lines (split on `\n`; CRLF is
  written as LF; a final newline is kept when the source had one), so `path:Lstart-Lend`
  cited from the snapshot points at the same lines in the real repo. A file that cannot be
  redacted safely is skipped (`redaction_failed`).
- **Files are written safely.** Exclusive create without following symlinks; files
  `0444`, directories `0555` once complete (the repo dir too). Nothing in the repository is
  executed: the tree comes from the snapshot listing and blobs from the backend's batch
  read on the bare mirror (no checkout, no hooks, no smudge/LFS filters, no
  `export-subst`).
- **Caps.** Files are written in sorted path order; when the next file would push the
  written total past `max_total_bytes`, writing stops (`truncated_reason="size"`). An
  overall time budget (`CodeLimits.export_timeout_s`, 600 s) stops it the same way
  (`"time"`). The remaining files are counted in `skipped_total` as `over_total_cap`.
- `GuardedCodeReader` (so `FakeCodeReader` and `LocalGitCodeReader`) implements both
  `CodeReader` and `SnapshotExporter`.
