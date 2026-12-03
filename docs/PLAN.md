# Firstline: an open-source support engineer agent

Plan and proposed structure for an open-source tool that any team can run against its own ticket system, code host, logs and chat.

Status: reviewed 1 Dec 2026 (CEO + eng review); owner decisions updated 3 Dec 2026. Decisions are in section 10 and override earlier sections where they differ.

> **Provenance.** Firstline is an independent project, owned and published by its author under their own GitHub account. It is not derived from, and is not a release of, any employer's or third party's code. Its design is Firstline's own.
>
> **From-scratch rule.** Firstline is written from scratch. No third-party code, prompts, ticket data, customer names or internal URLs are copied in. Every fixture is synthetic.

---

## 1. What we are building

**Firstline** is a self-hosted agent that sits behind your support queue and does the first hour of engineering work on every ticket:

1. **Triage**: route, priority, labels, duplicate and spam verdicts, similar past tickets.
2. **Assist**: an internal note for the support agent with findings, next steps and the customer's history.
3. **Investigate**: for tickets that look like bugs, read the code and the logs (read-only) and write a "likely cause, evidence, what to check" comment.
4. **Propose a fix**: for well-scoped tickets, write a spec, get it reviewed, and open a **draft** PR. Humans review and merge.
5. **Notify**: tell the right people in Slack (or Teams / Discord): tickets that need engineering, clusters of the same problem across customers, specs ready for review, a daily summary.

It ships **safe by default**: every action starts in `shadow` (computed and stored, nothing written), all writes are internal notes or draft PRs, and every step up the autonomy ladder is an explicit, measured decision by the team that runs it.

### Name

Working name **Firstline**: the agent is the first line of engineering behind support. Alternatives: *Tier Zero*, *Fieldhand*, *Ticketwright*. (Check GitHub, PyPI and domain availability before announcing.)

### Who it is for

| User | Has | Wants |
| --- | --- | --- |
| Support lead at a B2B SaaS | Jira Service Management or Zendesk, a Slack channel with engineering | Fewer tickets bounced between support and engineering, faster first response |
| Engineering manager | GitHub or GitLab, Datadog / Loki / Elastic / CloudWatch / Sentry | On-call engineers that start from evidence, not a blank ticket |
| Solutions / FDE team | A backlog of small integration or config stories | Specs and draft PRs for the routine ones |

### Non-goals (v1)

- Sending replies to customers. Firstline drafts; humans send. (A later, opt-in lane with its own gates.)
- Merging code or deploying. Draft PRs only, always.
- Writing to production data. Read-only access through named queries only.
- Being a general agent framework. It is an opinionated product built for one job.

---

## 2. Core design ideas

The design rests on a small set of ideas about **shape and safety rails**, each of which maps to a Firstline component.

| Idea | In Firstline |
| --- | --- |
| Event per ticket revision, idempotent run claim `(ticket, stage, revision)`, stale-claim takeover | Core runtime, unchanged in spirit |
| Redaction before any model call (secrets, stable placeholders for emails/phones) | `firstline.safety.redact`, pluggable patterns |
| Rules pass + one model call for triage, with similar-ticket precedents (TF-IDF, no model) | `triage` lane; rules in YAML |
| Autonomy ladder per action kind: `off → shadow → suggest → auto` | First-class config concept; default `shadow` |
| Writeback is the **only** module that writes to the ticket system; internal-only guard | `firstline.actions.Writeback` + connector capability flags |
| Quote guard (no copied chat/log wording), tech guard (mask names, revert caution), output checks that read the posted comment back | `firstline.safety.*` post-processors |
| Data proxy: named queries with typed args, tenant from the signed request not the model, masked rows, audit of shape not values | **Firstline Gateway**: an optional sidecar for read-only access to customer data and logs |
| Logs returned as masked counts and repeated error kinds, never raw lines | `LogSource` contract returns `LogSummary`, not lines |
| Spend guard (per-ticket, per-day, per-month caps; essential stages never pause) and a cost ledger with one row per model call | `firstline.budget` + ledger table |
| Prompt tags (`triage@4`), agreement with human-set values, Wilson lower-bound gates before an action may go `auto` | `firstline eval` and the `/metrics` page |
| Spec → spec review → build → build review → draft PR, with a reviewer allowlist and daily PR cap | `fix` lane |
| Kill switch that forces every write to shadow, without a deploy | Global switch in the settings store |
| Settings page where the UI value wins over the env file, and switch changes are audited | Admin UI `/settings` |


