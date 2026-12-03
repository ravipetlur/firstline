"""The Firstline admin UI (the optional `[ui]` extra).

Server-rendered Starlette + Jinja2 pages over the SQLite store. The UI reads the store and
writes only review labels, autonomy settings, the kill switch and fix approvals (a spec's
decision and its queued job, an "Open draft PR" click), all audited. It never reaches
connectors, the LLM, the engine or Writeback (import-linter `ui-boundary`).

This package `__init__` imports nothing, so `firstline.ui.net` (stdlib only) stays importable
when the extra is not installed.
"""
