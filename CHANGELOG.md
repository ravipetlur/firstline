# Changelog

Firstline is pre-1.0: the config format and interfaces may change between releases.

## Unreleased

### v0.5: fix lane

- Fix lane (opt-in, `lanes.fix`): for bugs an investigation is confident about, Firstline drafts
  a fix spec, a named approver approves it, an agent builds the change on redacted code with
  tests in a network-off Docker or Podman container, and a draft PR opens from the bot's
  fork. Shadow by default. Per-repo `fix:` blocks in `repos.yaml` set the image and the test
  command.
- `ui.users`: a login token per person, so approvals are audited under a name. Approving
  needs a name listed in `lanes.fix.approvers`. The shared `ui.auth_token` can review but
  never approve.
- `draft_pr` is no longer capped at `shadow`. It can reach `suggest` (an approver clicks "Open
  draft PR") and `auto` (needs the agreement bar).
- `firstline run --stages`: work only the listed job stages, so the fix lane can run in its
  own process.
- The job queue can now defer a job ("retry later") without spending an attempt, for waits
  such as the kill switch, a spend cap or a source outage.
- A fourth replay, `evals/fixtures/replay-fix.yaml`, runs the fix lane end to end.

## 0.0.1 (unreleased): first public release

### Phase 0: foundations

- Intake from Jira with per-revision jobs in a SQLite queue (leases, fencing, dead letter).
- Triage (route, priority, labels, similar tickets) with a rules-only fallback, and assist
  (an internal note for the support agent).
- One Writeback module for every write: internal notes only, the autonomy ladder
  (`off → shadow → suggest → auto`) defaulting to `shadow`, the kill switch, and a check that
  the ticket hasn't changed since the proposal.
- Redaction before every model call and scrub after; Anthropic, OpenAI (and compatible
  servers) and Gemini providers.
- Spend reservations against per-run, daily and monthly caps; pricing that fails closed.
- `firstline replay`: a deterministic end-to-end run over synthetic tickets.
- CLI: `init`, `doctor`, `run`, `kill`, `requeue-dead`, `replay`.

### Phase 1: investigate

- Investigate lane (opt-in): a read-only agent on the Claude Agent SDK reads redacted code
  snapshots and runs named log queries, then writes up the likely cause with cited evidence.
- Log summaries through operator-defined named queries: Grafana Loki, Datadog and
  Elasticsearch.
- Read-only code reader over local git mirrors (`firstline code sync`).
- GitHub Issues as a read-only ticket source (results go to Slack).
- Admin UI (`firstline ui`): Review Inbox, ticket timeline, autonomy with a promotion gate,
  metrics and spend.