---

## 3. Prior art and inspirations

In short: nothing open source does the whole loop. HolmesGPT (YAML toolsets, runbooks, fixture evals), the OpenHands resolver (sandboxed issue → draft PR), Keep and Robusta (declarative trigger → action rules), vendor MCP servers (read connectors) and Aider (repo map) each cover one piece. Firstline borrows from each; the full table is in [prior-art.md](prior-art.md).

---

## 4. Architecture

```mermaid
flowchart LR
    subgraph Sources["Ticket sources"]
        J["Jira / JSM"]
        Z["Zendesk / Freshdesk"]
        GI["GitHub / GitLab Issues"]
        L["Linear"]
    end
    Sources -->|"webhook or poll"| IN["Intake<br/>normalize to Case,<br/>dedupe by revision"]
    IN --> Q[("Queue<br/>in-process / Redis / SQS / Pub/Sub")]
    Q --> ENG["Engine<br/>claim run, redact,<br/>run lane playbook"]
    ENG --> LANES["Lanes<br/>triage · assist · investigate · fix · cluster"]
    LANES -->|"tool calls"| TOOLS["Tools<br/>code search, log summary,<br/>named data queries, KB search,<br/>similar tickets"]
    TOOLS --- GW["Firstline Gateway (optional)<br/>read-only, masked, audited"]
    LANES --> SAFE["Safety post-processors<br/>quote guard, redaction,<br/>output checks"]
    SAFE --> WB{"Writeback<br/>autonomy mode per action"}
    WB -->|"shadow"| ST[("Store<br/>runs, audit, ledger")]
    WB -->|"suggest / auto"| OUT["Internal note · Slack message ·<br/>draft PR"]
    ENG --> LLM["LLM gateway<br/>one door, priced, capped"]
    ST --> UI["Admin UI<br/>review, metrics, settings, specs"]
```

### Core concepts

| Concept | What it is |
| --- | --- |
| **Case** | A normalized ticket: id, source, revision, title, body, comments, reporter org, custom fields, attachments (text-extracted). Every connector maps to this one model |
| **Lane** | A playbook for one kind of work (triage, assist, investigate, fix, cluster). A lane is a Python class plus a prompt file plus declared tools and outputs |
| **Tool** | A capability a lane may call: `code.search`, `code.read`, `logs.summarize`, `data.query`, `kb.search`, `tickets.similar`. Tools are backed by connectors |
| **Action** | Something visible: `internal_note`, `field_suggestion`, `slack_message`, `draft_pr`, `transition`. Each has an autonomy mode |
| **Autonomy mode** | `off`, `shadow`, `suggest`, `auto`. Per action kind, with an optional cap (some actions are locked at `suggest`) |
| **Run** | One lane execution for one Case revision. Idempotent, priced, audited |
| **Context pack** | Your product knowledge: glossary, routing rules, team map, repo catalog, KB sources. Plain files in a repo, versioned with the config |

### Connector contracts

Each connector is a small Python class implementing one interface, discovered through entry points (`firstline.connectors`). Third parties can ship connectors as separate packages.

The v1 implementations below are **reference connectors**: one per category, chosen because they are widely used, not because Firstline targets a particular stack (decision D8). Every connector, reference or third-party, passes the same contract test suite.

The core is Python. The connector contracts are also published as a language-neutral schema (JSON Schema; protobuf if a binary transport is ever needed), so a connector written with the **TypeScript connector SDK** can plug in as an out-of-process connector. Writes still go only through Writeback, whatever language the connector is written in (decision D3).

