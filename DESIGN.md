# Design System: Firstline

## Product Context
- **What this is:** The admin web UI for Firstline, a self-hosted open-source support engineer agent. It shows what the agent proposed on each ticket, lets people review it fast, and controls how much the agent is allowed to do.
- **Who it's for:** Support leads (all day, in the Review Inbox) and engineering managers (Autonomy, Metrics, Spend). They keep it open next to Jira, Zendesk or GitHub.
- **Space:** Support tooling and devtools. Peers people will compare it to: Linear, Plain, Pylon, Sentry, Vercel, Raycast.
- **Project type:** Web app, keyboard-first, data-dense.
- **The one thing to remember:** "Fast, keyboard-first. I cleared 40 tickets in 5 minutes."

## Aesthetic Direction
- **Direction:** Precision instrument. Crisp graphite neutrals, ink-on-paper contrast, one accent, data set in mono. Built by a small team that cares, not by a procurement committee.
- **Decoration level:** Minimal. The only texture in the product is the diagonal hatching that marks shadow-mode output.
- **Mood:** Quick, exact, a little playful in the moments that earn it (the speedrun timer, the review stamp, the receipt). Never cute, never corporate.
- **Not this:** sidebar-plus-cards admin templates, Zendesk-style blue dashboards, purple gradients, warm cream backgrounds, emoji section markers, uniform rounded cards with shadows.
- **Reference points:** Linear (keyboard density), Raycast (command bar), Vercel (type and restraint), game HUDs (status strip, split timer).

## Signature Elements
1. **Keycaps everywhere.** Every action shows its key as a small mono keycap chip (`J` `K` `1` `2` `E` `⌘K`). If an action has no key, ask why.
2. **Speedrun HUD.** The Review Inbox header shows progress and time in large Bricolage figures: `37 / 40 · 4:51`, plus a thin pace line for the reviewer's last session. Clearing the queue shows a receipt: `Cleared 40 in 5:02 · 91% useful · $0.84 spent`, with a Copy button for Slack.
3. **Autonomy as print stages.** The four modes are drawn, not color-coded:
   | Mode | Look | Label |
   |---|---|---|
   | off | not shown; a faint struck-through mode name in settings | `OFF` |
   | shadow | dashed 1px outline, 45° hatching at 6% ink, content at 60% opacity | `SHADOW · not written` |
   | suggest | solid 1px ink outline, 3px accent tab on the left edge | `SUGGEST · needs you` |
   | auto | solid ink fill, text reversed to the background color | `AUTO · written` |
   On the Autonomy screen each action's ladder is four squares (off → shadow → suggest → auto) that fill left to right, with the evidence beside it in mono: `agreement 94% · 212 reviews · bar 90%`.
4. **No sidebar.** Navigation is the `⌘K` command bar plus `G` then a letter (`G I` inbox, `G T` tickets, `G A` autonomy, `G M` metrics, `G S` spend). A slim top bar holds the product mark, the current view name and `⌘K`. A 28px **status strip** is fixed to the bottom of every screen: mode summary, live spend meter (today vs cap), queue depth, sync age, kill switch.
5. **Kill switch owns hazard yellow.** Hazard yellow appears nowhere else. The switch lives at the right end of the status strip. Engaging it (click, or hold `Shift+Esc` for one second) wraps the viewport in a 6px black-and-yellow hazard-tape border, turns every proposal into the shadow look, and sets the strip to `KILLED 14:02 by maya · nothing is being written`. Resuming takes a second, deliberate step: type `resume`.

## Typography
- **Display (headings, big numbers, the speedrun counter):** Bricolage Grotesque, 600–700, tight tracking (-0.02em). Used sparingly: view titles, counters, the receipt.
- **UI and body:** Schibsted Grotesk, 400/500/600. Sharp, compact, with more character than the usual neutral grotesques.
- **Mono (keys, ticket IDs, costs, timers, evidence, code):** Geist Mono, 400/500, `font-variant-numeric: tabular-nums` wherever digits align.
- **Loading:** Google Fonts: `https://fonts.googleapis.com/css2?family=Bricolage+Grotesque:opsz,wght@12..96,500..700&family=Schibsted+Grotesk:wght@400..700&family=Geist+Mono:wght@400..600&display=swap`. Self-host the same files in the shipped app (no third-party font requests from a self-hosted tool). Fallbacks: `ui-sans-serif, system-ui, sans-serif` and `ui-monospace, SFMono-Regular, Menlo, monospace`.
- **Scale (px / line-height):** 11/16 mono caption · 12/16 label (uppercase, +0.06em) · 13/20 body (base) · 14/20 emphasis · 16/24 section title · 20/28 view title · 32/36 stat · 56/56 speedrun counter.

