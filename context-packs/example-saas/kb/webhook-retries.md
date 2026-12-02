# Webhook delivery and retries

Northwind Cloud sends webhooks as HTTPS POST requests with a JSON body. A delivery succeeds when
your endpoint answers with a 2xx status within 10 seconds.

## Retry schedule

Failed deliveries (a non-2xx status, a timeout, or a connection error) are retried up to 8 times
with increasing delays: 1 minute, 5 minutes, 15 minutes, 1 hour, 3 hours, 6 hours, 12 hours and
24 hours. After the last attempt the delivery is marked failed and is not retried again.

## Endpoint health

If an endpoint fails every delivery for 3 days it is disabled automatically and the workspace
owners receive an email. Re-enable it from Settings, then Webhooks, once the receiver is fixed.

## Troubleshooting

- Look at the Recent deliveries list for the status code and response snippet of each attempt.
- Redirects are not followed; configure the final URL.
- Events can arrive more than once or out of order. Use the `event_id` field to de-duplicate.
- Verify the `X-Northwind-Signature` header with the signing secret from the webhook settings;
  a mismatch usually means the body was re-serialised before the check.
- Failed deliveries can be replayed manually for 30 days from the Recent deliveries list.
