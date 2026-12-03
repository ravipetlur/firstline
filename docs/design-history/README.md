# Design history

The design specs and implementation plans Firstline was built from, kept as a public record
of what was decided and why. They describe intent at the time they were written. The code,
the [README](../../README.md) and the [plan](../PLAN.md) are the source of truth; where these
documents disagree with the code, the code wins.

Firstline is built with AI coding agents: a spec is written and reviewed, a plan breaks it
into test-first tasks, and each task is implemented and reviewed before the next starts.
That is why the plans are so explicit about file names, signatures and tests.

## Specs

| Spec | What it decides |
| --- | --- |
| [Investigate lane](specs/2026-12-02-investigate-lane-design.md) | Ticket to likely cause, from code and logs, on the Claude Agent SDK |
| [Code reader](specs/2026-12-02-code-reader-design.md) | Read-only, redacted access to local git mirrors |
| [Log summaries](specs/2026-12-02-phase1-log-summaries-design.md) | The `LogSource` port, named queries, and Loki, Datadog and Elasticsearch backends |
| [GitHub Issues source](specs/2026-12-02-github-issues-source-design.md) | GitHub Issues as a read-only ticket source |
| [Admin UI](specs/2026-12-02-phase1-admin-ui-design.md) | Review Inbox, ticket timeline, autonomy, metrics and spend |
| [Fix lane](specs/2026-12-03-fix-lane-design.md) | An approved fix spec, built in redacted code with tests in a network-off container, ending in a draft PR from the bot's fork |
| [Firstline's own agent loop](specs/2026-12-03-agent-loop-design.md) | The default `local` code agent on Claude, OpenAI or Gemini, inside the same guards as the Claude Agent SDK backend |

## Plans

| Plan | Phase |
| --- | --- |
| [Foundations](plans/2026-12-01-phase-0-foundations.md) | Phase 0: intake, triage, assist, Writeback, budget, replay |
| [Investigate lane](plans/2026-12-02-phase-1-investigate.md) | Phase 1 |
| [Code reader](plans/2026-12-02-phase-1-code-reader.md) | Phase 1 |
| [Log summaries](plans/2026-12-02-phase1-log-summaries.md) | Phase 1 |
| [GitHub Issues source](plans/2026-12-02-phase-1-github-issues-source.md) | Phase 1 |
| [Admin UI](plans/2026-12-02-phase1-admin-ui.md) | Phase 1 |
| [Fix lane](plans/2026-12-03-fix-lane.md) | v0.5 |
| [Agent loop](plans/2026-12-03-agent-loop.md) | v0.5 |
