# API rate limits

The Northwind Cloud API limits requests per workspace, using a rolling one-minute window.

| Plan       | Requests per minute |
|------------|---------------------|
| Starter    | 60                  |
| Business   | 600                 |
| Enterprise | 3000                |

## What a limited request looks like

Requests over the limit receive HTTP 429 with a `Retry-After` header giving the seconds to wait.
Every response also carries `X-RateLimit-Limit`, `X-RateLimit-Remaining` and
`X-RateLimit-Reset` headers.

## Advice for customers

- Back off for the `Retry-After` period, then retry with exponential delay and jitter.
- Prefer webhooks over polling for status changes.
- List endpoints accept a `limit` of up to 200 items; larger pages mean fewer requests.
- Bulk endpoints count as one request regardless of the number of items.

## Raising a limit

Limits are per plan. A temporary increase for a migration or launch can be requested by support
with the workspace ID, the expected request rate, and the date range. Do not promise an increase
before it is approved.
