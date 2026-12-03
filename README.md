# Firstline

[![CI](https://github.com/ravipetlur/firstline/actions/workflows/ci.yml/badge.svg)](https://github.com/ravipetlur/firstline/actions/workflows/ci.yml)
[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)
![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue.svg)
![Status: alpha](https://img.shields.io/badge/status-alpha-orange.svg)

**Firstline is a self-hosted, open-source support engineer agent.** It sits behind your
support queue and does the first hour of engineering work on every ticket: it routes and
prioritizes the ticket, writes an internal note for the support agent, and for bugs reads
your code and logs (read-only) to write up the likely cause. Everything it does starts in
**shadow mode**: computed, shown to you for review, and written nowhere.

![Review Inbox: an investigation note with code evidence, in shadow mode](docs/images/review-inbox.png)

> **Status: alpha.** Phase 0 (foundations) and Phase 1 (investigate) are built and tested
> end to end against synthetic tickets, with 2,500+ tests. Firstline has not yet been run
> against a live Jira or Slack workspace, and it is not on PyPI yet. Try it on the bundled
> fixtures first, and expect rough edges on real queues.

## What it does

| Lane | What you get | Status |
| --- | --- | --- |
| **Triage** | Route, priority, labels, duplicates and similar past tickets | Built |
| **Assist** | An internal note for the support agent: findings and next steps | Built |
| **Investigate** | A read-only agent reads redacted code snapshots and runs your named log queries, then writes up the likely cause with cited evidence | Built (opt-in) |
| **Notify** | A Slack message to the right channel | Built |
| **Fix** | A reviewed spec, then a **draft** PR for well-scoped tickets | Planned (v0.5) |

## Safe by default

Firstline is built around a safety model that is not watered down for convenience:

- **Shadow first.** Every action starts in `shadow` (computed and stored, nothing written) on
  the ladder `off → shadow → suggest → auto`. An action can reach `auto` only after reviewers
  agree with it often enough, and only when you flip the switch; Firstline never promotes
  itself.
- **One writer.** A single Writeback module does every write, and the writes are internal
  notes only. Customer-facing replies are out of scope.
- **Draft PRs only.** The bot never merges.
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
start. Token mode should sit behind TLS, because the session cookie is marked Secure only
when the request arrives over HTTPS.

## How it works

```mermaid
flowchart LR
    S["Ticket sources<br/>Jira · GitHub Issues"] -->|poll| I["Intake<br/>normalize + redact"]
    I --> Q[("SQLite<br/>queue + ledger")]
    Q --> T[Triage]
    T --> A[Assist]
    T -->|bugs, opt-in| V["Investigate<br/>code + logs, read-only"]
    A --> W{"Writeback<br/>autonomy · kill switch"}
    V --> W
    W -->|internal note| S
    W -->|message| N[Slack]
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
| Code | Local read-only git mirrors (`firstline code sync`) |

Connectors are plain modules behind small interfaces, so new ones are good first
contributions; see [CONTRIBUTING.md](CONTRIBUTING.md).

## Run it on your queue

Firstline isn't on PyPI yet, so install from a clone, either with uv as above or with pip:

```sh
pip install './packages/firstline[anthropic,ui]'   # add investigate, openai or gemini as needed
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
ticket to one of `lanes.investigate.on_routes` (default `bug`), a read-only agent built on the
[Claude Agent SDK](https://github.com/anthropics/claude-agent-sdk-python) reads redacted snapshots
of your code, runs your named log queries and writes up the likely cause as an internal note,
with a Slack message when it thinks engineering is needed. Both start in `shadow`.

To turn it on:

1. Install the `investigate` extra (the clone's `uv sync --all-packages --all-extras` already
   includes it).
2. List your repos in the context pack's `repos.yaml`, then mirror them read-only with
   `firstline code sync --config firstline.yaml`. Without `repos.yaml` it investigates with
   logs only.
3. Set `lanes.investigate.enabled: true` and run `firstline doctor --config firstline.yaml`.
   Doctor checks the key, pricing, the SDK and the repo catalog, and runs a canary of the real
   Claude Code CLI against a local stand-in for the API (no spend).

Cost: each run reserves `max_usd_per_run` (default $2) as its own cap, and the day and month
caps still apply. At most `max_per_day` runs (default 50) start each day, one at a time. A
run that provably never reached the model is not charged.

Requirements and limits:

- POSIX hosts only (Linux, macOS).
- It needs an Anthropic API key even when `llm.provider` is another one: `llm.api_key` (with
  provider `anthropic`), `ANTHROPIC_API_KEY`, or its own key via `lanes.investigate.api_key`.
- The key's organization must not use server-managed Claude Code settings: they would apply
  to investigate runs and cannot be reliably detected. Local managed settings on the host make
  every run refuse to start (doctor reports them).
- GitHub issues get no investigation note (their comments are public), so they are
  investigated only when Slack is configured and `slack_when` is not `never`.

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
- **v0.5, fix lane:** spec, review and draft PR; a `CodeAgent` interface with Firstline's own
  agent loop as the default and an external coding agent (sandboxed) as the option; Zendesk;
  Postgres; a first cut of the data gateway; connector contracts published as JSON Schema.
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
