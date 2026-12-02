# Phase 1 admin UI: design

> **Design history.** This is the design spec this part of Firstline was built from, kept as a record. The code and the README are the source of truth.

Status: approved Phase 1 scope (2 Dec 2026). Visual source of truth: `DESIGN.md`. Safety model: `docs/PLAN.md` section 4.

## Goal

A server-rendered, keyboard-first admin UI, `firstline ui`, with five views:

- the Review Inbox;
- Tickets, with the ticket timeline;
- Autonomy, which includes the kill switch panel;
- Metrics;
- Spend.

Every page also has the `⌘K` command bar, `G`+letter shortcuts and the status strip. The UI reads the SQLite store. It writes exactly three things, all audited:

- review labels;
- autonomy modes, as settings;
- the kill switch, as a setting.

## Stack

- Starlette, Jinja2 templates and uvicorn, shipped as the new `[ui]` extra.
- Vanilla JavaScript in one static file, with no build step and no htmx. The interactions are few: keys, the palette and the stamp. The inbox renders every queued proposal's detail into the page (at most 100), so `J`/`K` never wait on the network.
- Fonts are vendored as woff2 (latin and latin-ext), with each font's OFL license next to the files. No third-party requests are made.

## Data

New migration `003_ui_reviews.sql`:

| Table | Columns | Notes |
|---|---|---|
| `reviews` | `id`, `outbox_id` → `outbox.id`, `kind`, `label` (`useful`/`wrong`), `reason`, `reviewer`, `created_at` | Append-only. The **latest label per outbox row** counts, so a relabel corrects and is not double-counted. Each label is also audited as `review.label` |
| `case_snapshots` | `source`, `key`, `revision` (PK), `title`, `excerpt`, `withheld`, `created_at` | Written by the worker right after redaction: the **redacted** title (≤200 chars) and body excerpt (≤600 chars). If scrub finds a `leak:` or `pii:` violation, both are blank and `withheld='scrub'` |

Reviewable proposals are `outbox` rows whose outcome is `shadowed` or `suggested`. The Inbox queue holds those that have no label yet, oldest first.

## Autonomy in settings (the change to Writeback)

Phase 0's `Writeback` read the kill switch from settings but took autonomy modes from the config dict. Now:

- `SettingsStore.autonomy_mode(kind, default)` returns the `autonomy.<kind>` setting if one is set, otherwise the config default.
- An invalid value or an unreadable store reads as `min(default, shadow)`, which fails closed.
- `Writeback` calls it at write time for each proposal. Caps still apply afterwards through `effective_mode`.
- `Writeback` gets `config_kill_switch`, so `safety.kill_switch: true` in YAML still caps settings overrides at shadow.
- `SettingsStore.set_autonomy` refuses any mode above the kind's cap. It audits `settings.set` and `autonomy.set {kind, from, to, evidence}`.
- `firstline doctor` shows the settings column.

## Promotion gate

- Agreement for an action kind = useful / (useful + wrong), counting the latest label per proposal.
- Evidence is the **Wilson lower bound** at 95% confidence (z = 1.959963984540054).
- Promotion to `auto` is allowed only when `reviews > 0` and `lower_bound >= bar`. Bars come from config, `promotion.bars`, with these defaults:
  - internal_note 0.80 (PLAN R17, a low bar);
  - slack_message 0.85;
  - field_suggestion 0.90;
  - draft_pr 0.95.
- The UI cannot edit bars. An operator who could lower the bar from the same screen would make the gate meaningless.
- `off`, `shadow` and `suggest` need no gate. Caps always apply.
- A refusal says why in plain words. Lower bounds are shown rounded down to one decimal, so a value just under the bar never displays as equal to it.

## Security

- **Binding.** `firstline ui` binds 127.0.0.1 by default. Binding to a non-loopback host is refused unless `ui.auth_token: env:NAME` is configured and resolves.
- **Local mode (no token).** Every request's `Host` header must be loopback (`localhost`, `127.x`, `::1`). This blocks DNS rebinding.
- **Token mode.**
  - `/login` takes the token plus a reviewer name and sets a signed `HttpOnly` `SameSite=Strict` session cookie. HMAC-SHA256 uses a per-process secret, so sessions end on restart.
  - Scripts may send `Authorization: Bearer <token>` instead.
