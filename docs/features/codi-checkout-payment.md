# CoDi payment in the Shopify checkout

| | |
|---|---|
| **Status** | shipped (PR #7, 2026-12-01): worker, Pey webhooks, expiry timer and sweeper, Shopify GraphQL calls. On top of webhook intake (PR #1), charge FSM (PR #3), tables (PR #4) and install/token refresh (PR #6). Not built yet: steps 3, 4's note/tag, 6, and resend. |
| **Code** | `app/ar2p_checkout/{payment,worker,pey_webhooks,shops,shopify_admin}.py`; Admin tokens through `shop_tokens.access_token()` |
| **Related** | [architecture.md §4.1, §5, §6](../architecture.md); [ADR 002](../adr/002-each-merchant-uses-its-own-pey-key.md), [005](../adr/005-uncertain-push-needs-attention.md), [007](../adr/007-ar2p-local-path-dependency.md), [008](../adr/008-push-intent-lease.md), [015](../adr/015-open-payers-on-the-demo-stack.md); US-10 to US-15, US-30; Q-SHOP-MANUAL, Q-SHOP-MARKPAID-TWICE, Q-PEY-PENDING, Q-PEY-RETRY, Q-PEY-EXPIRY, Q-PEY-WHID, C-PHONE, Q-STUCK-CREATED |

Order → CoDi push → paid → order marked paid, with no human in the loop. Merchant setup (manual method, phone
required, Thank-you block) is in [reference/shopify.md §4](../reference/shopify.md#4-the-manual-payment-method).

## Behavior

1. **`orders/create`** arrives through [webhook intake](shopify-webhooks.md) → `jobs` → worker.
   - If `"Pagar con CoDi (pey)"` (the shop's `manualMethodName`) isn't in `order.paymentGatewayNames`, ignore it.
   - Re-read the order with GraphQL (webhook payloads may redact customer data):
     `id name phone shippingAddress{phone} billingAddress{phone} customer{defaultPhoneNumber{phoneNumber}} paymentGatewayNames totalOutstandingSet{shopMoney{amount currencyCode}} displayFinancialStatus cancelledAt`.
     (`Customer.phone` is deprecated in 2026-10.)
   - Currency not MXN, or an amount outside Pey's range (above 1,000,000 MXN): no charge, error log only. The
     Charge model can't hold it (Q-NONMXN-VISIBLE).
   - The Admin token comes from `shop_tokens.access_token()`, which refreshes the 1-hour expiring offline token
     and stores the rotation.
2. **Charge `CREATED`**, one per order (order record, PR #3). A redelivery reuses it and spends no new `numRef`.
   - Phone: the **first valid** one in priority order `order.phone` → `shippingAddress.phone` →
     `billingAddress.phone` → `customer.defaultPhoneNumber`, normalized to 10 digits. None valid → charge
     `FAILED` with `phone_missing` / `phone_invalid`, no push (C-PHONE, Q-PHONE-FAILED).
   - No Pey key saved yet (onboarding step 1 not done): charge `FAILED` with `pey_not_configured`, a warning
     log, no push intent, no job retry. A key saved later serves new orders; this charge stays `FAILED`
     (Q-PEY-NOT-CONFIGURED-RESEND).
   - **Prod only:** a shop without a passed $0.01 self-test (`Shops.selfTestPassedAt`, US-05) and an amount above
     0.01 MXN: charge `FAILED` with `self_test_required`, checked before the client, the push intent or any Pey
     call; redelivery is a no-op. No gate outside prod (the client is capped or talks to a Pey double).
     [merchant-onboarding.md, "Prueba de $0.01"](merchant-onboarding.md#prueba-de-001-step-5-us-05).
   - If `autoSend` is on: a push-intent lease (`claim_push`, [ADR 008](../adr/008-push-intent-lease.md)) is written
     before the call, then `POST /codi/pn` with the shop's own Pey key (`amount`, `phoneNumber`, `concept`,
     `numRef`, `expiration`, `metadata {chargeId, shop, ref}`) → `REQUESTED`, store `transactionId` and `codiId`,
     create a one-time expiry schedule at `expiresAt + 30 s`. A push recovered by lookup after a timeout stores
     `codiId = ""`.
3. *Planned, not in PR #7:* order metafields `ar2p_checkout.charge_id` and `ar2p_checkout.numref`, and an order
   note: "Solicitud CoDi enviada a ••••XX78 (folio {codiId})".
4. **`codi.pn.payment_received`** arrives at `POST /pey/webhooks/{shopKey}`: verify the Standard Webhooks signature
   with that shop's secret, dedupe on `webhook-id`, enqueue. The worker matches `transactionId`, checks the amount,
   and runs `settle`:
   - re-read the order; `displayFinancialStatus` `PENDING` or `PARTIALLY_PAID` **and** `totalOutstandingSet` still
     equal to the charge amount → `orderMarkAsPaid(input:{id})` → `SETTLED`;
   - already `PAID`, cancelled, or a different total → `NEEDS_ATTENTION`;
   - *planned, not in PR #7:* note with the Banxico `trackingKey`, tag `codi-pagado`.
5. **No payment by `expiresAt + 30 s`:** poll `GET /transaction/{id}`; still PENDING → `EXPIRED`. The 5-min sweeper
   catches lost timers and settles charges stuck in `PAID`. *Planned:* the Thank-you block's **Reenviar** and the
   admin's manual resend.
6. *Planned, not in PR #7:* **`orders/cancelled` while `REQUESTED`:** charge → `SUPERSEDED`, no new request. A
   later payment → `NEEDS_ATTENTION`.
7. **Retries:** a clean 429/503 retries with backoff (max 3), then `FAILED`. A timeout, other 5xx, or a worker that
   died mid-push is an unknown outcome → `NEEDS_ATTENTION`, never re-pushed (ADR 005, ADR 008).

## Edge cases

| Case | What happens |
|------|--------------|
| `orders/create` delivered twice | One charge (order record), one push |
| Pey webhook duplicated or out of order | One transition, one `orderMarkAsPaid` (E4) |
| Webhook never arrives | Expiry poll finds PAID (E2) |
| Buyer never approves | `EXPIRED`, order stays pending; a late payment still settles |
| Amount on the webhook ≠ charge | `NEEDS_ATTENTION` |
| Merchant marked the order paid by hand first | `NEEDS_ATTENTION` (duplicate payment) |
| No phone, or invalid | `FAILED` (`phone_missing` / `phone_invalid`), no push |
| Shop has no Pey key yet | `FAILED` (`pey_not_configured`), no push, no retry to the DLQ; redelivery is a no-op |
| Prod, self-test not passed, amount > 0.01 MXN | `FAILED` (`self_test_required`) before any push; redelivery is a no-op. A self-test `chargeId` (`selftest_…`) on a Pey webhook is answered 200 and not queued |
| Pey `INVALID_STATE` (CoDi not enabled on the key) | `FAILED`; the $0.01 self-test should have caught it in onboarding |
| Worker dies mid-push | The lease runs out → `PUSH_UNCERTAIN` → `NEEDS_ATTENTION`, never re-pushed |
| Webhook arrives before the create response | The job retries until `PUSH_ACCEPTED` is recorded |
| Order edited after the charge (different total) | Never marked paid; `NEEDS_ATTENTION` |
| Payment on a `NEEDS_ATTENTION` charge | Error log, no write |
| Payment whose `transactionId` differs from the charge's | Error log, not applied (Q-TXN-MISMATCH) |
| Shop uninstalled while a charge is `REQUESTED` | Expiry check can't poll (no Pey key, no webhook secret) → `EXPIRED` with `shop_uninstalled` + `ChargeNeedsAttention` |
| Shop uninstalled, or refresh token dead, while a charge is `PAID` | `NEEDS_ATTENTION`, no Admin call, no retry loop |
| Open payers on (demo stack, ADR 015): phone over 3 pushes / 10 min or 5 / day, or shop over 200 / day | `FAILED` (`rate_limited`) before any client or push intent; Thank-you block shows "No se pudo cobrar" |
| Open payers on, counter store missing or failing | `FAILED` (`limit_unavailable`), no push (fail closed) |
| Admin token expired (1 h) | Refreshed by `shop_tokens.access_token()`; a network or 5xx refresh failure is retried |

## Tests

- `tests/payment/test_payment.py` (incl. no Pey key → one `FAILED` transition across redeliveries; a key saved
  later serves a new order), `test_properties.py` (any interleaving: ≤ 1 push, ≤ 1 `orderMarkAsPaid`),
  `test_pey_webhooks.py`, `test_worker.py` (incl. token refresh after expiry, uninstall mid-flight, dead refresh
  token), `tests/test_shopify_admin.py`, `tests/charges/test_fsm.py`, `infra/tests/test_app_stack.py`.
- E1–E4, E11, E12 run locally against the Pey simulator: `scripts/e2e_checkout_payment.py`
  ([reference/testing.md](../reference/testing.md)).
- Still to do: live L6 (milestone M1).
