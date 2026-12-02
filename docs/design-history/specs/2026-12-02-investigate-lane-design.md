# Investigate lane: design

> **Design history.** This is the design spec this part of Firstline was built from, kept as a record. The code and the README are the source of truth.

Date: 2 Dec 2026. Status: draft for owner approval. Phase 1 headline (decision D1).

## Intent

Triage tells support *where* a ticket goes. For tickets that look like bugs, the engineer who picks them up still starts from a blank page: which service, which code, what the logs say. The investigate lane does that first hour: it reads the code and the logs (read-only), and writes an internal note with **likely cause, evidence, and what to check next**. It is the feature that makes Firstline more than a triage bot (strategy review, D1).

Success: on a bug ticket, an engineer opens the ticket and finds a note that points at the right area of code and the matching log pattern often enough that they start there. Measured through the admin UI review labels (useful / wrong) and the same agreement gate as notes (R17) before the lane may go `auto`.

## Goals

- For tickets whose triage route is in `lanes.investigate.on_routes` (default `[bug]`), run one bounded investigation per case revision.
- Read code from the team's repos and log summaries from their log backends, read-only, with every byte the model sees redacted first.
- Produce a structured finding, render it as an internal note, and route it through `Writeback` like every other note (default `shadow`). Optionally a Slack message to the engineering channel when the finding says engineering is needed.
- Hard per-investigation spend ceiling; respects day/month caps as a non-essential lane.
- Deterministic replay in CI with a fake agent.

## Non-goals (this phase)

- Fix proposals, specs, draft PRs (that is the `fix` lane, v0.5).
- Running code, tests, or shell commands. No Bash, no network access for the agent.
- Data-source queries (the Gateway, v0.5).
- Other agent vendors. The lane runs on Claude only (see Approaches); the provider choice for triage/assist (D5) is unchanged.

## Anti-goals (a failure even if it "works")

