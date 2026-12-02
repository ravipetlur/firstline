## What this changes

<!-- One change per pull request. Link the issue if there is one. -->

## Safety impact

<!-- Does this touch writes, redaction, autonomy, budget, the kill switch or the investigate
agent's tools? If yes, say how you tested that it still holds. If no, say "none". -->

## Checklist

- [ ] Tests written first, and `uv run pytest -q` passes
- [ ] `uv run ruff check .`, `uv run ruff format --check .`, `uv run pyright` and `uv run lint-imports` pass
- [ ] Synthetic data only: no real tickets, customer names, internal URLs or secrets
- [ ] New actions default to `shadow`; every write goes through Writeback
- [ ] Docs updated (README, `firstline.example.yaml`) if behavior or config changed
