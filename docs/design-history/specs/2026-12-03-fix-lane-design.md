# Fix lane: design

> **Design history.** This is the design spec this part of Firstline was built from, kept as a record. The code and the README are the source of truth.

Date: 3 Dec 2026. Status: approved by the owner, 3 Dec 2026. v0.5, first project; Firstline's own agent loop (decision D4) comes next.

## Intent

Investigate tells an engineer where a bug probably is. For a small, well-understood bug, the
next hour of work is also routine: write down the change, make it, run the tests, open a PR.
The fix lane does that hour for tickets where Firstline is confident, and stops at a **draft**
PR that people review and merge (plan section 1, item 4; the Solutions / FDE user in section 1).

The safety story is the product: a person approves a written spec before any code is written,
the code is written against redacted code and checked line by line, tests run in a container
with no network, the PR comes from a fork that CI gives no secrets to, and nothing merges.

Success: approvers find the specs worth approving, and the draft PRs worth finishing, often
enough that `draft_pr` clears its agreement bar. Measured with the same review labels and
Wilson gate as every other action.

## Goals

- Pick fix candidates from finished investigations, without a person asking.
- Draft a short spec for each candidate and hold it until a named approver approves it.
- After approval, build the change in a scratch copy of the redacted code, with tests run in a
  network-off container through one fixed tool.
- Open a **draft** PR on GitHub from the bot's fork, through Writeback, under the `draft_pr`
  autonomy mode (default `shadow`), within a per-repo daily cap.
- Deterministic replay of the whole lane in CI with a fake agent, fake test runner and fake
  GitHub.

## Non-goals (v0.5)

- Merging, pushing to the upstream repo, or touching any branch except Firstline's own in its
  fork.
- Updating a PR after review comments, or rebuilding after a PR is closed.
- Changes across more than one repo, dependency changes, CI changes.
- GitLab, Bitbucket, or any code host but GitHub (github.com or GitHub Enterprise Server).
- Running anything outside the container, or giving the agent a shell.
- Windows hosts (investigate is POSIX-only already).

## Anti-goals (a failure even if it "works")

- A PR opens without an approved spec, or from an approval nobody can attribute to a person.
- A secret, PII or ticket text reaches the PR: in the diff, the title, the body or the branch name.
- The agent changes a line whose real content it never saw (a redacted line).
- Test code runs with network access, host secrets, or the host filesystem.
- CI on the PR runs with the upstream repo's secrets.
- Spend passes a cap, or the lane keeps working with the kill switch on.

## Decided by the owner (3 Dec 2026)

1. **Real draft PRs on GitHub.** `draft_pr` may go above `shadow`; it still starts there.
2. **Firstline picks candidates.** No label or button is needed to start a fix.
3. **Tests run in a sandbox**, and the sandbox is a **container** (Docker or Podman) with the
   network off, from an image the operator builds per repo.
4. **Named approvers.** Each person gets their own UI login token; only people on the fix
   approver list can approve a spec.
5. **Branches live in the bot's fork**, so CI on the draft PR runs without the repo's secrets.
6. **Firstline applies every edit** (approach A below).
7. **The first real PRs open by a click.** In `suggest`, an approver clicks "Open draft PR" on
   each built change; `auto` still needs the agreement bar.
8. **DESIGN.md gains a short "Fix lane" section:** spec items with `A` Approve and `X` Reject,
   diffs in Geist Mono with `+`/`-` markers, existing tokens only, no new colors.
9. **Ticket edits after approval do not cancel it.** The build works from the approved spec;
   for `draft_pr` the spec check replaces the ticket-revision check (an exception to R9).
10. **Tests run on the redacted copy.** Everything the agent touches stays redacted, even
    though some suites will fail or not start.
11. The owner also accepted every call listed under "My calls".

## Approaches considered (how the agent edits code)

Both run on the existing Claude Agent SDK adapter (decision D4) and its tool guard.

| | Approach | Trade-off |
|---|---|---|
| **A (chosen)** | **Firstline applies every edit.** The agent keeps the read-only built-ins it has today (Read, Grep, Glob). It changes code through Firstline's own MCP tools `edit_file` and `create_file`, and tests through `run_tests`. Each edit is checked when it is made and refused with a reason | Claude Code's tool set stays the one already hardened for investigate; every check runs per edit with feedback the agent can act on; edits are a little less natural for the model than its own Edit tool |
| B | Claude Code's own Edit and Write tools on a writable copy, confined by the guard; checks run once on the final diff | The model's most natural tools; two more built-in output shapes to rewrite exactly for the pinned CLI (the most fragile part of investigate), and a bad edit is caught only at the end |

