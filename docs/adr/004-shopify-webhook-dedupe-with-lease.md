# 004: Dedupe Shopify webhooks by `X-Shopify-Webhook-Id` with a lease

Status: proposed, in PR #1 (Nov 30, 2026)

## Context

Shopify delivers webhooks at least once. It allows 5 s per request and retries 8 times over 4 h. The intake Lambda
must queue every genuine delivery exactly once, and a crash between "remember this id" and "send to SQS" must not
turn into a lost order. Feature: [Shopify webhooks](../features/shopify-webhooks.md). Stories: US-20, US-21.

Shopify sends two ids. `X-Shopify-Webhook-Id` is per delivery. `X-Shopify-Event-Id` is shared across subscriptions
and is only for correlation (shopify.dev, checked Nov 30, 2026). The planning docs first said Event-Id and were
corrected.

## Decision

- The dedupe key is `shopify#{X-Shopify-Webhook-Id}` in the `Events` table, with a 7-day TTL.
- The handler claims the key with a conditional `PutItem`: `state = PENDING`, `leaseUntil = now + 30 s`. The
  condition is "the key doesn't exist, or it is `PENDING` and its lease has run out".
- After `SendMessage` succeeds, the record becomes `DONE`. A later delivery with the same id finds `DONE` and gets
  200 without queuing.
- A delivery that finds a live `PENDING` lease gets **503**, so Shopify retries instead of the delivery being
  dropped.
- If `SendMessage` fails, the handler deletes its `PENDING` record (best effort) and returns **500**. If the delete
  fails too, the lease expires and the next retry reclaims it.
- If marking `DONE` fails after a successful send, the handler still returns 200. A retry after the lease can enqueue
  again, so the worker must be idempotent (it is: see [ADR 005](005-uncertain-push-needs-attention.md) and the
  [Charge state machine](../features/charge-state-machine.md)).

Code: `app/ar2p_checkout/shopify_webhooks.py` (PR #1).

## Alternatives

| Option | Why not |
|--------|---------|
| Plain `attribute_not_exists` put, delete on failure | A crash after the put and before the send swallows the delivery forever |
| FIFO SQS deduplication | Its window is 5 min; Shopify retries for 4 h |
| Dedupe on `X-Shopify-Event-Id` | Shared across subscriptions; it would drop genuine deliveries |

## Consequences

- At-least-once into SQS, not exactly-once: the worker must tolerate a rare duplicate message.
- A 30 s lease means a crashed delivery is retried by Shopify's next attempt, not lost.
- Shopify's webhook docs aren't versioned, so this rests on the current page (Q-SHOP-WEBHOOK-VERSIONING in
  [open questions](../open-questions.md)).
- PR #1's description still draws the older "IF NOT EXISTS, delete on failure" flow; the code is the source of truth.
