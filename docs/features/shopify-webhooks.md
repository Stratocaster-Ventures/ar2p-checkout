# Shopify webhook intake

| | |
|---|---|
| **Status** | shipped (PR #1, 2026-12-01) |
| **Code** | `app/ar2p_checkout/shopify_webhooks.py`; `infra/ar2p_checkout_infra/app_stack.py`, `lambda_code.py`; `scripts/e2e_shopify_webhooks.py` |
| **Related** | [ADR 004](../adr/004-shopify-webhook-dedupe-with-lease.md); US-20, US-21, US-31; Q-SHOP-MULTIAPP-HMAC, Q-SHOP-WEBHOOK-VERSIONING; [gdpr-webhooks.md](gdpr-webhooks.md); [reference/shopify.md §2](../reference/shopify.md#webhook-topics) |

Accept every genuine Shopify webhook delivery once, reject anything unsigned, and hand the work to the worker over
SQS. No business logic runs here.

## Behavior

```
Shopify ──POST /shopify/webhooks──▶ HTTP API ($default, 50 rps / 100 burst)
   └─▶ Lambda shopify_webhooks (python3.12, arm64, 256 MB, 5 s; reserved 10 on prod)
        1. raw body (base64-decoded if isBase64Encoded; undecodable → 401)
        2. shopifyapp.verify_webhook_req with the client secret ── fail ─▶ 401, empty body
        3. missing webhook id / topic / shop header ─▶ 400
        4. topic not subscribed ─▶ 200, log only
        5. claim Events[shopify#<X-Shopify-Webhook-Id>] (PENDING, 30 s lease, ttl +7 d)
             ├─ already DONE ─▶ 200 (duplicate)
             └─ PENDING with a live lease ─▶ 503 (Shopify retries)
        6. SendMessage jobs {type: SHOPIFY_WEBHOOK, webhookId, eventId, topic, shop, apiVersion, triggeredAt, payload}
             └─ fails ─▶ delete the PENDING claim (best effort), 500
        7. mark Events record DONE (failure here still returns 200)
        8. 200
```

- Subscribed topics: `orders/create`, `orders/cancelled`, `app/uninstalled`, `customers/data_request`,
  `customers/redact`, `shop/redact`. One route for all of them.
- `payload` is the raw body, except for GDPR topics (only ids are kept; see [gdpr-webhooks.md](gdpr-webhooks.md)) and
  bodies over 200 KB (`payload: null`; the worker re-reads the order by GraphQL anyway).
- Headers are lowercased before lookup. Every AWS call has a 1 s connect / 2 s read timeout and 2 attempts, so the
  handler answers inside Shopify's 5 s window.
- The client secret comes from Secrets Manager (`SHOPIFY_CLIENT_SECRET_NAME`), cached per container. A rotated secret
  needs a redeploy (`shortcut:` in code; upgrade via `old_client_secret`).
- Logs: Powertools JSON, `service=shopify-webhooks`, events `webhook.queued`, `webhook.duplicate`,
  `webhook.in_flight`, `webhook.signature_invalid`, `webhook.malformed`, `webhook.topic_unknown`,
  `webhook.enqueue_failed`. Never the body or the secret.

Infra (PR #1): `Events` table (PK `eventKey`, on demand, TTL `ttl`), `jobs` queue (SSE-SQS, DLQ after 5 receives,
DLQ 14-day retention), `JobsDlqNotEmpty` alarm, the Lambda with least-privilege grants (`PutItem`/`UpdateItem`/
`DeleteItem` on `Events`, `SendMessage` on `jobs`, `GetSecretValue` on the one secret), and output
`ShopifyWebhooksUrl`.

## Edge cases

| Case | What happens |
|------|--------------|
| Same `X-Shopify-Webhook-Id` twice | 200 both times, one message |
| Second delivery while the first is still in flight | 503; Shopify's retry finds `DONE` |
| Lambda dies between claim and send | The lease runs out after 30 s; Shopify's next retry reclaims and enqueues |
| `SendMessage` fails | Claim released, 500, Shopify retries |
| Marking `DONE` fails after a send | 200; a retry after the lease may enqueue again, so the worker is idempotent |
| API Gateway base64-encodes the body | Decoded first; HMAC is over the exact bytes (tested with non-ASCII) |
| Unknown topic | 200, logged, not queued |
| Body > 200 KB | Queued with `payload: null` |
| Webhook from a second pilot app (different secret) | 401 today (one secret); Q-SHOP-MULTIAPP-HMAC |

## Tests

- `tests/test_shopify_webhooks.py` (moto, real API Gateway v2 events): valid HMAC dedupes and enqueues; base64 body;
  bad signature ×4 → 401 with no side effects; invalid base64 body; **duplicate delivery enqueues once**; compliance
  topic queued; unknown topic not queued; enqueue failure releases the claim so the retry works; oversized payload;
  logs never contain the body or secret.
- `infra/tests/test_app_stack.py`: no IAM `*`; `Events` on demand with TTL; PITR + Retain on prod only; DLQ and
  alarm; arm64/py3.12; no reserved concurrency (open-questions C14); no Secrets Manager secret created; route and throttling.
- Local: `uv run --all-packages --with "moto[server]" python scripts/e2e_shopify_webhooks.py` (DynamoDB Local on
  `:8000`).
- Not yet: E4 end to end (needs the worker), and S2 against real Shopify deliveries
  (`docs/spikes/S02-S04-steps.md`).

## Needs a human

Create `/{stage}/ar2p-checkout/shopify-client-secret` (plain string; command in the S2 steps), check the Lambda
concurrency quota before prod, `cdk deploy`, point the TOML subscriptions at `ShopifyWebhooksUrl` and
`shopify app deploy`.
