# Contributing to Firstline

Thanks for helping. Firstline is early (alpha), so issues that describe how your support
queue works, which tools you use and where Firstline gets in the way are as valuable as code.

## Getting started

Needs [uv](https://docs.astral.sh/uv/), Python 3.12+ and git.

```sh
git clone https://github.com/ravipetlur/firstline.git
cd firstline
uv sync --all-packages --all-extras
uv run pytest -q
```

Before you open a pull request, run everything CI runs:

```sh
uv run pytest -q
uv run ruff check . && uv run ruff format --check .
uv run pyright
uv run lint-imports
uv run firstline replay evals/fixtures/tickets --config firstline.example.yaml \
    --script evals/fixtures/fake_responses.yaml
uv run firstline replay evals/fixtures/github --config firstline.example.yaml \
    --script evals/fixtures/github_responses.yaml
uv run firstline replay evals/fixtures/tickets --config evals/fixtures/replay-investigate.yaml \
    --script evals/fixtures/fake_responses.yaml
uv run firstline replay evals/fixtures/tickets --config evals/fixtures/replay-fix.yaml \
    --script evals/fixtures/fake_responses.yaml
uv run firstline replay evals/fixtures/tickets --config evals/fixtures/replay-local.yaml \
    --script evals/fixtures/fake_responses.yaml
```

## Ground rules

Firstline is trusted with customer tickets, code and logs. These rules are what make that
trust reasonable, and changes that weaken them won't be merged:

1. **Shadow first.** Every new action defaults to `shadow` and gets an entry in the autonomy
   table. Nothing goes to `auto` without the review-agreement gate.
2. **One writer.** Every external write goes through `actions.writeback`. Writes are
   internal notes, Slack messages and draft PRs from the bot's fork; the bot never merges.
   The import contracts in `.importlinter` enforce the boundaries; if a contract blocks your
   change, change the design, not the contract.
3. **Read-only data.** Logs and data are reached only through operator-defined named queries.
   Code is read from redacted snapshots of local mirrors.
4. **Redact, then scrub.** Text is redacted before every model call and scrubbed after it, for
   every provider.
5. **Synthetic data only.** No real tickets, customer or company names, internal URLs or real
   secrets anywhere, fixtures included. Use `example.com` and `acme.example`. If a test needs a
   realistic fake secret, allowlist that exact value in `.gitleaks.toml`.
6. **No network in tests.** Tests run with sockets disabled. Anything that calls a real vendor
   API is marked `live` and deselected by default.
7. **Released prompts are immutable.** To change `triage@1`, add `triage@2`; `prompts/LOCK.json`
   pins the content hashes.
8. **Migrations are append-only.** Add a new numbered file in `store/migrations/`; never edit
   one that has shipped.
9. **The UI follows [DESIGN.md](DESIGN.md).** Read it before changing templates or CSS.

## Adding a connector

Connectors are the best first contribution. Look at an existing one of the same kind:

- ticket sources: `connectors/jira/` and `connectors/github/`;
- log backends: `connectors/logs/` (one module per backend, behind the `LogSource` port);
- notifiers: `connectors/slack.py`;
- code host (forks and draft PRs for the fix lane): `connectors/github/code.py`.

A new connector needs typed config in `config.py`, fixtures built from synthetic data, tests
that mock the vendor's HTTP API (`respx`), and a `firstline doctor` check. Vendor SDKs, if you
need one, go behind an optional extra in `packages/firstline/pyproject.toml`.

## Pull requests

- Keep each pull request to one change, with tests written first.
- Say in the description whether it touches the safety model (writes, redaction, autonomy,
  budget, `code_agent`, the agent's tools, including the local loop's) and how you tested that.
- For a larger change, open an issue first so we can agree on the approach. The specs and
  plans in [docs/design-history](docs/design-history/) show the level of detail that helps.

## Reporting security issues

Please don't open a public issue; follow [SECURITY.md](SECURITY.md).

## License

By contributing, you agree that your contributions are licensed under the
[Apache License 2.0](LICENSE), the same as the project.