## Color
- **Approach:** Restrained. Ink, graphite and one accent. Semantic colors appear only for review outcomes and health. Hazard yellow is reserved for the kill switch.

| Token | Light | Dark | Use |
|---|---|---|---|
| `--bg` | `#F6F7F9` | `#0C0E11` | app background |
| `--surface` | `#FFFFFF` | `#14171C` | panes, rows, inputs |
| `--surface-2` | `#EEF0F3` | `#1B1F25` | hover, selected row, status strip |
| `--ink` | `#101318` | `#E8EBF0` | primary text, auto fill |
| `--muted` | `#5D6470` | `#8B93A1` | secondary text |
| `--rule` | `#E1E4E9` | `#262B33` | 1px dividers, outlines |
| `--accent` | `#D61F69` | `#FF5C9A` | focus ring, selection, suggest tab, primary button, timer pace line |
| `--useful` | `#0B8F78` | `#33D1B0` | "useful" verdicts, healthy |
| `--wrong` | `#D93D2B` | `#FF6B57` | "wrong" verdicts, errors |
| `--warn` | `#B26B00` | `#F0A73A` | near a cap, stale sync |
| `--hazard` | `#FFD400` | `#FFD84D` | kill switch only |
| `--hazard-ink` | `#111111` | `#111111` | text and stripes on hazard |

- **Dark mode:** designed alongside light, not inverted. Surfaces step up in lightness; accent and semantic colors are brighter and slightly less saturated so they hold contrast on dark. Default follows the OS; a toggle in `⌘K`.
- **Contrast:** body text ≥ 4.5:1 on its surface in both themes; the accent on white is used for UI elements and large text, not small body copy.

## Spacing
- **Base unit:** 4px.
- **Density:** Compact. Inbox rows 32px; table rows 28px; status strip 28px; top bar 44px.
- **Scale:** 2xs 2 · xs 4 · sm 8 · md 12 · lg 16 · xl 24 · 2xl 32 · 3xl 48.

## Layout
- **Approach:** Grid-disciplined app shell, no sidebar.
- **Review Inbox:** two panes. Left: queue list (ticket key, title, lane, mode stage, age, one-line proposal), 380–440px wide. Right: the selected proposal with the redacted ticket excerpt, the note or suggestion as it would be written, evidence (similar tickets, KB hits), cost, and the action bar (`1 Useful` `2 Wrong` `E Edit` `S Skip`). `F` toggles focus mode: one proposal at a time, full width.
- **Ticket timeline:** single column, max 880px: received → redacted → lanes → proposals → writeback outcome, each a row with time and cost in mono.
- **Autonomy:** one row per action kind with the four-square ladder, evidence and a switch; the kill switch also appears here as a large panel.
- **Breakpoints:** ≥1100px two panes; 720–1099px list with the detail as an overlay; <720px single column (read and mark; no bulk triage on phones).
- **Border radius:** 2px chips and keycaps, 4px inputs and buttons, 6px panes and overlays. Tables and the status strip are square.
- **Elevation:** no drop shadows on content. Overlays (⌘K, dialogs) get one soft shadow and a 1px rule.

## Motion
- **Approach:** Minimal and functional, with one signature moment.
- **Signature:** when a proposal is marked, a small rotated stamp (`USEFUL` in teal / `WRONG` in vermilion) prints on it for 160ms, then the next item slides up (120ms).
- **Easing:** enter ease-out, exit ease-in, move ease-in-out.
- **Duration:** micro 80ms (key press feedback) · short 120–160ms (row change, stamp) · medium 240ms (overlays). Nothing longer.
- **Reduced motion:** stamps appear without rotation or slide; no animated timer pace line.

## Copy
- Plain verbs on controls: "Mark useful", "Mark wrong", "Edit note", "Promote to suggest", "Stop everything".
- Say what will happen in the system: "Shadow: computed, nothing written to Jira." Never "AI magic".
- Numbers in mono with units: `$0.84`, `4:51`, `212 reviews`.