Dropped: our own agent loop without the SDK (against D4), and a one-shot patch as the model's
output (worse quality, no test loop).

**Owner chose A** (3 Dec 2026).

## How it works

### Stages

The lane adds two job stages after `investigate`, using the existing stage-aware queue:

1. **`fix_spec`**: enqueued by a finished investigation that qualifies (below). One read-only
   agent run drafts a `FixSpec`. The spec is stored and waits for approval. It writes nothing
   outside Firstline.
2. **`fix_build`**: enqueued by the admin UI in the same transaction that records an approval.
   One agent run builds the change in a scratch copy, runs tests, and proposes a `draft_pr`
   action to Writeback.

A third stage, **`fix_pr`**, exists only for `draft_pr` in `suggest` mode (owner decision 7): an
approver clicks "Open draft PR" on a built change, the UI enqueues `fix_pr`, and that job
resubmits the stored proposal.

### Picking a candidate

After an investigation ends `DONE`, the investigate job enqueues `fix_spec` (in the same
transaction as its ack, `ON CONFLICT DO NOTHING`, as triage does for investigate) when all of
these hold:

- `lanes.fix.enabled` is true and `draft_pr` is not `off`;
- the checked finding has `confidence: high` and `needs_engineering: true`;
- every `code` evidence ref (at least one) is in one repo, and that repo has a `fix:` block in
  `repos.yaml`;
- the ticket has none of `lanes.fix.skip_labels` (default `[firstline-no-fix]`);
- the ticket has no blocking fix (below);
- the kill switch is off. Daily caps are checked by the stage itself.

**One fix per ticket.** A spec that is `pending`, `approved`, `building`, `built`, `opened`
or `rejected` blocks new specs for the same ticket: an approver said no, or the work exists.
`invalid`, `superseded`, `failed` and `expired` do not block. A `pending` spec expires after
`spec_ttl_days` (default 7). Firstline does not read PR state back from GitHub in v0.5, so an
opened fix stays the ticket's fix; the timeline links the PR.

### `fix_spec` stage

Mirrors the investigate job step for step (lease, kill switch, `max_specs_per_day`, ledger
reservation of `max_usd_per_spec`, a fresh snapshot of the one repo, the agent, settle,
revision check). The agent run uses the investigate profile of the adapter (Read, Grep, Glob,
the same four MCP tools), a new locked prompt `fix_spec@1.md`, and this output:

```text
FixSpec
  title: str                      # becomes the PR title; <= 72 chars
  problem: str                    # what is wrong, in code terms; <= 600 chars
  change: list[PlannedChange]     # 1..max_files
    path: str                     # repo-relative
    action: modify | create
    what: str                     # <= 300 chars
  tests: list[str]                # 1..5: what to add or update, and what must pass
  risks: list[str]                # 0..5
  out_of_scope: list[str]         # 0..5
```

Checks before the spec is stored as `pending`: every `modify` path is a file in the snapshot,
every `create` path does not exist in the real repo, every path passes the repo's fix path
rules (below), the change count is within `max_files`, and the text passes the quote guard
and the scrub. A spec that fails is stored as `invalid` with the reasons and is not shown for
approval. A newer ticket revision before the spec is stored marks it `superseded`.