- **CSRF.** Every POST must carry the `fl_csrf` cookie value, as form field `csrf` or header `X-CSRF-Token`, compared in constant time. POSTs with `Sec-Fetch-Site: cross-site`, or with an `Origin` that does not match `Host`, are rejected. Requests that carry a valid bearer token are exempt.
- **Reviewer identity.** The reviewer is the name in the session cookie. The default is `--reviewer`, or the OS login name. It is validated as `[A-Za-z0-9._-]{1,32}` and can be changed from `⌘K`.
- **Audit actors.** Audit actors for UI writes are `ui:<name>`. The strip shows the bare name.

## Boundaries (import-linter)

- `ui-boundary`: `firstline.ui` may not import any of these:
  - `firstline.connectors`;
  - `firstline.llm`;
  - `firstline.actions.writeback`;
  - `firstline.app`, `firstline.engine`, `firstline.lanes`;
  - `firstline.replay`, `firstline.tools`, `firstline.cli`.

  It reads the ledger with SQL and uses only `firstline.store`, `firstline.config`, `firstline.autonomy`, `firstline.eval` and `firstline.clock`.
- `web-framework`: only `firstline.ui` may import `starlette`, `jinja2` or `uvicorn`. This keeps the core installable without the extra.

## Views

| View | Route | Content |
|---|---|---|
| Review Inbox | `/inbox` | <ul><li>Speedrun HUD: `reviewed / total · m:ss` and a pace line from the reviewer's previous session (sessions are labels with gaps of 15 minutes or less).</li><li>Two panes: the queue and the detail (redacted excerpt, proposal as written, similar tickets, cost).</li><li>Action bar: `1` useful, `2` wrong (optional reason), `E` reason, `S` skip, `J`/`K` move, `F` focus.</li><li>Stamp on mark.</li><li>Receipt when cleared: `Cleared N in m:ss · P% useful · $X spent` with Copy.</li></ul> |
| Tickets | `/tickets`, `/tickets/{source}/{key}` | <ul><li>A list of cases.</li><li>The timeline per revision: received → redacted → each lane run (verdict or note) → proposals with mode and Writeback outcome → ledger rows → review labels, each with time and cost in mono.</li></ul> |
| Autonomy | `/autonomy` | <ul><li>One row per action kind: the four-square ladder, the stage label and evidence (`agreement 94% · lower bound 89.8% · 212 reviews · bar 90%`).</li><li>Mode buttons. A mode above the cap is disabled with the reason; `AUTO` is disabled with the gate reason.</li><li>Shows where the mode comes from: firstline.yaml, or the UI with who and when.</li><li>Large kill switch panel.</li></ul> |
| Metrics | `/metrics` | <ul><li>Evidence per kind.</li><li>Labels by reviewer.</li><li>Recent "wrong" reasons.</li></ul> |
| Spend | `/spend` | <ul><li>Today against `per_day_usd`, month against `per_month_usd`, and `per_run_usd` noted.</li><li>Ledger by day (30 days), by lane and by model.</li><li>Settled rows count `actual_usd` and open reservations count `est_usd`, as `Ledger` does.</li></ul> |

The **status strip**, 28px at the bottom of every page, shows:

- the effective mode per kind;
- spend today against the cap;
- engine queue depth and review queue depth;
- last intake (when an intake cursor last moved);
- the kill switch at the right.

Kill switch behaviour:

- **Engage:** a click, or holding `Shift+Esc` for one second.
- **When engaged:** a hazard-tape border, every proposal drawn with the shadow look, and `KILLED 14:02 by maya · nothing is being written`.
- **Resume:** a dialog where you type `resume`. The server also checks this.
- **Config switch:** if the switch is on in config, the UI says so and cannot resume.

## Judgment calls

1. **Snapshots.** The worker stores a redacted, leak-checked title and excerpt. Otherwise the inbox could not show a title or excerpt, and the UI may not call connectors.
2. **E key.** `E` edits the label's reason. Editing note text would need a write path through Writeback, which is out of scope.
3. **Gate timing.** The gate is checked when a mode changes. An action already at `auto` whose lower bound later drops below the bar is flagged on Autonomy and Metrics, but not auto-demoted.
4. **Agreement scope.** Agreement counts all labels for a kind, not just those for the current prompt tag (a follow-up).
5. **Session timing.** The session timer starts at the reviewer's first label in the session; the receipt duration is first to last label.
6. **Times.** Times render as `<time>` in UTC, and the browser shows them in local time.
7. **Fonts.** Only the latin and latin-ext subsets are vendored. `⌘` falls back to the system font.
