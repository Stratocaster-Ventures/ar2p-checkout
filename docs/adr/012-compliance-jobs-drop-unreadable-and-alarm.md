# 012: Compliance jobs: unreadable input is dropped and alarmed, not retried

Status: proposed (Dec 8, 2026)

## Context

Shopify's compliance webhooks (`customers/data_request`, `customers/redact`, `shop/redact`) are acknowledged by the
intake and queued ([gdpr-webhooks.md](../features/gdpr-webhooks.md), US-21). Shopify already got its 200, so it
won't resend. A job the worker can't apply (body not JSON, a missing or mismatched `shop_domain`, order ids that
aren't numbers) needs a human, and so does every data request: the app has no channel to send data to a merchant.
A `shop/redact` for a shop that is `ACTIVE` again (reinstalled) must not delete a live merchant's data.

## Decision

- `gdpr.handle` returns "needs a human" for a data request, an unreadable payload, or a `shop/redact` of an
  installed shop. It logs an error (`gdpr.data_request`, `gdpr.unreadable`, `gdpr.shop_redact_skipped`, ids only)
  and the worker emits `GdprNeedsHuman` (Count 1, `service=worker`), alarmed > 0 in 5 min. The job is **not**
  retried.
- DynamoDB errors propagate: the record is retried like any job and reaches the DLQ after 5 receives.
- The shop is the body's `shop_domain` (HMAC-signed), and it must equal the `X-Shopify-Shop-Domain` header (not signed).

## Alternatives

| Option | Why not |
|--------|---------|
| Raise and let SQS retry → DLQ | A retry can't fix the body; 5 receives × 6 min visibility delays the same human by half an hour and mixes compliance work into the generic DLQ |
| Log only | Error logs page nobody here (no metric filter); a data request has a 30-day deadline |
| Trust the header shop | The header isn't covered by the HMAC; a deletion must be keyed on signed data |

## Consequences

One more alarm (`GdprNeedsHuman`, 14 in total) and a runbook section ([runbook §8](../reference/runbook.md#8-compliance-requests-gdpr)).
Data requests stay manual until an admin page or a delivery channel exists (Q-GDPR-DELIVERY).
