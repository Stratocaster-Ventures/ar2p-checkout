# GDPR compliance webhooks

| | |
|---|---|
| **Status** | intake shipped (PR #1, 2026-12-01: acknowledged and queued); worker handling planned |
| **Code** | `app/ar2p_checkout/shopify_webhooks.py` (`GDPR_TOPICS`, `_gdpr_identifiers`); planned: worker handlers |
| **Related** | [shopify-webhooks.md](shopify-webhooks.md); [reference/shopify.md §2](../reference/shopify.md#webhook-topics); US-21 |

Shopify's mandatory compliance topics: `customers/data_request`, `customers/redact`, `shop/redact`. They arrive on
the same `POST /shopify/webhooks` route as every other topic (`compliance_topics` in `shopify.app.toml`).

## Behavior

- **Intake (PR #1):** HMAC verified (401 on failure, as Shopify's compliance review expects), deduped, queued, 200.
  The queued `payload` keeps only the ids the worker needs, never the customer's email or phone: `shop_id`,
  `shop_domain`, `customer.id`, `orders_to_redact`, `orders_requested`, `data_request.id` (fields per shopify.dev
  "Privacy law compliance").
- **Worker (planned):**
  - `customers/data_request`: gather the data we hold for that customer (charges for the listed orders) for the
    merchant.
  - `customers/redact`: delete `phoneEnc` and other personal fields on that customer's charges.
  - `shop/redact`: delete the shop's rows.

## Edge cases

| Case | What happens |
|------|--------------|
| Body isn't JSON | `payload: null`; the worker can only log it |
| Duplicate delivery | Deduped like any topic |
| Redact for orders we never charged | No-op |

## Tests

`test_compliance_topic_is_acknowledged_and_queued` (PR #1). Planned: per-topic worker tests, including "runs twice →
same result".
