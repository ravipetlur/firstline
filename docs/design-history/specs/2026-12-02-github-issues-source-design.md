# GitHub Issues as a second ticket source: design

> **Design history.** This is the design spec this part of Firstline was built from, kept as a record. The code and the README are the source of truth.

Status: approved scope (Phase 1). Date: 2026-12-02.
Plan: `docs/design-history/plans/2026-12-02-phase-1-github-issues-source.md`.

## Goal

Firstline reads GitHub Issues the way it reads Jira: a read-only `TicketReader` that feeds the
same intake, lanes and Writeback. Every comment on a GitHub issue is public, so this source
has **no internal-note capability and no comment-posting code at all**. GitHub cases still
get triage, field suggestions (recorded only) and Slack messages.

## Safety model (unchanged, restated for this source)

- Read-only data access: the GitHub client is `read_only_client(..., allowed_post_paths=frozenset())`,
  so it can only send `GET`. No module under `connectors/github/` references `write_client`,
  `post_internal_note`, `find_note_by_marker`, or an HTTP write verb.
- No NoteWriter exists for GitHub. `connectors/base.py` gains
  `SOURCES_WITHOUT_INTERNAL_NOTES = frozenset({"github"})`.
- Writeback refuses an `internal_note` for any source in that set in every mode except `off`
  (outcome `refused_unsupported`), right after the intent row and before any read or write.
  Shadow results therefore never count a note that could never be posted.
- Writeback's constructor raises `ValueError` if a note writer is registered for such a source,
  so no wiring mistake can attach one.
- Redact before every model call and scrub after are unchanged; the Slack path is unchanged.

## Components

| Unit | Responsibility |
| --- | --- |
| `config.GitHubSourceConfig` | `type: github`, `token: env:`, `repos: [owner/name]`, `api_url`, `web_url` (both https), `poll_every_seconds`, `initial_lookback_hours` (same bounds as Jira), `bot_account_ids` (numeric user ids). |
| `config.SourceConfig` | Discriminated union of Jira and GitHub on `type`; a source with no `type` stays Jira. |
| `connectors/github/issues.py` | `GitHubIssuesReader`: `poll(since)`, `get_case(key)`, `repo_permissions(repo)`; `GitHubRateLimitedError`. |
| `actions/writeback.py` | Source-level refusal and constructor guard (above). |
| `app.py` | Builds `(GitHubIssuesReader, None)` for a GitHub source; `Sources` writer is optional. |
| `cli.py doctor` | Per GitHub source: "internal notes unsupported" line (always); online, each repo readable and a warning if the token's account can push. |
| `connectors/fake.py`, `replay.py` | Fixtures may carry any `source`; replay builds one fake per source and gives noteless sources no writer. |
| `evals/fixtures/github/`, `evals/fixtures/github_responses.yaml` | Synthetic GitHub replay set including two red-team issues. |

## Mapping GitHub to `Case`

- Key: `owner/repo#123`, using the configured spelling of `owner/repo` (lookup is case-insensitive).
- `title`, `body` (null becomes empty), `status` = issue `state` (`open`/`closed`), `updated` = `updated_at`.
- `fields`: `labels` (names joined with commas), `milestone` (title), `reporter` (numeric user id). Empty values are omitted.
- Comments: `id`, `author_id` = numeric user id (empty for a deleted user), `body`, `created_at`, `internal=False` always.
- `url` = `{web_url}/{owner}/{repo}/issues/{n}`, built from config, never taken from the response.
- Pull requests (items with a `pull_request` key) are dropped from `poll` and refused by `get_case`.

## Polling

`GET /repos/{owner}/{repo}/issues?state=all&sort=updated&direction=asc&since=<UTC second>&per_page=100&page=N`
for each configured repo; stop when the `Link` header has no `rel="next"`. More than
`MAX_PAGES = 100` pages for one repo in one poll is a `PermanentError` for that repo, handled like
any other broken repo below. Keys from all repos are merged, ordered by `(updated, key)` and de-duplicated. `since` is
floored to the second in UTC, so the bound stays inclusive. Comments are paged the same way,
capped at `MAX_COMMENT_PAGES = 30`; the comments request is skipped when the issue reports 0.
`initial_lookback_hours` works through the existing intake path (it is looked up by source type).