| Interface | Methods (sketch) | v1 implementations | Later |
| --- | --- | --- | --- |
| `TicketSource` | `poll(since)`, `parse_webhook(req)`, `get_case(id)`, `post_note(id, body, internal=True)`, `suggest_fields(...)`, `capabilities()` | Jira Cloud + JSM, GitHub Issues | Zendesk, Freshdesk, Linear, GitLab Issues, Intercom, Jira DC |
| `CodeHost` | `checkout(repo, ref, read_only)`, `search(q)`, `open_draft_pr(...)`, `pr_status(...)` | GitHub (App auth) | GitLab, Bitbucket |
| `LogSource` | `summarize(query: LogQuery) -> LogSummary` (counts, error kinds, time buckets, masked samples off by default) | Datadog, Grafana Loki, Elasticsearch/OpenSearch | CloudWatch, GCP Logging, Sentry (errors), Splunk, New Relic |
| `DataSource` | `run(named_query, args, tenant)` | Postgres (via Gateway), HTTP JSON | MySQL, Mongo |
| `Notifier` | `post(channel, blocks)`, `thread_reply(...)`, `digest(...)` | Slack | MS Teams, Discord, email |
| `KnowledgeSource` | `search(q)`, `get(doc_id)` | Markdown in git, Confluence | Notion, Zendesk Guide, Google Drive |
| `LLMProvider` | `complete(...)`, `count_tokens(...)` | Anthropic (default), OpenAI (plus any OpenAI-compatible endpoint), Gemini | Bedrock, Vertex, Azure OpenAI |
| `Store` / `Queue` | runs, audit, ledger, settings; enqueue/ack/dead-letter | SQLite + in-process queue; Postgres + Redis | Firestore + Pub/Sub, DynamoDB + SQS |

**MCP**: many vendors (Atlassian, GitHub, Sentry, Datadog, Grafana) now ship MCP servers. Firstline should be able to **consume MCP servers for read tools** (fast way to add a source) while keeping **writes on native connectors**, because writes need the internal-only guard, idempotency and autonomy modes that an arbitrary MCP server does not give. Firstline can also **expose its own tools as an MCP server**, so an engineer can pull the same investigation into Claude Code or another client.

### Safety model (the part we must not water down)

1. **Default shadow.** A fresh install writes nothing. `firstline doctor` shows what it *would* have posted.
2. **One writer.** Only `Writeback` calls write methods; connectors declare which writes are internal-only. A public-comment path does not exist in v1.
3. **Read-only data.** Data and logs go through named queries with typed args; the tenant comes from the Case, never from model output. Results are masked; logs are summarized.
4. **Redact in, scrub out.** Redaction before the model; scrub and quote-guard after; output checks read posted text back.
5. **Draft PRs only**, to an allowlisted set of repos, with a daily cap and a reviewer allowlist for specs.
6. **Budget.** Per-run, per-day, per-month caps; essential lanes (triage, notes) keep running, expensive lanes (investigate, fix) pause.
7. **Kill switch** in the settings store, effective within one poll interval.
8. **Measured promotion.** An action may move to `auto` only when its agreement with human labels clears a Wilson lower bound the operator sets. The UI shows the bar and the evidence; a person flips the switch.
9. **Audit everything**: who changed which switch, every model call (tokens, cost, prompt tag), every data call (shape, row count, never values).
10. **Treat ticket text as hostile (prompt injection).** Ticket bodies are attacker-controlled. Each lane has a fixed tool allowlist; tenant and repo come from config and the Case, never from model output; outputs are checked for mentions (`@here`, `[~accountid:…]`), links and out-of-scope content; spec and PR diffs are checked against allowed paths. A red-team fixture set ships with the evals.
11. **Writeback owns every external effect**: ticket notes, Slack messages and (later) draft PRs. "Only Writeback writes" is enforced in code (read-only connector interfaces for lanes, import-linter contracts, a test that fails on any write call outside Writeback), not by convention.

---

## 5. Repository structure

A Python monorepo (Python because the existing code, eval tooling and most connector SDKs are Python), published as one core package plus connector extras.

