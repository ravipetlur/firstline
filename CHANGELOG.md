# Changelog

Firstline is pre-1.0: the config format and interfaces may change between releases.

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