## Fix lane
- **Spec items** share the Review Inbox queue with the proposals, oldest first, marked `spec`. The detail shows the redacted ticket, then the spec in the proposal card (problem, the planned change per file with its path in mono, tests, risks), the repo and what drafting cost. Keys: `A` Approve (the primary button; the note in the header line, under the title, says what a build may cost) and `X` Reject with an optional reason (`↵` rejects, `Esc` cancels: rejecting is never the default). Both print the review stamp: `APPROVED` in teal, `REJECTED` in vermilion.
- **Approvers only.** Only a named login listed in `lanes.fix.approvers` gets live `A`, `X`, `O` and `W` (and `1` / `2` on a built change). Everyone else sees the same item read-only: the buttons stay in place, disabled, with one muted line saying why ("Only a named fix approver can do this. Sign in with your own token."). With no named logins the line says nobody can approve yet.
- **Built changes** (a `draft_pr` row in `shadow` or `suggest`) show the redacted unified diff in place of "As it would be written": Geist Mono 12/16, one row per line, `+` / `-` in a 16px `--muted` gutter; added lines on `--surface-2` with a 2px `--ink` left rule (an inset shadow: side tabs stay the `suggest` stage's own), removed lines `--muted` with line-through, context plain, each file headed by its path, hunk headers `--muted`. A long line scrolls inside the diff box. Below it: the test runs (one mono line each, `passed · exit 0 · 1.50s`, with `passed` in `--useful` teal and `failed` in `--wrong` vermilion, the output tail folded) and the build report. No new colors.
- **`O` Open draft PR** appears only while `draft_pr` is in `suggest`, on a built change waiting for a click, for approvers. After the click the button gives way to a muted line: `Approved by maya · the draft PR opens when the worker runs.` Labelling a built change first (`1` / `2`) never hides it: the item stays in the queue (moved to the end) with a muted line, `Marked useful by maya · it stays here until its draft PR opens.`, until the PR opens or the fix ends.
- **`W` Withdraw** sits after the other fix actions on a spec and on a built change (a plain button, no accent): it closes a fix that cannot or should not go on and frees the ticket for a new spec. Like `X`, it opens the reason row first (optional reason; `↵` withdraws, `Esc` cancels: withdrawing is never the default) and prints the stamp `WITHDRAWN` in `--muted`. It is not offered once the PR opened.
- **Ticket timeline:** the fix spec on the run that drafted it (or why it is invalid, superseded or withheld), `Approved by NAME` / `Rejected by NAME` with the reason / `Withdrawn by NAME` with the reason / `Expired` (saying whether nobody decided or the built change was not opened) as rows of their own, the build (test runs, `+12 −3 in 2 files`, cost), and the PR outcome with its link. While the ticket has a fix an approver can still act on, a 1px-ruled block under the header names it (the `Fix spec` tag, its title, its status) and holds `O` Open draft PR (in `suggest`, on a built change waiting for a click) and `W` Withdraw with an optional reason field (`W` puts the cursor there; `↵` withdraws, `Esc` leaves it). Everyone else sees the block read-only: the buttons disabled, with the same muted line saying why.
- **The `Fix spec` chip** marks a spec in the queue and heads the timeline fix block: a plain label (Geist Mono 11/16, `--ink` on a 1px `--rule` border, `--radius-chip`), never a print stage, because a spec has no mode.
- **Sign in / Sign out** sit beside the reviewer name in the top bar when named logins exist (and in `⌘K`): plain muted text links, no button chrome.

## Decisions Log
| Date | Decision | Rationale |
|---|---|---|
| 2026-12-01 | Initial design system created | /design-consultation: startup SaaS feel, not enterprise; memorable thing is speed with the keyboard. Quick research: peers converge on dark-first Linear-style density; Firstline keeps the density but owns three signature elements (speedrun HUD, print-stage autonomy, hazard kill switch) |
| 2026-12-01 | Mockups approved by the owner | Inbox, ticket timeline, autonomy, kill switch and receipt screens on the "Firstline UI" canvas are the reference for the Phase 1 admin UI |
| 2026-12-01 | Own design tokens | Firstline defines its own tokens rather than reusing an existing design system |
| 2026-12-03 | Fix lane section | Owner decision 8 of the fix lane spec: spec items with `A` Approve and `X` Reject for named approvers, built changes as a redacted diff in Geist Mono with `+`/`-` markers and their test runs, `O` Open draft PR in `suggest`; existing tokens only, no new colors |
| 2026-12-03 | Withdraw and the timeline fix block | Final fix wave: `W` Withdraw (approvers only; the reason row first, a `WITHDRAWN` stamp in `--muted`) closes a fix that cannot go on so its ticket is never blocked for good; the ticket timeline gets a 1px-ruled fix block with `O` Open draft PR and `W`, so a change labelled before its click can still be opened; existing tokens only |
| 2026-12-03 | Fix lane UI additions approved | The owner approved what the build added beyond the approved section: the `APPROVED` / `REJECTED` / `WITHDRAWN` stamps, the `Fix spec` chip, the Sign in / Sign out links, teal and vermilion for passed and failed test runs, and `W` for Withdraw. Existing tokens only |