```text
firstline/
├── README.md                     # 5-minute quickstart, what it does, safety model
├── LICENSE                       # Apache-2.0
├── SECURITY.md  CONTRIBUTING.md  CODE_OF_CONDUCT.md  GOVERNANCE.md
├── pyproject.toml                # uv workspace
├── firstline.example.yaml        # annotated full config
│
├── packages/
│   ├── firstline-core/           # pip install firstline
│   │   └── firstline/
│   │       ├── case.py           # Case, Comment, Attachment models
│   │       ├── engine/           # intake, claim, run, retry, dead letter
│   │       ├── lanes/            # triage, assist, investigate, fix, cluster, digest
│   │       ├── tools/            # tool registry, code/log/data/kb/similar tools
│   │       ├── actions/          # Writeback, autonomy modes, idempotency
│   │       ├── safety/           # redact, quote_guard, output_checks, tech_guard
│   │       ├── llm/              # provider interface, agent loop, pricing, budget
│   │       ├── store/            # sqlite, postgres backends; settings store
│   │       ├── queue/            # inproc, redis backends
│   │       ├── eval/             # replay, agreement, wilson gates, prompt tags
│   │       ├── prompts/          # versioned prompt files: triage@1.md, ...
│   │       ├── mcp/              # MCP client (read tools) and MCP server (expose tools)
│   │       └── cli.py            # firstline init | doctor | run | replay | eval | ui
│   │
│   ├── firstline-ui/             # admin UI: review, metrics, settings, specs, health
│   ├── firstline-gateway/        # optional read-only sidecar: named queries, masking, audit
│   │
│   └── connectors/               # each its own package: firstline-jira, firstline-slack, ...
│       ├── jira/                 # Jira Cloud + JSM (TicketSource)
│       ├── github/               # GitHub Issues (TicketSource) + GitHub (CodeHost)
│       ├── zendesk/
│       ├── slack/                # Notifier
│       ├── datadog/  loki/  elastic/  cloudwatch/  sentry/   # LogSource
│       ├── postgres/             # DataSource (through gateway)
│       ├── confluence/  markdown_kb/                         # KnowledgeSource
│       └── anthropic/  openai_compat/                        # LLMProvider
│
├── context-packs/
│   └── example-saas/             # glossary.md, routing.yaml, teams.yaml, repos.yaml, runbooks/, kb/
│
├── deploy/
│   ├── docker-compose.yaml       # single box: engine + ui + postgres + redis
│   ├── helm/firstline/           # Kubernetes: engine, workers, ui, gateway
│   └── terraform/                # aws/, gcp/ reference modules (later)
│
├── evals/
│   ├── fixtures/                 # synthetic, redacted tickets with expected labels
│   └── suites/                   # triage.yaml, investigate.yaml, fix.yaml
│
├── docs/                         # mkdocs site: concepts, connectors, safety, operating guide
└── tests/                        # unit + contract tests per connector (fakes, recorded HTTP)
```

### Configuration sketch

```yaml
# firstline.yaml
llm:
  provider: anthropic
  model: claude-opus-5-5
  budget: { per_run_usd: 8, per_day_usd: 40, per_month_usd: 1000, mode: alert }

sources:
  - type: jira
    site: https://acme.atlassian.net
    projects: [SUP]
    intake: { mode: poll, every: 5m }   # or webhook
    auth: { secret: env:JIRA_TOKEN }

code:
  - type: github
    app_id: env:GH_APP_ID
    repos:
      - { name: acme/api,  access: read }
      - { name: acme/integrations, access: draft_pr, daily_pr_cap: 3 }

logs:
  - type: loki
    url: http://loki:3100
    tenant_label: customer_id

notify:
  - type: slack
    channel: "#support-eng"

context_pack: ./context-packs/acme

lanes:
  triage:      { enabled: true, routes: [support, bug, feature, spam, duplicate] }
  assist:      { enabled: true, on_routes: [support] }
  investigate: { enabled: true, on_routes: [bug] }
  fix:         { enabled: false }
  cluster:     { enabled: true, min_customers: 2 }

autonomy:                # off | shadow | suggest | auto
  internal_note: shadow
  field_update: suggest  # locked at suggest until gate passes
  slack_message: shadow
  draft_pr: shadow

safety:
  kill_switch: false
  internal_only: true
```

### How a team runs it ("the process")

