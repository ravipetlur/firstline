# Prior art

Moved out of the plan ([PLAN.md](PLAN.md), section 9) before the first public release.

Surveyed Dec 2026. Star counts are rough. Rows marked (*) were not re-verified and should be checked before quoting.

**Finding:** no open-source project covers the whole loop of support ticket → log and code investigation → spec → draft PR → Slack. AI SRE agents investigate but stop at a root-cause write-up. Coding agents write code but cannot see production signals. The commercial Jira→PR agents (e.g. Atlassian Rovo, Glean) are closed source. Firstline fills that gap.

| Project | What it does | License | Borrow | Gap vs Firstline |
| --- | --- | --- | --- | --- |
| **HolmesGPT** (CNCF Sandbox) | Agentic RCA over alerts and k8s, with read-only tools for Prometheus, Loki, Datadog, OpenSearch | Apache-2.0, Python | Toolsets declared in YAML, runbooks matched to symptoms, an eval harness built on recorded tool outputs | Starts from alerts, not tickets. No code reading, no PR |
| **K8sGPT** (CNCF Sandbox) | Rule-based cluster analyzers, then an LLM explains what they found | Apache-2.0, Go | Deterministic checks first and the LLM second; analyzers as plugins; redaction before the LLM | Kubernetes only |
| **OpenSRE** | Self-hosted framework for AI SRE agents | Apache-2.0, Python (alpha) | Integrations reuse vendor MCP servers; user-defined investigation workflows | Starts from incidents. No fix PR |
| **Robusta classic** | Enriches Prometheus alerts and routes them | MIT, Python | Trigger→action playbooks; "sinks" as a notifier abstraction | No LLM in the classic engine |
| **Keep** (now part of Elastic) | AIOps alert hub with two-way ticket sync | MIT core | Declarative YAML workflows (trigger → steps → actions); provider catalog | AI features are enterprise-only. No code work |
| **OpenHands resolver** | A labeled issue becomes a draft PR, built in a sandbox, with a comment back on the issue | MIT (except `enterprise/`), Python | Sandboxed Docker runtime; draft PR on success and branch on failure; always report back on the source | GitHub issues only. Blind to logs and observability |
| **SWE-agent / mini-swe-agent** | Research coding agents (SWE-bench) | MIT, Python | Agent-computer interface design; SWE-bench-style replay evals | No ticketing, Slack or ops data |
| **Aider** | Terminal pair programmer | Apache-2.0, Python | **Repo map**: a tree-sitter symbol graph ranked to fit the context window | Interactive, not a service |
| **Sweep** | "AI junior dev": issue to PR | Python, dormant since 2024 | Revising the plan from PR review comments | Abandoned. A warning about over-scoping |
| **Chatwoot Captain** | Helpdesk AI drafts for customer replies | MIT core; Captain may be in `enterprise/` (check) | Drafts that need human approval; a KB built from resolved conversations | Customer-facing. No engineering work |
| **n8n / Dify** | Low-code workflows and LLM apps | Fair-code / modified Apache (not OSI) | Node catalog; credential vault | Glue code, not an agent. Licenses limit reuse |
| **Vendor MCP servers** (GitHub, Grafana, Sentry, Atlassian, Datadog) | Tool servers maintained by each vendor | Mostly MIT / Apache | Read connectors for free | Tools only, no orchestration or safety |
| **Backstage*** | Developer portal and service catalog | Apache-2.0, TS | Catalog lookup (component → owner, repo, logs, runbook) to route a ticket to its code | Metadata only |
| **Airbyte connectors*** | Low-code declarative connectors | MIT connectors | Connector manifests and certification test suites | Bulk data movement, not an agent |

## What we take from them

1. **HolmesGPT: YAML toolsets, runbooks and recorded-fixture evals.** Log and observability tools are declared in YAML wherever an HTTP call is enough. A `runbooks/` folder in the context pack matches symptoms to investigation steps. `evals/` replays recorded tool outputs, so investigations can be regression-tested without live Datadog or Loki.
2. **OpenHands resolver: the draft-PR leg.** The build step runs in a sandboxed container. Success opens a draft PR; failure pushes a branch and explains why. Either way the result goes back on the ticket. Answers open question 4: plug in an existing coding agent as an optional `CodeAgent` backend (OpenHands, Claude Agent SDK) next to our own loop, rather than writing yet another one.
3. **Keep / Robusta: declarative routing.** Routing and notification rules (`routing.yaml`: trigger → conditions → actions) stay out of the prompts, where they can be read and reviewed. Notifiers follow the "sinks" pattern.
4. **MCP-first reads.** Prefer vendor MCP servers for read tools, scoped read-only. Writes go through native, guarded connectors. This confirms the split in section 4.
5. **Aider and K8sGPT: cheap context, deterministic first.** Build a repo map before the investigate and fix lanes read any code. Run deterministic checks (known error signatures, recent deploys, rule-based routing) before the model, and let the model explain the results. Replay historical tickets that have known fix PRs (SWE-bench style) to score the `fix` lane offline.

Sources: cncf.io/projects/holmesgpt, github.com/HolmesGPT/holmesgpt, github.com/k8sgpt-ai/k8sgpt, github.com/Tracer-Cloud/opensre, github.com/robusta-dev/robusta, github.com/keephq/keep, elastic.co blog on Keep, pypi.org/project/openhands-resolver, github.com/SWE-agent, github.com/sweepai/sweep, github.com/chatwoot/chatwoot, docs.n8n.io (license), grafana.com (mcp-grafana).