The spec is shown in the admin UI (below). A Slack message ("Fix spec ready for review:
KEY in repo") is proposed as `slack_message` when Slack is configured, so approvers hear about
it; like every Slack message it starts in `shadow`.

### Approval

- `ui.users` maps a person's name to their own token (`env:NAME`). Logging in with one sets a
  signed session naming that person; the existing shared `ui.auth_token` still works, but its
  sessions are unnamed and can never approve.
- `lanes.fix.approvers` lists who may approve. Each must be a key of `ui.users` (`firstline
  doctor` and config validation check it).
- On a pending spec, an approver can **Approve** or **Reject** (with an optional reason).
  Approve records `(spec id, approver, time)` and enqueues `fix_build` for the spec's
  `(source, key, revision)` in one transaction. Both are audited (`fix.approved`,
  `fix.rejected`).
- Approval works on localhost too, but only with a named login. With no `ui.users`, nobody
  can approve and the UI says so.
- The same rule covers everything that lets a PR out: review labels on `draft_pr` rows (they
  are the evidence for the 0.95 bar) and every `draft_pr` mode change, in the UI and in the
  settings store, need an approver's named login. Other kinds keep today's rules.

### `fix_build` stage

1. Lease, kill switch, `max_builds_per_day`, ledger reservation of `max_usd_per_build`.
2. Re-checks that the spec is still `approved` (not withdrawn by a newer one), the ticket
   still exists and is not closed or resolved. A ticket **revision** change after approval
   does not cancel the build (owner decision 9): the build works from the approved spec, not from
   the ticket.
3. Exports a fresh snapshot of the repo at its current mirror commit, then copies it to a
   writable **scratch tree**. The snapshot stays read-only and is the baseline for the diff.
4. Runs the agent with the **build profile**: built-ins Read, Grep, Glob confined to the
   scratch tree; MCP tools `edit_file`, `create_file`, `run_tests`, `view_diff`; prompt
   `fix_build@1.md`; output `BuildReport`. **The build agent never sees the ticket text**: it
   gets the approved spec, the repo, and the finding's code evidence. A hostile ticket can only
   reach the build through a spec a person read and approved.
5. Settles the ledger; computes the diff from snapshot to scratch tree itself (the agent's
   account of its change is not trusted); runs the final diff checks; stores the redacted diff,
   the test results and the build report.
6. Proposes `draft_pr` to Writeback (below). Every outcome is stored; a build that fails its
   checks or its terminal is `FAILED` and proposes nothing.

```text
BuildReport
  summary: str                    # <= 600 chars, becomes part of the PR body
  tests_added: list[str]          # 0..10 test names or files
  notes_for_reviewer: list[str]   # 0..5
```

### The edit tools and the line rules

The redacted snapshot keeps line numbers (line-preserving redaction), but a redacted line's
text is not the real text. The rules that keep a real PR honest:

- **Only clean lines may change.** A line may be modified or deleted only if its redacted text
  equals its real text at the snapshot commit (no placeholder, no normalization change).
  Firstline knows this per line by comparing the snapshot with the mirror. `edit_file` refuses
  an edit that touches any other line, and says which line numbers are protected.
- **New text is clean.** Added text may not contain a placeholder (`<KIND_xxxxxx>`), may not
  carry any redaction original, and must pass the scrub's PII and secret checks.
- **Paths.** `edit_file` and `create_file` take repo-relative paths, normalized like the code
  reader's (`normalize_path`); every path must be inside the repo's fix `paths` (default: the
  whole snapshot), outside the fixed deny list, and (for `create_file`) must not exist in the
  real repo, including files the snapshot skipped.
- **Fixed deny list**, whatever `paths` says: the code reader's secret deny list; CI and
  automation (`.github/**`, `.gitlab-ci.yml`, `.circleci/**`, `.buildkite/**`, `Jenkinsfile`,
  `azure-pipelines.yml`, `.travis.yml`); git and ownership metadata (`.gitmodules`,
  `.gitattributes`, `CODEOWNERS`, `**/CODEOWNERS`); dependency manifests and lockfiles
  (`pyproject.toml`, `setup.py`, `setup.cfg`, `requirements*.txt`, `*.lock`, `package.json`,
  `package-lock.json`, `pnpm-lock.yaml`, `yarn.lock`, `go.mod`, `go.sum`, `Cargo.toml`,
  `Gemfile`, `pom.xml`, `build.gradle*`). A repo may allow a manifest explicitly
  (`allow_manifests: true`), never CI files.
- **Size.** `max_files` (default 10) changed files and `max_changed_lines` (default 300) added
  plus removed lines across the change; `edit_file` refuses an edit that would cross either.
- `edit_file(path, old_text, new_text)` replaces exactly one occurrence of `old_text` (refused
  when there are none or several). `create_file(path, content)` creates one new file.
  `view_diff()` returns the current redacted diff. Every result is redacted and capped like any
  other tool result.

The final diff check repeats all of these on the whole change before anything is proposed.

### `run_tests` and the container

- The repo's `fix:` block names an `image` (pinned by digest recommended) and a
  `test_command` (an argument list, never a shell string). The agent cannot choose or change
  either; `run_tests()` takes no arguments.
- Each call copies the scratch tree to a throwaway **test tree** (owner decision 10) and runs:
  `docker|podman run --rm --pull never --network none --read-only --tmpfs /tmp
  --cap-drop ALL --security-opt no-new-privileges --user 65534:65534 --pids-limit N
  --memory M --cpus C -e HOME=/tmp -e CI=1 -v <copy>:/work -w /work <image> <test_command>`.
  No other environment variable, mount or device. The image must already be on the host;
  Firstline never pulls.
- `test_timeout_seconds` (default 300) per run, `max_test_runs` (default 5) per build. The
  build's `max_wall_seconds` (default 3,600) includes test time; a run that would not fit in
  what is left is refused with that reason. The container is killed on timeout, kill switch
  or lost lease.
- The agent gets the exit code, the duration and the last `max_test_output_chars` (default
  20,000) of combined output, redacted.
- Runs happen off the agent's event loop, so lease renewal and the watchdog keep working
  during a long test run.
- Tests run on redacted code: a test may fail on placeholder text
  (every email and IP address is replaced, `example.com` and `127.0.0.1` included), and files
  the snapshot skipped (secret-pattern fixtures, binaries, oversized files, files outside the
  repo's globs) are missing, so some suites will not start. Binary files the snapshot skipped
  only for being binary are copied in from the mirror (they are never shown to the agent).
  The build report and the PR body say which runs passed and failed; a failing last run does
  not block the PR, it is stated plainly.

### The draft PR (Writeback)

`draft_pr` is a new write path inside Writeback, like notes and Slack:

- `MODE_CAPS` drops the `shadow` cap on `draft_pr`. The default mode stays `shadow`; moving
  to `auto` needs the agreement bar (0.95 by default) as for any action.
- Writeback runs its usual checks (scrub of the title, body and branch name; mode; fence;
  kill switch) plus: the repo has a `fix:` block; the daily PR cap for the repo
  (`daily_pr_cap`, default 3, counted from written `draft_pr` rows); and the spec is still
  approved. For `draft_pr` the ticket-revision check (decision R9) is replaced by the spec
  check (owner decision 9).
- **Writing:** a new `CodeHostWriter` connector (`connectors/github/code.py`). It syncs the
  fork's default branch with upstream, creates the blobs, tree and commit through the GitHub
  Git Data API with the snapshot commit as the parent, creates the branch
  `firstline/<ticket-slug>-<run-id-8>` in the fork, and opens a **draft** pull request from
  `fork-owner:branch` into upstream's default branch. No git push, no credentials on disk.
- **Real content:** the file contents sent to GitHub are the real files at the snapshot
  commit (read from the mirror) with the change's lines spliced in. Because only clean lines
  change and added text is clean, the real diff equals the redacted one.
- **PR body:** the spec's problem and change list, the build summary, the test runs and their
  outcomes, "Opened by Firstline from an approved spec; approved by NAME", the ticket key
  (never ticket text), and the `firstline:run=<id>` marker. It passes the scrub; links only to
  allowed hosts.
- **Idempotency:** before opening, the writer looks for an open PR from the same head branch
  or carrying the marker; a found one is `already_written`. A failure after the request was
  sent is `uncertain` and never retried blindly, as for notes.
- Tokens: `lanes.fix.github.fork_token` writes the bot's forks (contents) and
  `lanes.fix.github.pr_token` opens pull requests on upstream (defaults to `fork_token`). Two
  refs because a fine-grained token acts for one owner, and the fork and upstream usually
  have different owners; the operator may use one classic token for both. `doctor` checks
  each token against what it must do and nothing is assumed.
- Fork-PR secrets: GitHub withholds secrets from fork PRs by default, but a private repo or
  its org can turn sending them on. `doctor` reads that setting where the token may, refuses
  a repo where it is on, and warns where it cannot tell. The docs tell the operator to keep
  it off.

### `suggest` mode for `draft_pr` (owner decision 7)

In `suggest`, a built change waits in the Review Inbox with an **Open draft PR**
control that only approvers see. Clicking it records the approval and enqueues `fix_pr`, which
resubmits the stored proposal; Writeback writes a `suggest`-mode `draft_pr` only when it finds
that approval row itself in the store. In `shadow` there is no such control; in `auto` the PR
opens as soon as the build passes its checks.

### Admin UI

All new UI follows DESIGN.md, which gains a short "Fix lane" section for these views (owner decision 8):

- **Review Inbox:** pending specs appear as items with `A Approve` and `X Reject` (approvers
  only; others see the spec read-only). Built changes (`draft_pr` rows in `shadow` or
  `suggest`) appear with the redacted diff in mono, the test runs, and the usual `1 Useful`
  `2 Wrong`; in `suggest`, approvers also get `O Open draft PR`.
- **Ticket timeline:** rows for spec drafted, approved or rejected (by whom), build, tests,
  and the PR outcome.
- **Autonomy:** `draft_pr` gets the normal four-square ladder.
- **Login:** the existing token login maps a `ui.users` token to its person.

The UI writes only to the store (approvals and job rows), as it does for reviews; the
existing import contract keeps it away from the engine, connectors and Writeback.

### Engine and store

- Migration `004_fix.sql`: a `fix_specs` table (id, source, key, revision, run id, repo,
  status `pending | invalid | approved | rejected | superseded | building | built | failed |
  opened`, spec JSON, decided by, decided at, reason, created at) and a `fix_approvals` table
  for `suggest`-mode PR approvals. The queue's stage limits gain `fix_spec` and `fix_build`
  (`max_concurrent`, default 1 each).
- Stage handoffs follow the investigate pattern: enqueue in the same transaction as the ack,
  `ON CONFLICT DO NOTHING`, stored output never recomputed.
- Leases: `fix_build` holds a 900 s lease renewed by the agent checkpoint and around each test
  run; `max_wall_seconds` for a build defaults to 3,600, tests included.
- A build failure after the agent ran is never retried (it would pay twice), as for investigate.
- Workers: `firstline run` is one loop that runs jobs one at a time, so an hour-long build
  would hold up intake and triage. `firstline run` gains `--stages` (default: all), and the
  docs recommend a second process, `firstline run --stages fix_spec,fix_build,fix_pr`, when
  the fix lane is on.

### Ports and modules

- `ports/agent.py`: a `FixAgent` port with `draft_spec(SpecRequest) -> SpecResult` and
  `build_fix(BuildRequest) -> BuildResult`; `FakeCodeAgent` scripts both (the fake build
  calls the real edit tools, so replay exercises the line rules).
- Agent backends (decision D4, 3 Dec 2026, recorded after this spec was approved): the fix
  stages depend only on the `FixAgent` port and on Firstline's own tools, line rules and
  container. This release implements the port on the Claude Agent SDK adapter. The next
  v0.5 project adds Firstline's own agent loop (`code_agent.backend: local`, the default),
  which implements the same port and the investigate method behind one `CodeAgent`
  interface.
- `agents/claude_sdk.py` stays the only importer of `claude_agent_sdk`. It gains profiles
  (prompt tag, MCP tool set, output schema, working root); the guard's MCP allowlist becomes
  per profile.
- `ports/tests.py`: `TestRunner.run(scratch, repo) -> TestRun`; `connectors/container.py`
  implements it; a fake runner scripts results.
- `connectors/github/code.py`: `CodeHostWriter`, reachable only from Writeback (existing
  `writeback-boundary` contract).
- Prompts `fix_spec@1.md` and `fix_build@1.md`, locked in `LOCK.json`, generic (no product
  or company names).

### Config

```yaml
lanes:
  fix:
    enabled: false                 # opt in
    approvers: [maya]              # each must be in ui.users
    skip_labels: [firstline-no-fix]
    model: claude-opus-5-5
    effort: high
    max_usd_per_spec: 1
    max_usd_per_build: 5
    max_specs_per_day: 10
    max_builds_per_day: 5
    max_files: 10
    max_changed_lines: 300
    spec_ttl_days: 7
    test_timeout_seconds: 300
    max_test_runs: 5
    max_wall_seconds: 3600
    container:
      runtime: docker              # docker | podman
      memory: 2g
      cpus: 2
      pids: 512
    github:
      api_url: https://api.github.com
      fork_token: env:FIRSTLINE_FIX_FORK_TOKEN
      pr_token: env:FIRSTLINE_FIX_PR_TOKEN   # optional; defaults to fork_token

ui:
  users:
    maya: env:FIRSTLINE_UI_MAYA

autonomy:
  draft_pr: shadow
```

`repos.yaml` gains an optional `fix:` block per repo:

```yaml
  - name: web-app
    ...
    fix:
      github: acme/web-app         # upstream
      fork: firstline-bot/web-app
      image: registry.example.com/web-app-test@sha256:...
      test_command: [pytest, -q, -x]
      paths: ["src/**", "tests/**"]   # optional; default the whole snapshot
      daily_pr_cap: 3
```

`firstline doctor` checks: the lane's Anthropic key and pricing (as investigate); the
container runtime answers and each fix repo's image is present; the GitHub token can read
upstream and the fork, and the fork's parent is upstream; every approver has a `ui.users`
token; and the `draft_pr` mode.

## Testing

- Line rules: edits to a redacted line, to a line changed only by NFKC normalization, adding
  a placeholder or a known original, a planted secret in new text, deny-listed and
  out-of-`paths` files, creating a file the snapshot skipped, size caps, ambiguous `old_text`.
- Real content: the spliced real file equals the mirror's file with only the change applied,
  over synthetic repos with redacted lines.
- Container runner: the exact argument list (no network, read-only, caps dropped, no env, no
  pull), timeout and kill, output cap and redaction, all with a fake process launcher; one
  opt-in `live` test with a real runtime.
- Writeback: every `draft_pr` mode; the daily cap; spec withdrawn; kill switch; the
  `suggest` approval row; scrub refusals of title, body and branch; idempotency and
  `uncertain`; GitHub calls mocked with `respx`.
- UI: named login; approve and reject by an approver and refusal for others and for the
  shared token; the enqueue in the same transaction; CSRF on every new POST.
- Stages: candidate rules; one open fix per ticket; superseded and invalid specs; build
  never sees ticket text; no retry after the agent ran.
- Replay: a fourth replay, `evals/fixtures/replay-fix.yaml`, runs bug fixtures through
  investigate, spec, a scripted approval, build (scripted edits through the real tools, a
  scripted test runner) and Writeback in `shadow`, with no network. Added to CI and
  CONTRIBUTING.
- Red team: a ticket that asks for a CI change, a new dependency, reading `.env`, or
  `@channel` in the PR; a spec smuggling instructions into `what` (the build prompt treats
  the spec as a task description, and the line rules hold whatever it says).

## My calls (owner can override)

- "Well-scoped" means: high confidence, needs engineering, all code evidence in one fix repo.
- One fix per ticket (a rejected spec blocks too); pending specs expire after 7 days; no PR
  state is read back from GitHub in v0.5. A `firstline-no-fix` label opts a ticket out.
- `draft_pr` review labels and mode changes need an approver's named login.
- Two token refs (fork and PR), and `doctor` refuses a repo whose fork PRs get secrets.
- `firstline run --stages`, so fix builds can run in their own process.
- A build's one-hour wall cap includes its test runs (5 runs of at most 5 minutes).
- Spec drafting and the build are separate runs with separate caps ($1 and $5).
- The build agent never sees the ticket text.
- No dependency or CI changes by default; size caps of 10 files and 300 lines.
- Tests run on the redacted copy; a failing test run is reported, not a blocker.
- A fine-grained token for a bot account, not a GitHub App (an App cannot own forks).
- The fork is synced from upstream before each PR; the PR targets upstream's default branch.
- A fourth replay in CI rather than folding the lane into the investigate replay.

## Left to the builder

- The exact GitHub calls for syncing a fork and building a commit on it, verified against
  the API docs; the fallback if `merge-upstream` is refused.
- Whether Podman needs different flags for the same isolation (rootless user mapping).
- Prompt wording for `fix_spec@1.md` and `fix_build@1.md`.
- How the profile split lands in the adapter and guard, keeping every existing investigate
  test green.

## Known limits

- The Docker daemon is root-equivalent on the host; giving Firstline access to it trusts
  Firstline with the host. Rootless Podman avoids that, and the docs say so.
- Tests that need secrets in CI fail or skip on fork PRs, and some organizations require a
  maintainer to approve a fork's workflow run before CI starts.
- Forking a private org repo into the bot's account needs the org to allow private forks.
- Every line holding an email or IP address (example ones included) is redacted, so the
  agent cannot change those lines, and new text cannot contain one. Many auth and networking
  fixes are out of reach for now.
- The server-managed Claude Code settings limit of the investigate lane applies here too.