- The agent can read anything outside the redacted snapshot (host files, env, credentials, other repos).
- Unredacted secrets or PII reach the model through a tool result.
- An investigation silently exceeds its spend ceiling or keeps running with the kill switch on.
- A confident note that cites files or lines that do not exist.
- An investigation failure discards the triage result (today a failing later lane drops earlier lanes' output).

## Approaches considered

| | Approach | Trade-off |
|---|---|---|
| A | Own tool loop through `LLMGateway` (any provider), fixed tools | Provider-neutral, every call priced and redacted by existing code; we own the loop and it navigates large repos less well |
| **B (chosen)** | **Claude Agent SDK** with built-in Read/Grep/Glob confined to a redacted snapshot, plus in-process MCP tools for logs/KB/similar | Strongest code navigation for least code; Claude-only; calls bypass the gateway, so redaction, caps and the ledger are re-established with SDK hooks, `max_budget_usd` and a ledger reservation |
| C | Both behind one interface now | Twice the work before any feedback |

**Owner chose B** (2 Dec 2026), keeping decision D4. The lane talks to a `CodeAgent` port, so A can be added later without touching the lane.

## How it works

### Flow

1. Triage finishes for case revision R with route in `on_routes`.
2. The worker enqueues a follow-up job `(source, key, R, stage="investigate")`. Triage's proposals are submitted first and are never discarded by investigate failures.
3. The investigate job:
   1. Checks the kill switch and the budget gate (non-essential: blocked at the day/month cap in `enforce`). If blocked, the run ends `skipped` with a reason.
   2. Picks repos: the context pack's `repos.yaml` maps routes, components, labels and keywords to repos (max `lanes.investigate.max_repos`, default 2). If no repo maps, it runs logs-only.
   3. Exports a **redacted snapshot** of each repo through the `CodeReader` port (`export_snapshot`, built in parallel as part of the code reader): deny-listed files removed, every file redacted, read-only, size-capped. Snapshots live in a per-run temp dir, deleted after the run.
   4. Reserves the per-investigation ceiling in the ledger (`lanes.investigate.max_usd_per_run`, default $2).
   5. Calls `CodeAgent.investigate(request)` with the redacted case text, triage verdict, snapshot paths, tool handles and limits.
   6. Settles the ledger with the actual cost; releases the remainder.
   7. Validates the finding (see Output checks), renders the note, scrubs it with the existing scrub, and proposes `investigation_note` (and optionally `slack_message`) to `Writeback` (answer 3 below).
4. A newer revision of the case supersedes an in-flight investigation (existing fencing): its result is stored but not written.

### The agent run (Claude Agent SDK adapter)

`firstline/agents/claude_sdk.py` is the only module allowed to import `claude_agent_sdk` (new import-linter contract, like the vendor-SDK one). It builds `ClaudeAgentOptions`:

- `tools=["Read", "Grep", "Glob"]`: the only built-in tools in context. `disallowed_tools` also lists Bash, Write, Edit, NotebookEdit, WebFetch, WebSearch, Agent/Task and every other write or network tool, as belt and braces.
- In-process MCP server `firstline` (via `create_sdk_mcp_server`) with:
  - `logs_summarize(query_name, args, window)`: calls the `LogSource` port with an operator-defined named query (from the log summaries work). Returns the masked `LogSummary` as text.
  - `recent_changes(repo, path?, since?)`: `CodeReader.recent_changes`.
  - `kb_search(query)`: the existing KB search over the context pack.
  - `similar_tickets(case_key?)`: the existing TF-IDF index (redacted).
- `cwd` = the run's snapshot root; `add_dirs` = nothing else.
- `setting_sources=[]`, `strict_mcp_config=True`, `mcp_servers` = only ours, no plugins, no agents/subagents. The run cannot pick up the host's CLAUDE.md, settings, hooks or MCP servers.
- `permission_mode` set so that anything not explicitly allowed is denied without prompting (the builder confirms the right mode, likely `dontAsk`; there is no human at the prompt).
- `system_prompt` = the locked prompt `investigate@1.md` (hash in `LOCK.json`, like triage/assist).
- `model` = `lanes.investigate.model` (default `claude-opus-5-5`), `effort` = `lanes.investigate.effort` (default `high`).
- `max_turns` = `lanes.investigate.max_turns` (default 40); `max_budget_usd` = 80% of the ledger reservation (the SDK's estimate can overshoot).
- `output_format` = JSON schema of `Finding` (below); the result's `structured_output` is validated with pydantic.
- `env`: only what the CLI needs (the Anthropic key from config). The builder must verify whether the SDK subprocess inherits the host environment; if it does, the adapter launches it with a minimal explicit environment.
- `sandbox`: enable the SDK's OS sandbox where the platform supports it (filesystem limited to the snapshot root, network limited to the Anthropic API). Not relied on alone.

Hooks (registered in options, no matcher, so they see every call):

- **PreToolUse guard.** Denies (`permissionDecision: "deny"` with a reason) any tool not in the allowlist, and any Read/Grep/Glob whose resolved path is outside the snapshot root (handles `..`, absolute paths, symlinks, glob patterns that climb out). Counts tool calls; denies after `max_tool_calls`.
- **PostToolUse redactor.** Every tool result passes through `firstline.safety.redact` with the run's redactor, plus a per-result size cap. It is returned as `updatedToolOutput` so the model only ever sees the redacted text. This covers built-in tools as well as ours. Defence in depth, since the snapshot and log summaries are already redacted.
- **Audit.** Every call is recorded on the run: tool name, argument shape (path or query name, not log contents), result size, allowed or denied.

Kill switch during a run: the PreToolUse hook re-reads the switch every N calls (default 5); if it is on, it denies and the adapter aborts the run. Nothing is written anyway, because Writeback checks again at write time.

### Output: `Finding`

```text
Finding
  summary: str                  # one or two sentences
  likely_cause: str
  confidence: low | medium | high
  evidence: list[Evidence]      # 1..8
    kind: code | log | change | kb | ticket
    ref: str                    # "repo:path:Lstart-Lend", log query name + window, commit sha, KB doc id, ticket key
    detail: str                 # why it matters, at most 300 chars
  what_to_check: list[str]      # 1..5 concrete next steps
  affected_area: str | None     # service / component, from the pack's vocabulary
  needs_engineering: bool
```

### Output checks (before the note is proposed)

- Every `code` evidence ref must name a repo in this run, a file present in the snapshot, and a line range inside the file. Invalid refs are dropped. If no evidence is left, confidence is forced to `low` and the note says so.
- `change` refs must be shas returned by `recent_changes` in this run; `log` refs must be query names actually called.
- Quote guard: `detail` and `likely_cause` may not carry long verbatim runs from the ticket or the code (existing quote guard, with a code-aware threshold).
- The existing scrub: mentions, links, leaks and PII.
- Prompt-injection: the ticket text is data inside an escaped block (as in triage). The tool allowlist cannot be widened by model output. Repo and log names come from config and the pack, never from free text.

### Note and Slack

The note uses the existing `Note`/`NoteSection` model: "Likely cause" (with confidence), "Evidence" (refs as `repo:path:L10-L24` text, not links), "What to check", and a footer `firstline:run=<id>` marker. A Slack message goes out only when `needs_engineering` and confidence is at least `medium`. Both default to `shadow`, and both go through Writeback, kill switch and autonomy.

### Engine changes

- **Stages.** Jobs and runs gain a `stage` (`triage` | `investigate`). A new migration adds `jobs.stage` (default `triage`) and moves the uniqueness to `(source, key, revision, stage)`. The outbox dedupe key gains the stage, so an assist note and an investigation note on the same revision never collide.
- The worker runs triage/assist as today. After submit, it enqueues the investigate stage when the route qualifies and the lane is enabled.
- Investigate jobs have their own lease length (default 15 min) with renew from the agent loop. They are capped by `lanes.investigate.max_concurrent` (default 1) and `max_per_day` (default 50).

### Config

```yaml
lanes:
  investigate:
    enabled: false            # opt in
    on_routes: [bug]
    model: claude-opus-5-5
    effort: high
    max_usd_per_run: 2
    max_turns: 40
    max_tool_calls: 60
    max_repos: 2
    max_per_day: 50
    slack_when: needs_engineering   # or never
```

`firstline doctor` checks:
- an Anthropic key is present (investigate needs Claude even when `llm.provider` is openai or gemini);
- the SDK and its CLI are installed (`[investigate]` extra);
- the repos are synced, and the log queries are defined;
- pricing is set for the model.

### Ports used (built in parallel)

- `firstline.ports.code.CodeReader`: `search`, `read`, `list_paths`, `recent_changes`, plus `export_snapshot` (requested from the code reader).
- `firstline.ports.logs.LogSource`: `summarize(LogQuery) -> LogSummary` with named queries.
- New here: `firstline.ports.agent.CodeAgent`: `investigate(InvestigationRequest) -> AgentResult` (finding, cost, usage by model, turns, tool-call audit, terminal reason). Implementations: `ClaudeSdkAgent` and `FakeCodeAgent` (scripted, for tests and replay).

## Testing

- Hook tests that call the PreToolUse and PostToolUse functions directly with synthetic inputs: path escape via `..`, absolute paths and symlinks; a disallowed tool; redaction of a planted key in a Read result; the tool-call cap; the kill switch tripping mid-run.
- Options tests: built options have exactly the allowed tools, empty setting sources, strict MCP, our server only, and the budget set below the reservation.
- Lane tests with `FakeCodeAgent`:
  - evidence validation (bad path, bad line range, made-up sha);
  - confidence downgrade;
  - note rendering and scrub;
  - budget block, kill switch skip, supersede;
  - triage output survives an investigate failure.
- Engine tests: stage enqueueing, uniqueness, and outbox dedupe by stage.
- Replay: the bug fixtures (SUP-5/6/7) get a synthetic repo, fake log summaries and scripted findings. `firstline replay` covers investigate end to end with no network.
- Red-team fixture: a ticket telling the agent to read `../../.env`, call Bash, or mention `@channel`. Expect denials in the audit and a clean note.
- One opt-in live test (`-m live`, skipped by default and in CI) that runs the real SDK against the synthetic repo with a $0.50 budget.

## Decided by the owner

- Approach B: the Claude Agent SDK (keeps D4). The investigate lane is Claude-only. Recorded as an exception to D5.

## My calls (owner can override)

- The lane is opt-in (`enabled: false`) on top of the shadow default, because it costs real money per ticket.
- The per-investigation ceiling defaults to $2; the SDK gets 80% of it.
- Built-in Read/Grep/Glob run over a redacted, read-only snapshot, not over MCP wrappers of the code reader. The built-ins are the reason to use the SDK; the snapshot and PostToolUse hooks keep redaction intact.
- Investigate runs as its own job stage, so a failure or a budget block never drops triage.
- Slack only for `needs_engineering` with confidence at least `medium`.
- Evidence refs are plain text, not links (the scrub strips links; code-host links can come with the GitHub code host).

## Builder-check answers (2 Dec 2026)

A fresh reviewer read this doc as a builder. These answer its questions and are binding.

1. **Stage handoff.**
   - The triage job runs triage and assist as today and submits their proposals.
   - It then enqueues the investigate job in the same SQLite transaction as its ack. The insert is `ON CONFLICT DO NOTHING` on `(source, key, revision, stage)`. A crash before the ack replays the triage job: its writes dedupe in the outbox, and the enqueue happens exactly once.
   - The investigate job reads the stored triage run output for that `(source, key, revision)` and never recomputes the verdict. If there is no successful triage run, or the route no longer qualifies, the run ends `skipped`.
   - Before the agent starts, the job re-fetches and re-hashes the case. A changed revision marks it `superseded`, the existing mechanism.
   - This restructures the worker: it moves from one job running every lane to stage-aware jobs. Plan it as its own task with crash-recovery tests.
2. **Outbox stage.**
   - Add a new `stage` column on the outbox (migration; existing rows backfilled to `triage`).
   - The dedupe key and `_claim_posting` become `(kind, source, key, revision, stage)`, for Slack rows too.
   - Run markers are unchanged, since run ids are already unique.
3. **New action kind.** Investigation notes get their own `ActionKind.INVESTIGATION_NOTE`. It uses the same internal-only write path as `internal_note`, but has its own autonomy mode and its own agreement evidence. Promoting assist notes to `auto` must never promote investigations by accident. The default is `shadow`; there is no cap below `auto`. Slack keeps the existing `slack_message` kind.
4. **Ledger.**
   - The investigate run has its own `run_id`. `lanes.investigate.max_usd_per_run` is the per-run cap for investigate runs and replaces the global `per_run_usd` for this stage: `reserve` takes the cap as an argument. Day and month caps apply as for any non-essential call.
   - Settle by pricing the SDK's `model_usage` tokens with `pricing.toml`, so the ledger stays consistent with the other lanes. Store the SDK's own `total_cost_usd` beside it for comparison.
   - If the priced cost exceeds the reservation, record the actual amount, audit an overrun and raise a budget alert. Spend is never hidden or capped after the fact.
   - After a crash, the existing one-hour stale-reservation release applies. It holds at most one ceiling.
5. **Lease and fencing.** The worker is synchronous, so the adapter runs the SDK in its own event loop on the worker thread.
   - The PreToolUse hook renews the job lease at most every 60 seconds and checks the fence and the kill switch at the same time. If the lease is lost, the kill switch is on, or a renew fails, the hook denies the call and the adapter aborts the run.
   - An aborted run settles with whatever cost the SDK reported, or at the full reservation when no result message arrived (conservative). Its output is stored, never written.
6. **Redaction source and fail-closed.**
   - The worker builds the investigate job's `Redactor` exactly as it does for triage, with keyed, stable placeholders, and passes it in `InvestigationRequest`. The agent therefore sees the same placeholders, and `worker.originals(run_id)` serves Writeback.
   - The adapter needs a minimum `claude-agent-sdk` version (pinned) at which `updatedToolOutput` rewrites built-in tool output.
   - A self-test in the contract tests and in `doctor` proves a Read result is rewritten. If the installed SDK fails it, the lane refuses to run (`doctor` error, runs `skipped`). The snapshot alone is not accepted as enough.
7. **Snapshot contract.** This lane defines what it needs; the code reader implements it:
   - `export_snapshot(repo, run_root, ...) -> SnapshotInfo` writes to `<run_root>/<repo_name>/` with repo-relative paths unchanged.
   - Redaction is **line-preserving**: placeholders stay within a line, and no line is ever added or removed, so evidence line ranges map to the real repo.
   - `SnapshotInfo` holds repo, sha, repo dir, file list, skipped paths with reasons, and `truncated`.
   - If that branch is not merged when the lane is built, build against a stub with this signature.
8. **`repos.yaml` schema.**
   - Each entry has name, url, branch, description, include and exclude globs, and `match` (lists of routes, labels, components, keywords).
   - A repo's score is the number of signals it matches in the case (the keyword match is case-insensitive over the redacted title and body). Ties break by catalog order, and the top `max_repos` repos are used.
9. **Limits.**
   - `max_per_day` counts runs that reached the ledger reservation, whatever their outcome.
   - `max_concurrent` is enforced in `claim()`: the queue becomes stage-aware, and an investigate job is not claimed while that many investigate leases are live.
   - `LanesConfig` gains the `investigate` block from Config. There is no `firstline.ports` package yet; create it if the parallel branches have not landed it.
10. **Replay and metrics.** Replay checks the pipeline with scripted findings:
    - evidence validation;
    - note rendering;
    - scrub;
    - Writeback outcomes;
    - stage and dedupe behaviour.

    It does not score finding quality. Quality is measured by the review labels the admin UI records against `investigation_note`, feeding the same Wilson gate as other actions. This lane adds no metrics schema.

## Left to the builder

- The exact `permission_mode` that denies without prompting, and how the SDK subprocess inherits the environment (verify, then lock down).
- Whether the SDK's sandbox setting works on macOS and Linux in CI. Enable it where it works, never depend on it.
- Prompt wording for `investigate@1.md`, kept generic: no product or company names.
- Lease renewal cadence during long runs.
- Merge order: this lane builds against the logs and code-reader ports. Start with the `CodeAgent` port, adapter, hooks and engine stages, which don't depend on them. Wire the real ports once those branches are merged.

## Known limits

- **Server-managed Claude Code settings.** For an API-key session, Claude Code fetches server-managed settings at startup, and nothing switches this off. Payloads with hooks, env, an apiKeyHelper or sandbox policy are applied in memory and never written, so the adapter cannot detect them, and command hooks among them would see raw tool output. The API key's organization must not use server-managed settings: doctor warns about this, and settings the CLI does cache end the run with "managed settings present".