| Week | Step | Command / page |
| --- | --- | --- |
| 0 | Install, connect one ticket source and Slack, all actions `shadow` | `firstline init`, `firstline doctor` |
| 0 | Backfill: replay the last 30–90 days of settled tickets offline to get a baseline | `firstline replay --since 90d` |
| 1–2 | Shadow run on live tickets; support leads mark notes useful / wrong on `/review` | UI `/review` |
| 2 | Move `internal_note` to `auto` once its agreement gate passes (low bar, notes are internal); Slack to `suggest` or `auto` the same way | UI `/settings` |
| 3+ | Add code and log connectors; enable `investigate` in shadow, then `auto` | |
| 4+ | Field updates stay `suggest` until `/metrics` shows the agreement bar is met | UI `/metrics` |
| 6+ | Optional: `fix` lane on one allowlisted repo, spec review required, draft PRs capped | |

This ladder is the product as much as the code is. Ship it as `docs/operating-guide.md` and as the checklist on the UI home page.

---

## 6. Roadmap

| Phase | Scope | Exit criteria |
| --- | --- | --- |
| **0. Foundations** (2–3 wks) | New repo, written from scratch. Implement engine, Case model, writeback + autonomy, redaction, quote guard, LLM gateway + budget, SQLite store, CLI. Jira connector, Slack notifier, Anthropic provider. Triage + assist lanes with generic prompts | `firstline replay` over synthetic fixtures runs in CI, shadow, zero writes, balanced ledger; unit and connector contract tests green; live JSM smoke run optional |
| **1. MVP / v0.1** (4–6 wks) | GitHub Issues source, GitHub code host (read), Loki + Datadog + Elastic log summaries, `investigate` lane, cluster alerts, daily digest, admin UI (review, settings, health), `replay` + agreement metrics, docs site | `firstline replay` over synthetic fixtures covers every lane and every reference connector in CI: shadow, zero writes, balanced ledger; agreement metrics computed on a labeled synthetic replay set |
| **2. v0.5** (6–8 wks) | `fix` lane (spec → review → draft PR), `CodeAgent` interface with both backends (Firstline's own agent loop as the default, and an external coding agent in a sandbox), Zendesk source, Postgres + Redis, Helm chart, Gateway sidecar (first cut: Postgres named queries), connector contracts published as JSON Schema, connector kit (`firstline connector new` scaffold, a shared contract test suite every connector must pass, a "write your own connector" guide), MCP client for read tools, MCP server mode, Wilson gates in UI | On labeled synthetic replay sets: the Wilson gate passes and fails where expected, a note action is promoted to `auto` end to end, and triage agreement is measured and published; a connector made from the scaffold passes the contract suite |
| **3. v1.0** | Connector SDK frozen (Python), **TypeScript connector SDK** on the published schema, **full Gateway** (named queries with typed args, tenant from the signed request, masked rows, audit of shape not values; Postgres, MySQL and HTTP JSON sources), GitLab, CloudWatch, Sentry, Teams, Linear, Terraform modules, eval suites published | Stable config schema, semver, security review done |
| Later | Customer reply drafts lane (opt-in, gated), Freshdesk/Intercom, multi-tenant hosted option | |

### Work breakdown for phase 0

The original ten items, as decided in review (section 10). Each item is implemented from scratch, test-first.

1. Create repo, license, CI (ruff, pyright, pytest with network blocked, import-linter, gitleaks), uv workspace.
2. `Case` model and a read-only `TicketReader` interface; Jira connector behind it, with internal-note writing as a separate capability.
3. Engine: content-hash revisions, durable SQLite queue with leases and fencing, retries, dead letter, supersede on mid-run edits.
4. LLM gateway: one client factory, pricing table, ledger with pre-call reservations, per-run / day / month caps, `FakeProvider` for tests.
5. Safety: redact, quote guard, writeback scrub, prompt-injection fixtures; property tests over synthetic data.
6. Triage lane: YAML rules + one structured model call + TF-IDF similar tickets; generic prompt `triage@1`.
7. Assist lane: note template, KB search over a markdown folder.
8. Slack notifier, writing only through Writeback.
9. CLI: `init`, `doctor`, `run`, `replay`.
10. Example context pack and a synthetic ticket fixture set (including red-team tickets).

**Phase 0 exit (revised):** `firstline replay` over the synthetic fixtures runs in CI with `FakeProvider`: it produces triage verdicts and notes, writes nothing in shadow, and leaves a balanced ledger. A documented live smoke run against a JSM test project is optional, not a gate.

---

## 7. Open-source mechanics

- **License:** Apache-2.0 (patent grant, enterprise-friendly). Connectors under the same license.
- **Name and repo:** [github.com/ravipetlur/firstline](https://github.com/ravipetlur/firstline) (decision D2; informal trademark check done, see "Before anything goes public" in section 10).
- **From scratch:** fresh repo, nothing copied from other codebases (decision R1). Before publishing: gitleaks full-history scan, no real ticket, customer name, region or internal URL anywhere, and the checklist at the end of section 10.
- **Governance:** maintainers file, RFC process for connector interface changes, `good first issue` = new connectors.
- **Telemetry:** none by default.
- **Hosted option:** possible later; keep it out of v1 scope.

---

## 8. Open questions

None open. All were answered on 3 Dec 2026 (section 10): TypeScript connector SDK (D3), our own agent loop or an external coding agent (D4), how much of the Gateway ships in v1 (D7), and which connectors to build first (D8).

---

## 9. Prior art

Moved to [prior-art.md](prior-art.md): the survey table and what Firstline takes from each project.

---

## 10. Decisions (review, 1 Dec 2026)

Reviewed with a CEO/strategy pass and an engineering pass (independent Claude reviewers). The owner decided D1–D8 (D5 added after review: multi-provider LLM backends; D3 and D4 revised and D6–D8 added on 3 Dec 2026); the rest follow from the hard constraints or are safety fixes.

### Owner decisions

| # | Question | Decision | Notes |
| --- | --- | --- | --- |
| D1 | Phase 0 scope: triage + assist (as planned) or investigate-first? | **Keep the planned ten items**, hardened per the eng review | The strategy review argued triage/notes are commodity and the differentiator is investigate. Accepted as the Phase 1 headline: the `investigate` lane is the first Phase 1 deliverable |
| D2 | Name | **Keep "Firstline"** as the working name | PyPI `firstline` free; GitHub `firstline` and `firstline-dev` taken, `firstlinehq` free; firstline .com/.dev/.ai/.io/.sh registered, `getfirstline.dev` and `firstline.run` free (DNS check, 1 Dec 2026). Same-market names exist: firstline.cc (support chatbot builder), First Line Software (AI support agent). Trademark search (USPTO/EUIPO class 9/42) before announcing |
| D3 | Python-only or TypeScript SDK too? (Q2) | **Both** (revised 3 Dec 2026). The core stays Python. Connector contracts are published as a schema (JSON Schema, protobuf if needed), and a TypeScript connector SDK lets a TS connector plug in. Schema in v0.5, TS SDK in v1.0 | Replaces "Python-only" (1 Dec). TS connectors run out of process; writes still go only through Writeback. Read-only MCP servers remain a quick way to add a source |
| D5 | LLM backends | **Claude (default), OpenAI and Gemini in Phase 0**, behind one `Provider` interface; the OpenAI adapter also takes a `base_url` for OpenAI-compatible / self-hosted servers. Vendor SDKs are optional extras, imported only in `firstline/llm/providers/` | Unpriced models fail closed (`llm.pricing` in config). Redaction and scrub are identical for every provider. The delegated code agent (D4) defaults to the Claude Agent SDK; other vendors' agents are a Phase 1+ question |
| D4 | Own agent loop or delegate? (Q4) | **Ship both** (revised 3 Dec 2026), behind one `CodeAgent` interface: `local` (Firstline's own agent loop) and an external coding agent in a sandbox (Claude Agent SDK or OpenHands). A setting (`code_agent.backend`) picks the default; out of the box it is `local` | Replaces "delegate" (1 Dec). The investigate lane shipped in Phase 1 on the Claude Agent SDK; it moves behind `CodeAgent` with the fix lane (v0.5). Firstline owns the tool allowlists and every safety guard around either backend |
| D6 | Provenance | **Independent project** under the owner's own GitHub. Not derived from, and not a release of, any employer's code. No employer is named anywhere: docs, code, comments, examples, commit messages or "inspired by" lines | Repo and full history scanned on 3 Dec 2026: clean |
| D8 | Which connectors first? (Q3) | **Vendor-neutral.** Build to the connector contracts and ship one reference connector per category, picked because they are widely used: ticket source Jira (plus GitHub Issues), code host GitHub, notifier Slack, log source Loki (an OpenTelemetry-style source later). They are references, not a target stack. Adding a connector must be easy: a scaffold, a contract test suite every connector passes, and a "write your own connector" guide (v0.5) | Firstline is a new open-source project with no users yet, so validation uses synthetic and replay fixtures, not live deployments |
| D7 | Gateway in v1 (Q4) | **Ship the full Gateway in v1.0**: first cut (Postgres named queries) in v0.5, full Gateway (typed args, signed tenant, masking, shape-only audit, more sources) in v1.0 | Supersedes R2's "stays the v0.5 design". Still optional to install; logs keep going through vendor APIs as `LogSummary` |

### Fix lane (3 Dec 2026)

The owner decided these for the fix lane. Spec: [design-history/specs/2026-12-03-fix-lane-design.md](design-history/specs/2026-12-03-fix-lane-design.md).

| # | Decision |
| --- | --- |
| F1 | Real draft PRs on GitHub. `draft_pr` may go above `shadow`; it still starts there |
| F2 | Firstline picks the candidates. No label or button starts a fix |
| F3 | Tests run in a container (Docker or Podman) with the network off, from an image the operator builds per repo |
| F4 | Named approvers: each person has their own UI login token, and only people on the fix approver list can approve a spec |
| F5 | Branches live in the bot's fork, so CI on the draft PR runs without the repo's secrets |
| F6 | Firstline applies every edit, through its own tools, not the model's built-in ones |
| F7 | The first real PRs open by a click: in `suggest`, an approver clicks "Open draft PR"; `auto` still needs the agreement bar |
| F8 | DESIGN.md gains a short "Fix lane" section |
| F9 | Ticket edits after approval do not cancel it. For `draft_pr`, the spec check replaces the ticket-revision check: an **exception to R9** |
| F10 | Tests run on the redacted copy, even though some suites will fail or not start |
| F11 | A built change that is never sent expires after `spec_ttl_days` (7), and an approver can Withdraw a fix (optional reason, audited) so its ticket is never blocked for good |
| F12 | A configured `draft_pr: auto` acts as `suggest` until reviews clear the agreement bar; `firstline doctor` says so |
| F13 | Tests the agent writes can print real binary files from the test copy into output the model reads. Closed with Firstline's own agent loop (3 Dec 2026): test output shaped like a byte dump is withheld before it reaches the model or storage. A disguised or short dump is a documented limit (README, "Known limits") |
| F14 | **Open, checked at the end of v0.5:** whether the bot is also refused `Pipfile`, `bun.lockb`, `npm-shrinkwrap.json`, `requirements/*.txt`, `bitbucket-pipelines.yml`, `.drone.yml`, `appveyor.yml` and `.gitlab/**`. `Makefile`, `tox.ini`, `Dockerfile` and `conftest.py` stay editable |

### Agent loop (3 Dec 2026)

The owner decided these for Firstline's own agent loop. Spec: [design-history/specs/2026-12-03-agent-loop-design.md](design-history/specs/2026-12-03-agent-loop-design.md).

| # | Decision |
| --- | --- |
| L1 | Both backends behind one interface (D4): `local` (default) and `claude_sdk`, picked by `code_agent.backend`. Firstline owns the tool allowlists and every guard around either |
| L2 | Three providers (D5): Claude, OpenAI (with `base_url` for compatible servers) and Gemini; vendor SDKs only under `llm/providers/` |
| L3 | One neutral tool-calling method on the provider interface, and one loop that is the same for every provider |
| L4 | One backend for all agent stages. No per-lane override in v0.5; each lane keeps its own `model` |
| L5 | `firstline doctor --live`: an opt-in check that makes one small paid tool call per lane model. Without the flag, doctor never spends money |
| L6 | `store: false` on every OpenAI call, triage and assist included, not just the loop |
| L7 | F13 is closed with this project: byte dumps are held back from test output, for both backends |

Defaults chosen during the build (the owner can change these):

- `code_agent.api_key` and `base_url` default together from the `llm` block, and only when `code_agent` sets neither and the provider is the same.
- Under `local`, per-lane keys (`lanes.*.api_key`) are refused, with a hint to move the key to `code_agent.api_key`.
- When the agent's provider is unavailable before anything was billed, the agent jobs wait 5 minutes without using an attempt, and `investigate` does not count the wait toward `max_per_day`.
- The loop prices every call under the configured lane model.
- The released prompts (`investigate@1`, `fix_spec@1`, `fix_build@1`) are reused unchanged.

### Decided by constraint or review

| # | Topic | Decision |
| --- | --- | --- |
| R1 | From scratch | **Written from scratch.** Nothing is copied from other codebases. Fixtures are synthetic only |
| R2 | Q5 Gateway | Not in Phase 0 or v0.1. Logs go read-only through vendor APIs, returned as `LogSummary`. First cut in v0.5, full Gateway in v1.0 (D7) |
| R3 | Q3 first connectors | **Closed (D8).** No vendor stack is targeted; one reference connector per category, and validation by synthetic and replay fixtures |
| R4 | Packaging | uv workspace with **one package** (`firstline`) in Phase 0; connectors are modules with extras (`[jira]`, `[slack]`, `[anthropic]`) and the `firstline.connectors` entry-point group. Split into packages when the connector SDK freezes (v1.0) |
| R5 | Queue | A SQLite table is the queue (leases, attempts, dead letter); no separate in-process queue |
| R6 | Writeback scope | Writeback owns all external effects, Slack included (safety model item 11) |
| R7 | Jira revision | Jira has no revision number. Revision = hash of the normalized Case (excluding Firstline's own comments, marked `firstline:run=<id>`). `updated` is only the poll cursor, with an overlap window |
| R8 | Internal notes on Jira | JSM: servicedesk API with `public: false`. Plain Jira: only with a configured restricted role/group visibility; otherwise `internal_note` is unsupported and Writeback refuses (fail closed). No `internal=True` flag; the only method is `post_internal_note` |
| R9 | Concurrency and edits | Leases with a fencing token; Writeback rejects stale tokens. Re-fetch and re-hash before writing; if the ticket changed, mark the run superseded and write nothing |
| R10 | Kill switch | Checked inside Writeback at write time; if the settings store is unreadable, act as if the switch is on |
| R11 | Budget | Reserve estimated cost before each call (in a SQLite transaction), settle after. `mode: alert` warns only; `mode: enforce` blocks. Essential lanes keep a hard per-run ceiling |
| R12 | Triage output | Structured outputs (`messages.parse` with a pydantic schema; forced `tool_choice` returns 400 on Opus 5.5), validated with pydantic; one retry, then a rules-only fallback recorded in the ledger. A `refusal` stop reason also falls back to rules |
| R13 | Prompts | Released prompt files are immutable (`triage@1`); a lockfile test checks content hashes |
| R14 | Webhooks | Poll only in Phase 0 |
| R15 | Phase 0 exit | Deterministic `firstline replay` over synthetic fixtures in CI (see section 6) |
| R16 | Prompt injection | Added to the safety model (item 10); red-team fixtures in Phase 0 |
| R17 | Promotion gate | Notes also need the agreement gate before `auto` (low bar), instead of a fixed week-2 switch |

### Deferred (not in Phase 0)

TF-IDF backfill of closed tickets at scale, the admin UI, Postgres/Redis, Helm, webhooks, the Gateway, MCP client/server, and the investigate and fix lanes (investigate leads Phase 1).

### Before anything goes public

- Move prior art (section 9) to its own file. **Done:** [prior-art.md](prior-art.md).
- Full-history gitleaks scan. **Done (2 Dec 2026):** no real secrets; the synthetic test values are allowlisted by exact value in `.gitleaks.toml`.
- Trademark check on the name (D2). **Done (2 Dec 2026, informal, not legal advice):** no FIRSTLINE mark for this kind of software found in the US or EU. The name is used in other fields (a pending US application for healthcare software, an Australian registration covering AI and chatbot software) and by two same-market products. No blocker for an open-source project; have a trademark attorney check before any hosted or commercial offering.
