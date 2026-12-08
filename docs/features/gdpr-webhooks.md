# GDPR compliance webhooks

| | |
|---|---|
| **Status** | intake shipped (PR #1, 2026-12-01: acknowledged and queued); worker handling shipped (PR #24, 2026-12-08) |
| **Code** | `app/ar2p_checkout/shopify_webhooks.py` (`GDPR_TOPICS`, `_gdpr_identifiers`); `app/ar2p_checkout/gdpr.py`; `worker.dispatch` |
| **Related** | [shopify-webhooks.md](shopify-webhooks.md); [reference/shopify.md §2](../reference/shopify.md#webhook-topics); [ADR 012](../adr/012-compliance-jobs-drop-unreadable-and-alarm.md); [runbook §8](../reference/runbook.md#8-compliance-requests-gdpr); US-21; Q-GDPR-DELIVERY, Q-GDPR-REINSTALL, Q-GDPR-RETENTION, Q-GDPR-QUEUE |

Shopify's mandatory compliance topics: `customers/data_request`, `customers/redact`, `shop/redact`. They arrive on
the same `POST /shopify/webhooks` route as every other topic (`compliance_topics` in `shopify.app.toml`).

Payload fields (shopify.dev "Privacy law compliance", searched for 2026-10 on Dec 8, 2026): `shop_id`,
`shop_domain`, `customer.{id,email,phone}`, `orders_to_redact` / `orders_requested` (integer order ids),
`data_request.id`. `customers/redact` comes 5 days after the request; `shop/redact` 48 h after uninstall. Shopify
asks for the action within 30 days.

## Behavior

- **Intake (PR #1):** HMAC verified (401 on failure, as Shopify's compliance review expects), deduped, queued, 200.
  The queued `payload` keeps only the ids the worker needs, never the customer's email or phone: `shop_id`,
  `shop_domain`, `customer_id` (from `customer.id`), `orders_to_redact`, `orders_requested`, `data_request_id` (from
  `data_request.id`).
- **Worker (`gdpr.handle`).** The shop is the body's `shop_domain` (signed); it must equal the
  `X-Shopify-Shop-Domain` header (not signed), or nothing happens.
  - `shop/redact`: deletes the `Shops` row, every `Charges` item of the shop (charges and `order#{shop}#…` heads,
    found by a filtered Scan, a `shortcut:`), and its `Checkouts` (GSI `byShop`). The `Shops` row goes last, and
    only if it isn't `ACTIVE`: a reinstalled shop keeps everything and a human decides (Q-GDPR-REINSTALL).
  - `customers/redact`: for each id in `orders_to_redact`, removes `phoneEnc` and `phoneMasked` from that order's
    charges (GSI `byOrder`) and `phoneLast4` and `orderUrl` from its checkouts. Ids, amounts, states, `numRef`,
    `peyTransactionId` and `orderName` stay: they are the merchant's accounting.
  - `customers/data_request`: changes and sends nothing. Logs `gdpr.data_request` at error level with `shop`,
    `dataRequestId` and `orderIds` only, and emits `GdprNeedsHuman`. The operator compiles the data by hand
    ([runbook §8](../reference/runbook.md#8-compliance-requests-gdpr)).
- **Logs** carry ids only: shop, webhook id, order ids, data request id, row counts. Never email, phone or name.
- **Nothing recreates redacted rows:** every write that could (`next_num_ref`, `mark_uninstalled`, token refresh)
  is conditional on the row existing, and `orders/create` for an unknown shop fails on `ShopNotFound`. A stale job
  for a redacted shop (an `EXPIRY_CHECK`, a `PEY_PAID` with its `chargeId`) fails on the missing row and ends in the
  DLQ; 48 h after uninstall no timers are left.

## Edge cases

| Case | What happens |
|------|--------------|
| Body isn't JSON, too big, or not an object | Intake queues `payload: null`; the worker logs `gdpr.unreadable`, emits `GdprNeedsHuman`, no retry ([ADR 012](../adr/012-compliance-jobs-drop-unreadable-and-alarm.md)) |
| `shop_domain` missing or differs from the header | `gdpr.unreadable`, nothing deleted |
| `orders_to_redact` not a list, or an id that isn't digits (bool, `"1001; x"`) | `gdpr.unreadable`, nothing changed |
| Duplicate delivery | Deduped by the intake; if it runs twice anyway, the second run changes nothing |
| Redact for orders we never charged, or after `shop/redact` | No-op; no empty item is created (every `REMOVE` is conditional on the attributes existing) |
| `shop/redact` for an `ACTIVE` (reinstalled) shop | Nothing deleted; `gdpr.shop_redact_skipped` + `GdprNeedsHuman` |
| `shop/redact` after the `Shops` row is gone (a crash midway, or no onboarding) | Charges and checkouts are still deleted |
| DynamoDB error | Raised: the job is retried, then the DLQ |
| `Events` dedupe rows | Not touched: no shop, no PII, 7-day TTL |

## Tests

`tests/test_gdpr.py` (moto, runs in CI): shop/redact deletes that shop only and twice = once; reinstalled shop;
header/body shop mismatch; a missing `Shops` row; customers/redact removes PII and keeps accounting fields, leaves
other orders and other shops alone, twice = once, after shop/redact creates nothing; data request logs ids only;
seven malformed payloads are dropped without an exception. `tests/payment/test_worker.py`
`test_compliance_jobs_reach_gdpr_and_a_data_request_is_alarmed` (worker routing, `GdprNeedsHuman` metric, no
retry). `infra/tests/test_app_stack.py` `test_worker_dynamodb_actions_per_table_are_least_privilege` and the alarm
count. Intake: `test_compliance_topic_is_acknowledged_and_queued` (PR #1).
