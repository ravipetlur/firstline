# Firstline

[![CI](https://github.com/ravipetlur/firstline/actions/workflows/ci.yml/badge.svg)](https://github.com/ravipetlur/firstline/actions/workflows/ci.yml)
[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)
![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue.svg)
![Status: alpha](https://img.shields.io/badge/status-alpha-orange.svg)

**Firstline is a self-hosted, open-source support engineer agent.** It sits behind your
support queue and does the first hour of engineering work on every ticket: it routes and
prioritizes the ticket, writes an internal note for the support agent, and for bugs reads
your code and logs (read-only) to write up the likely cause. For bugs it is confident about,
it can also draft a fix, and open a draft PR once a named person approves. Everything it does
starts in **shadow mode**: computed, shown to you for review, and written nowhere.

![Review Inbox: an investigation note with code evidence, in shadow mode](docs/images/review-inbox.png)

> **Status: alpha.** Phase 0 (foundations), Phase 1 (investigate) and the v0.5 fix lane are
> built and tested end to end against synthetic tickets, with 3,100+ tests. Firstline has not
> yet been run against a live Jira, Slack or GitHub workspace, and it is not on PyPI yet. Try
> it on the bundled fixtures first, and expect rough edges on real queues.

## What it does

| Lane | What you get | Status |
| --- | --- | --- |
| **Triage** | Route, priority, labels, duplicates and similar past tickets | Built |
| **Assist** | An internal note for the support agent: findings and next steps | Built |
| **Investigate** | A read-only agent reads redacted code snapshots and runs your named log queries, then writes up the likely cause with cited evidence | Built (opt-in) |
| **Notify** | A Slack message to the right channel | Built |
| **Fix** | A fix spec a named person approves, then a **draft** PR from the bot's fork, with tests run in a container with no network | Built (opt-in) |

## Safe by default

Firstline is built around a safety model that is not watered down for convenience:

- **Shadow first.** Every action starts in `shadow` (computed and stored, nothing written) on
  the ladder `off → shadow → suggest → auto`. An action can reach `auto` only after reviewers
  agree with it often enough, and only when you flip the switch; Firstline never promotes
  itself.
- **One writer.** A single Writeback module does every write. The writes are internal notes,
  Slack messages and draft PRs from the bot's fork. Customer-facing replies are out of scope.
- **Draft PRs only.** The bot never merges. A draft PR opens from the bot's own fork, and only
  for a fix spec that a named approver approved.
- **Read-only data.** Logs and data are reached only through named queries you define.
- **Redaction.** Ticket text, code and logs are redacted before every model call and
  scrubbed after it.
- **Spend caps and a kill switch.** Per-run, daily and monthly budgets, and one switch that
  stops every write and every investigation.

## Try it in two minutes

Needs [uv](https://docs.astral.sh/uv/), Python 3.12+ and git. No API keys or network access
to any vendor: the replay uses a scripted model over synthetic tickets.

```sh
git clone https://github.com/ravipetlur/firstline.git
cd firstline
uv sync --all-packages --all-extras
uv run firstline replay evals/fixtures/tickets \
    --config firstline.example.yaml \
    --script evals/fixtures/fake_responses.yaml
```

`replay` runs every fixture ticket through intake, triage, assist and Writeback with a
temporary database, prints one row per ticket and exits 1 if any route differs from the
fixture's expectation. Every action is `shadow`, so nothing is written anywhere.

To see the investigate lane too, and browse the results in the admin UI:

```sh
uv run firstline replay evals/fixtures/tickets \
    --config evals/fixtures/replay-investigate.yaml \
    --script evals/fixtures/fake_responses.yaml --db demo.db
uv run firstline ui --config evals/fixtures/replay-investigate.yaml --db demo.db
```

Then open <http://127.0.0.1:8765>.

## Admin UI

A keyboard-first review tool for what Firstline proposed. Your reviews are the evidence that
lets an action move up the autonomy ladder.

| Ticket timeline | Autonomy |
| --- | --- |
| ![A ticket's timeline: received, redacted, triaged, investigated, each action in shadow](docs/images/ticket-timeline.png) | ![The autonomy ladder for each action, with review evidence and the kill switch](docs/images/autonomy.png) |

- **Review Inbox:** proposals oldest first. `J`/`K` move, `1` marks useful, `2` marks wrong,
  `E` adds a reason, `S` skips.
- **Tickets, Autonomy, Metrics, Spend:** there is no sidebar. Press `Ctrl K` (`⌘K` on a Mac)
  for the command bar, or `G` then a letter: `G I` inbox, `G T` tickets, `G A` autonomy,
  `G M` metrics, `G S` spend.
- **Kill switch:** always at the bottom right. Click it, or hold `Shift+Esc`.

`firstline ui` serves on `127.0.0.1:8765` and reads your config's `store_path` by default.
To bind any other host, set `ui.auth_token: env:NAME`; without it the command refuses to
start. To give each person their own login (needed to approve fix specs), see `ui.users`
under [Fix lane](#fix-lane). Token mode should sit behind TLS, because the session cookie is
marked Secure only when the request arrives over HTTPS.

## How it works

```mermaid
flowchart LR
    S["Ticket sources<br/>Jira · GitHub Issues"] -->|poll| I["Intake<br/>normalize + redact"]
    I --> Q[("SQLite<br/>queue + ledger")]
    Q --> T[Triage]
    T --> A[Assist]
    T -->|bugs, opt-in| V["Investigate<br/>code + logs, read-only"]
    V -->|opt-in| F["Fix<br/>spec, approval, build, draft PR"]
    A --> W{"Writeback<br/>autonomy · kill switch"}
    V --> W
    F --> W
    W -->|internal note| S
    W -->|message| N[Slack]
    W -->|draft PR| G[GitHub]
    W -.->|shadow| U["Admin UI<br/>review"]
```

A poller reads new and changed tickets, redacts them and queues one job per ticket revision
in SQLite. Triage runs one structured model call (with a rules-only fallback); assist and
investigate build on its result. Every proposed write goes to Writeback, which checks the
action's autonomy mode, the kill switch and whether the ticket changed since, then writes or
records it as shadow. Every model call reserves its estimated cost against the budget first
and settles it after.

## Connectors

| Kind | Supported |
| --- | --- |
| Ticket sources | Jira Cloud (Jira Service Management internal notes, or plain Jira with restricted visibility), GitHub Issues (read-only; results go to Slack) |
| Notifications | Slack |
| Models | Anthropic Claude (default), OpenAI and OpenAI-compatible servers (`base_url`), Google Gemini |
| Logs | Grafana Loki, Datadog, Elasticsearch, through named queries |
| Code | Local read-only git mirrors (`firstline code sync`); GitHub forks and draft PRs for the fix lane |

Connectors are plain modules behind small interfaces, so new ones are good first
contributions; see [CONTRIBUTING.md](CONTRIBUTING.md).

## Run it on your queue

Firstline isn't on PyPI yet, so install from a clone, either with uv as above or with pip:

```sh
pip install './packages/firstline[anthropic,ui]'   # add openai or gemini (or claude-sdk) as needed
```

Then:

```sh
firstline init                          # writes firstline.yaml and an example context pack (never overwrites)
firstline doctor --config firstline.yaml          # checks config, database, autonomy, model, pricing and sources
firstline run --config firstline.yaml --once      # poll once and work the queue; drop --once to keep running
```

- **Config:** [firstline.example.yaml](firstline.example.yaml) documents every setting.
  Secrets are referenced as `env:NAME`, never written in the file. Relative paths are
  resolved from the config file's folder.
- **Context pack:** a folder of routing rules, teams, a glossary and KB articles that
  triage and assist draw on. `firstline init` writes an example one.
- **Environment:** the secrets your config references (for the example: `ANTHROPIC_API_KEY`,
  `JIRA_TOKEN`, `SLACK_TOKEN`), plus `FIRSTLINE_REDACTION_KEY` for redaction placeholders
  that stay stable across runs.
- **First poll:** with no stored cursor, `run` looks back only `initial_lookback_hours`
  (default 24). Older tickets are a job for the offline `replay`, never the live poller.

Operator controls (both act on the config's database):

- `firstline kill on|off --config firstline.yaml` turns the kill switch on or off. Writeback
  reads it before every write, and it stops the investigate lane at its next check. The
  change is audited. `safety.kill_switch: true` in the config does the same, whatever the
  database says.
- `firstline requeue-dead --config firstline.yaml` returns every dead-lettered job to the
  queue with a fresh attempt budget.

## Investigate lane

Optional and off by default, because it costs real money per ticket. After triage routes a
ticket to one of `lanes.investigate.on_routes` (default `bug`), a read-only agent reads
redacted snapshots of your code, runs your named log queries and writes up the likely cause as
an internal note, with a Slack message when it thinks engineering is needed. Both start in
`shadow`. The agent runs on Claude, OpenAI or Gemini with Firstline's own agent loop (see
[Agent backends](#agent-backends)), or on the
[Claude Agent SDK](https://github.com/anthropics/claude-agent-sdk-python).

To turn it on:

1. Install the extra for your provider (`anthropic`, `openai` or `gemini`). The clone's
   `uv sync --all-packages --all-extras` already includes them all. The `claude-sdk` extra is
   needed only for `code_agent.backend: claude_sdk`.
2. List your repos in the context pack's `repos.yaml`, then mirror them read-only with
   `firstline code sync --config firstline.yaml`. Without `repos.yaml` it investigates with
   logs only.
3. Set `lanes.investigate.enabled: true` and run `firstline doctor --config firstline.yaml`.
   Doctor checks the key, pricing, the provider extra, the repo catalog and a free self-test
   of the agent's guards. With `claude_sdk` it checks the SDK instead and runs a canary of the
   real Claude Code CLI against a local stand-in for the API (no spend).

Cost: each run reserves `max_usd_per_run` (default $2) as its own cap, and the day and month
caps still apply. At most `max_per_day` runs (default 50) start each day, one at a time. A
run that provably never reached the model is not charged.

Requirements and limits:

- POSIX hosts only (Linux, macOS).
- With the default `local` backend it needs the API key of `code_agent.provider` (by default
  `llm.provider`), and nothing from Anthropic unless that is the provider.
- With `claude_sdk` it needs an Anthropic API key and the Claude Code CLI, even when
  `llm.provider` is another one: `llm.api_key` (with provider `anthropic`),
  `ANTHROPIC_API_KEY`, or its own key via `lanes.investigate.api_key`.
- With `claude_sdk`, the key's organization must not use server-managed Claude Code settings:
  they would apply to investigate runs and cannot be reliably detected. Local managed settings
  on the host make every run refuse to start (doctor reports them).
- GitHub issues get no investigation note (their comments are public), so they are
  investigated only when Slack is configured and `slack_when` is not `never`.

## Fix lane

Optional and off by default. When an investigation is confident a bug can be fixed in a few
files, Firstline picks it up. No label or button is needed. It goes in three steps:

1. **Spec.** A read-only agent writes a short fix spec: what to change, in which files, and
   which tests to add. It shows up in the Review Inbox.
2. **Approval.** A named approver approves the spec in the admin UI (`A`), or rejects it
   (`X`). Nobody else can. Editing the ticket afterwards does not cancel an approved spec;
   withdrawing it (`W`) does, and frees the ticket.
3. **Build and PR.** An agent makes the change in a copy of the redacted code and runs the
   tests in a container with the network off. If the tests pass, the change is pushed to a
   branch in the bot's fork and a **draft** PR opens against your repo. Firstline never
   merges, and CI on the PR runs without your repo's secrets.

`lanes.fix` is built on investigate, so enable that first. Then:

1. **Make a bot account and fork each repo into it.** Create two fine-grained tokens, and
   set them as `lanes.fix.github.fork_token` and `lanes.fix.github.pr_token`. The fork
   token pushes branches to the fork. The PR token opens the draft PR on your repo. If you
   leave `pr_token` out, the fork token does both.
2. **Add a `fix:` block to each repo in `repos.yaml`:**

   ```yaml
   repos:
     - name: shop
       url: https://github.com/acme.example/shop.git
       fix:
         github: acme.example/shop         # where the draft PR opens
         fork: firstline-bot/shop          # where branches are pushed
         image: acme.example/shop-test:1   # you build this image
         test_command: [pytest, -q]
         paths: ["src/**", "tests/**"]     # optional: where edits are allowed
         daily_pr_cap: 3                   # optional
   ```

   The image holds the repo's dependencies, because the container has no network. Firstline
   does not build it. A change to a dependency manifest is refused unless you set
   `allow_manifests: true`.
3. **Name your approvers.** Give each person a login token under `ui.users`, then list the
   same names in `lanes.fix.approvers`. Each person signs in at `/login` with their own
   token, and their approvals are audited under their name. The shared `ui.auth_token` can
   review but can never approve. This works on `127.0.0.1` too: with `ui.users` set, a
   "Sign in" link appears even without an `auth_token`.
4. **Pick a container runtime.** `lanes.fix.container.runtime` is `docker` (the default) or
   `podman`. Access to the Docker daemon is root-equivalent on the host, so giving Firstline
   that access trusts it with the machine. Rootless Podman avoids that, and is the better
   choice where you can use it.
5. **Check the agent key.** Under the default `local` backend it is the `code_agent` key
   (see [Agent backends](#agent-backends)). With `claude_sdk` it is `lanes.fix.api_key`,
   else `llm.api_key` when the provider is `anthropic`, else `ANTHROPIC_API_KEY`; it does not
   fall back to `lanes.investigate.api_key`, and `firstline doctor` warns if that is the only
   key it finds.
6. Set `lanes.fix.enabled: true` and run `firstline doctor --config firstline.yaml`.

`draft_pr` starts in `shadow`: the spec and the built change are stored and shown, and no PR
opens. In `suggest`, an approver clicks "Open draft PR" on each built change. `auto` still
needs reviewers to agree with it often enough (the bar is `promotion.bars.draft_pr`), however
it was set: while the bar does not clear, `auto` acts as `suggest`, and `firstline doctor`
reports a `draft_pr: auto` below the bar as an error. Each built change counts once toward the
bar, however many times it was proposed.

**Two processes.** Builds take minutes, so run the fix lane in its own process, next to the
main loop:

```sh
firstline run --config firstline.yaml --stages triage,investigate
firstline run --config firstline.yaml --stages fix_spec,fix_build,fix_pr
```

A process without `--stages` works every stage, which is the default. If you turn the lane
off, `fix_build` and `fix_pr` jobs wait in the queue and run when you turn it back on.
Jobs for tickets that have since closed are skipped.

Cost and size caps, all under `lanes.fix`: `max_usd_per_spec` ($1) and `max_usd_per_build`
($5), `max_specs_per_day` (10) and `max_builds_per_day` (5), `max_files` (10) and
`max_changed_lines` (300), a per-repo `daily_pr_cap` (3), and limits on test runs, turns,
tool calls and wall time. Specs expire after `spec_ttl_days` (7). Tickets carrying a label
in `skip_labels` (default `firstline-no-fix`) are never picked.

Known limits:

- Tests run on the redacted copy of the code, so some suites will fail or not start.
- Every line holding an email or IP address (example ones included) is redacted, so the agent
  cannot change those lines, and new text cannot contain one. Many auth and networking fixes
  are out of reach for now.
- Tests the agent writes can read the real binary files copied into the test tree and print
  them into test output. Before that output reaches the model or is stored, Firstline replaces
  runs shaped like a byte dump (hex, base64 that looks random, lists of byte values, raw
  unreadable bytes) with `[withheld: byte dump]`, and the model's answer ends with a note of
  how many were held back. UUIDs, a lone hash, paths, URLs and test names pass. A dump in a
  disguised form (a custom encoding, odd separators, hex glued to a word, scattered short
  pieces), a fragment of 32 bytes or less, digits-only hex at under 8 bytes per line, and
  signed byte lists (as some JVM tools print) can still reach the model. Plain text stored
  inside a binary prints as text and is redacted like any other text. Consecutive lines of bare
  hashes, repeated dashed hex words, and a long hash right after a word with an invisible
  formatting character in it, are held back by mistake. To be safe, keep binary
  files out of repos you enable, or leave them out of the catalog with the repo's `include` and
  `exclude` in `repos.yaml`.
- Docker: a `proxies` entry in the Docker client config is refused, because it would put
  environment variables into the container. Podman's `containers.conf` settings for `env`,
  `volumes` and `devices`, and the Docker daemon's own logging, are outside Firstline's
  control.
- Tests that need secrets in CI fail or skip on fork PRs, and some organizations make a
  maintainer approve a fork's workflow run before CI starts. Forking a private org repo needs
  the org to allow private forks.
- One fix per ticket. A spec blocks new specs for its ticket while it waits for an approver,
  is approved, building or built, has its draft PR open, or was rejected. Nothing stays
  blocked for good: a pending spec, and a built change nobody opens (in `shadow`, or waiting
  for a click in `suggest`), expire after `spec_ttl_days`; a build job that dies fails its
  spec; and an approver can withdraw any blocking spec but an opened one (`W`, in the Review
  Inbox or on the ticket's timeline).
- Anything that has to wait (the kill switch, a spend cap or daily limit, a missing GitHub
  token or a token GitHub refuses, a source or mirror outage) is retried later, and a wait
  costs nothing toward the daily limits. It never gives up on its own.
- With `claude_sdk`, the server-managed Claude Code settings limit from the investigate lane
  applies here too.

## Agent backends

The investigate lane and the fix lane run on one agent backend, set by `code_agent.backend`:

- **`local`** (the default): Firstline's own agent loop. It works on Claude, OpenAI or Gemini
  and needs only that provider's extra and key. Every tool call goes through the same guards
  as the other backend: tool allowlists, path confinement, redaction of every result and the
  spend and kill-switch checks. Firstline applies every edit itself.
- **`claude_sdk`**: the Claude Agent SDK, which runs the Claude Code CLI. It needs the
  `claude-sdk` extra and an Anthropic key per lane (`lanes.*.api_key`).

```yaml
code_agent:
  backend: local          # local (default) | claude_sdk
  provider: openai        # anthropic | openai | gemini; default: llm.provider
  api_key: env:OPENAI_API_KEY
  base_url: https://llm.example.com/v1   # openai only: an OpenAI-compatible server
```

With `local`:

- `provider` defaults to `llm.provider`. When it is not `anthropic`, set the `model` of each
  enabled agent lane, because the defaults are Claude models.
- `api_key` and `base_url` come from the `llm` block as a pair, and only when you set
  neither here and the provider is the same. Set only `api_key` while `llm.base_url` is set
  for the same provider, and the config is refused ("needs code_agent.base_url too"). Set only
  `base_url` and it is refused unless it equals `llm.base_url` ("needs code_agent.api_key
  too"). A different provider uses its own environment variable (`ANTHROPIC_API_KEY`,
  `OPENAI_API_KEY` or `GEMINI_API_KEY`) and no base URL. Firstline cannot tell which vendor a
  key belongs to, so the key must be one for `code_agent.provider`.
- `lanes.*.api_key` is refused, with a hint to move it to `code_agent.api_key`. If
  `llm.provider` is not `anthropic` and you want to keep Claude for the agents, also set
  `code_agent.provider: anthropic`.

With `claude_sdk`, setting `code_agent.provider`, `api_key` or `base_url` is an error, and the
per-lane keys apply.

If the agent's provider is down before anything was billed, the investigate, spec and build
jobs wait 5 minutes and try again. A wait costs no attempt and does not count toward
`max_per_day`. The loop prices every call under the lane's model, so each model needs an entry
in `llm.pricing`. An Anthropic refusal fallback is priced under the fallback model's own id,
which needs a price too, or the run ends "unpriced".

On OpenAI, every call (triage, assist and the agent loop) sends `store: false`, so the vendor
does not keep the conversation. On an OpenAI-compatible server, Firstline drops a field only
when a 400 plainly rejects that exact parameter, and logs a warning when that field is `store`.

`firstline doctor` checks the backend you chose. With `local` it checks the key, the provider
extra and a price for each lane model. It runs a free self-test that plants a secret and
confirms it never reaches the model and that path escapes are denied, and it looks up each
lane model (skipped with `--offline`). `firstline doctor --live` also makes one small paid
tool call per distinct model and reports its tokens and cost; those calls are not recorded in
the spend ledger. It skips a model the lookup says is not available. If the provider reports
no usage for the call, doctor warns: the loop then charges each call at its worst case.
`--live` probes the `local` backend only (with `claude_sdk` it is skipped) and cannot be
combined with `--offline`.

Known limits of the local backend:

- The prompts were written and tested with Claude. How well OpenAI and Gemini follow them is
  not measured yet.
- OpenAI-compatible servers differ in tool-calling support. `doctor --live` is the check.
- A model call abandoned at the kill switch or the wall clock still finishes and is billed
  by the vendor. Firstline charges its own estimate.
- A refusal fallback to a model with no price ends the run. A pricier fallback can pass the
  hard ceiling by the price difference.
- There is no context compaction: a long build can fill the model's context and end in
  `error`.
- It has no OS sandbox. Confinement is the guard plus each tool's own checks.
- Grep is slower than ripgrep, and a very large snapshot gets partial results at the deadline.
- While a provider is down, agent jobs retry every 5 minutes and each retry holds the worker
  for up to about 90 s. Investigations and spec drafts give up after about an hour; approved
  builds keep waiting. Each retry logs a warning.

## Development

```sh
uv sync --all-packages --all-extras
uv run pytest -q              # tests never touch the network
uv run ruff check . && uv run ruff format --check .
uv run pyright                # strict
uv run lint-imports           # architecture contracts, e.g. only Writeback may write
```

CI runs the same checks plus a [gitleaks](https://github.com/gitleaks/gitleaks) scan. See
[CONTRIBUTING.md](CONTRIBUTING.md) for the rules every change follows.

## Roadmap

- **Phase 0, foundations (done):** intake, triage, assist, Writeback, budget and replay;
  Jira, Slack and three model providers.
- **Phase 1, investigate (done):** the investigate lane, log summaries, the code reader,
  GitHub Issues and the admin UI.
- **v0.5, fix lane and agent loop (built):** spec, named approval, tested build in a container
  and a draft PR from the bot's fork, and Firstline's own agent loop (`code_agent.backend:
  local`, the default) with the Claude Agent SDK kept as `claude_sdk`. Still to do for v0.5:
  Zendesk, Postgres, a first cut of the data gateway, and connector contracts published as
  JSON Schema.
- **v1.0:** a stable connector SDK and config, a TypeScript connector SDK, the full data
  gateway, and a security review.

The full plan, with every decision and its reasoning, is in [docs/PLAN.md](docs/PLAN.md).
The specs and build plans each part was built from are in
[docs/design-history](docs/design-history/). Related projects are surveyed in
[docs/prior-art.md](docs/prior-art.md).

## Security

Please report vulnerabilities privately, as described in [SECURITY.md](SECURITY.md), not in
public issues.

## License

[Apache-2.0](LICENSE). The admin UI bundles the Bricolage Grotesque, Schibsted Grotesk and
Geist Mono fonts under the SIL Open Font License (see
[packages/firstline/src/firstline/ui/static/fonts](packages/firstline/src/firstline/ui/static/fonts)).
