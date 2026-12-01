# CoDi payment in the Shopify checkout

| | |
|---|---|
| **Status** | planned. Building blocks: webhook intake (PR #1), charge FSM (PR #3), tables and sweeper (PR #4). Missing: worker, Pey webhooks, expiry timers, Shopify GraphQL calls. |
| **Code** | planned: `app/ar2p_checkout/worker/`, `app/ar2p_checkout/pey_webhooks.py` |
| **Related** | [architecture.md §4.1, §5, §6](../architecture.md); [ADR 002](../adr/002-each-merchant-uses-its-own-pey-key.md), [005](../adr/005-uncertain-push-needs-attention.md); US-10 to US-15, US-30; Q-SHOP-MANUAL, Q-SHOP-MARKPAID-TWICE, Q-PEY-PENDING, Q-PEY-RETRY, Q-PEY-EXPIRY, Q-PEY-WHID |

Order → CoDi push → paid → order marked paid, with no human in the loop. Merchant setup (manual method, phone
required, Thank-you block) is in [reference/shopify.md §4](../reference/shopify.md#4-the-manual-payment-method).

## Behavior

1. **`orders/create`** arrives through [webhook intake](shopify-webhooks.md) → `jobs` → worker.
   - If `"Pagar con CoDi (pey)"` (the shop's `manualMethodName`) isn't in `order.paymentGatewayNames`, ignore it.
   - Re-read the order with GraphQL (webhook payloads may redact customer data):
     `id name phone shippingAddress{phone} billingAddress{phone} customer{phone} totalOutstandingSet{shopMoney{amount currencyCode}} displayFinancialStatus cancelledAt`.
   - Currency not MXN → charge `FAILED` with the note "CoDi solo MXN".
2. **Charge `CREATED`**, one per order (order record, PR #3).
   - Phone priority: `order.phone` → `shippingAddress.phone` → `billingAddress.phone` → `customer.phone`, normalized
     to 10 digits.
   - If `autoSend` is on and the phone is valid: `POST /codi/pn` with the shop's own Pey key (`amount`,
     `phoneNumber`, `concept`, `numRef`, `expiration`, `metadata {chargeId, shop, ref}`) → `REQUESTED`, store
     `transactionId` and `codiId`, create a one-time expiry schedule at `expiresAt + 30 s`.
   - Otherwise wait for the buyer to confirm a phone in the [Thank-you block](thank-you-extension.md).
3. Write order metafields `ar2p_checkout.charge_id` and `ar2p_checkout.numref`, and an order note: "Solicitud CoDi
   enviada a ••••XX78 (folio {codiId})".
4. **`codi.pn.payment_received`** arrives at `POST /pey/webhooks/{shopKey}`: verify the Standard Webhooks signature
   with that shop's secret, dedupe on `webhook-id`, enqueue. The worker matches `transactionId`, checks the amount,
   and runs `settle`:
   - re-read the order; `displayFinancialStatus` `PENDING` or `PARTIALLY_PAID` → `orderMarkAsPaid(input:{id})` →
     `SETTLED`;
   - already `PAID` or cancelled → `NEEDS_ATTENTION`;
   - note with the Banxico `trackingKey`, tag `codi-pagado`.
5. **No payment by `expiresAt + 30 s`:** poll `GET /transaction/{id}`; still PENDING → `EXPIRED`. The Thank-you block
   offers **Reenviar**; the admin offers a manual resend. The 5-min sweeper catches lost timers.
6. **`orders/cancelled` while `REQUESTED`:** charge → `SUPERSEDED`, no new request. A later payment →
   `NEEDS_ATTENTION`.
7. **Retries:** a clean 429/503 retries with backoff (max 3). A timeout or other 5xx never re-pushes automatically
   (ADR 005).

## Edge cases

| Case | What happens |
|------|--------------|
| `orders/create` delivered twice | One charge (order record) |
| Pey webhook duplicated or out of order | One transition, one `orderMarkAsPaid` (E4) |
| Webhook never arrives | Expiry poll finds PAID (E2) |
| Buyer never approves | `EXPIRED`, order stays pending, resend works once (E3) |
| Amount on the webhook ≠ charge | `NEEDS_ATTENTION` |
| Merchant marked the order paid by hand first | `NEEDS_ATTENTION` (duplicate payment) |
| No phone, or invalid | Wait for the Thank-you block |
| Pey `INVALID_STATE` (CoDi not enabled on the key) | `FAILED`; the $0.01 self-test should have caught it in onboarding |

## Tests

Planned: worker unit tests with injected Shopify/Pey; Pey webhook signature tests (valid, wrong secret, tampered,
old timestamp, replayed id); contract tests for every GraphQL document and Pey request; E1–E4, E11, E12 in
[reference/testing.md](../reference/testing.md); live L6 (milestone M1).