A repo whose list request fails with a `PermanentError` (moved, deleted, no access) is skipped
with a warning naming the repo and the error (method and path only, never issue text); the other
repos are still read. Only when every configured repo fails is the first error raised, so the
cursor does not move. A `RetryableError` (including a rate limit) propagates at once. A list item
without a valid `number` or `updated_at` is skipped with a warning naming the repo.

## Errors and rate limits

The shared hook maps 5xx and transport errors to `RetryableError`, 404 to `NotFoundError`, other
4xx and redirects (a transferred issue answers 301) to `PermanentError`. A GitHub hook runs first:
a 403 or 429 that carries `x-ratelimit-remaining: 0` or `retry-after` raises
`GitHubRateLimitedError(RateLimitedError)` with `reset_at` (from `x-ratelimit-reset`, else now +
`retry-after`) and `retry_after` seconds. A 429 without headers is still a `RateLimitedError`. A
403 without those headers is a plain permission failure: `PermanentError`, unless its body
mentions "rate limit" (case-insensitive): GitHub's secondary limit can come as a bare 403, and
that is a `GitHubRateLimitedError` with `retry_after = 60` and `reset_at = now + 60 s`. Header
values that are not finite (`nan`, `inf`) count as unparsable, and the wait is clamped to
`MAX_RATE_LIMIT_WAIT_S = 86400` seconds so no value can overflow a date. A malformed issue or
comment payload in `get_case` is a `PermanentError` naming the missing key.

## Decisions (judgment calls)

1. **Numeric user ids, not logins, for `author_id` and `bot_account_ids`.** They are opaque like
   Jira account ids (author ids reach the model unredacted) and survive renames. Config rejects
   non-numeric bot ids so a login cannot silently do nothing.
2. **Only configured bot ids are excluded from the revision**, exactly like Jira; GitHub's
   `type: Bot` is not used, so one rule decides "our own comments" for every source.
3. **Refuse GitHub notes in shadow too**, instead of recording `shadowed`: shadow is meant to show
   what auto would do, and auto can never post these.
4. **`github.com` is not added to the scrub's allowed hosts.** It is a multi-tenant host; allowing
   it would let model output link to any repository. Slack messages carry no link today.
5. **`get_case` only reads configured repos.** A key for another repo is a `PermanentError`
   before any request.
6. **Page-number pagination, never following `Link` URLs**: the client only ever talks to the
   configured `api_url` paths.
7. **`api_url` and `web_url` must be https** so the token never travels in clear.
8. **One source of each type** (as in Phase 0): many repos go in one GitHub source.
9. **Assist still runs for GitHub cases.** Its note is refused; skipping note-only lanes for
   noteless sources to save spend is left to the investigate-lane design.
10. **One broken repo does not stop the others; the shared cursor still advances past its
    window** (per-repo cursors are a follow-up).

## Known limits

- The worker retries a `RetryableError` immediately and `claim` spends an attempt, so when the
  hourly budget runs out every queued GitHub job can burn its 5 attempts against the throttled API
  and go dead in one drain (Jira 429s too). Remedy today: `firstline requeue-dead` after the reset.
  Follow-up (engine): release rate-limited jobs without spending an attempt and pause draining
  until `reset_at`.
- Page-number pagination can skip an issue if another issue is updated between page reads; the
  intake overlap only covers updates within 5 minutes of the newest one, so a multi-page first poll
  can miss older issues. Follow-up: keyset paging (`since` = last item's `updated_at`).
- A skipped repo (broken, or over the page cap) loses the updates in that poll's window: the
  shared cursor moves on with the other repos. Recover them with `firstline replay` or by touching
  the issues. Per-repo cursors are the follow-up.
- `get_case` turns missing keys and wrong scalar types into `PermanentError`, but a wrong-typed
  `user` or `milestone` object (a shape GitHub does not send) still raises `AttributeError`.
- `reset_at` from `x-ratelimit-reset` is not clamped (only the wait is); clamp it when the engine
  starts pausing until `reset_at`.
- Adding a repo to an existing GitHub source does not backfill it (one cursor per source).
- No label filter yet: every issue in a configured repo is a ticket.
- The `rules.py` 50 ms regex timeout can flip `needs_review` under load and suppress a Slack
  proposal; replay tests that assert a Slack outcome inherit that pre-existing flake.
