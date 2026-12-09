# Glossary

The words this app's code, docs and UI use for the same things. Use these terms in new docs and code. Agent-side
terms (spending mandate, allowlist, MCP tools, the `dev.ar2p.codi_push` protocol itself) are defined in the `ar2p`
repo: see `ar2p/docs/glossary.md`.

| Term | Meaning | In code | Spanish UI term |
|------|---------|---------|-----------------|
| **Charge** | Our record of one attempt to collect one order's total by CoDi. One per push; a resend replaces it with a new one. States: `CREATED`, `REQUESTED`, `PAID`, `SETTLED`, `EXPIRED`, `FAILED`, `SUPERSEDED`, `NEEDS_ATTENTION`, `REFUNDED_MANUAL` ([architecture.md §5](architecture.md#5-charge-state-machine)) | `charges.Charge`, `charges.State`, table `Charges` | — (the buyer sees its state) |
| **Head charge** | The order's current Charge: the one the order record points at. Older ones are `SUPERSEDED` | `ChargeRepository.head(shop, order_id)` | — |
| **CoDi push** (also "payment request" in English prose) | The request Pey sends to the buyer's bank app to approve a payment of an exact amount. One `POST /codi/pn` | `PeyClient.create_push` (`ar2p.pey`), event `PUSH_ACCEPTED` | "solicitud de pago CoDi" (buyer); "cobro" (merchant $0.01 self-test) |
| **NEEDS_ATTENTION** | A Charge a human must look at: paid twice, paid a different amount, paid after the order closed, or a push whose outcome is unknown. Never marked paid automatically ([ADR 005](adr/005-uncertain-push-needs-attention.md)) | `State.NEEDS_ATTENTION`; `GET /ext/charges` reports `checking` | "Estamos verificando tu pago" (Thank-you block); "Requieren atención" (admin, planned) |
| **numRef** | Pey's numeric reference (1–7 digits) sent on every push; banks have rejected pushes without it. A per-shop counter | `Shops.numRefSeq`, `Charge.num_ref` (`numRef`) | — |
| **shopKey** | A random 22-character id per shop, used in public URLs instead of the shop domain (Pey webhook path, UCP endpoint) | `Shops.shopKey`, GSI `byShopKey` | — |
| **Thank-you extension** | The checkout UI extension on the Thank-you and Order status pages that shows the head charge's state. Read-only today | `extensions/thank-you-codi/`, `ext_api.py` (`GET /ext/charges`) | "Revisa tu celular", "Pagado ✓", "La solicitud venció" |
| **Mark paid** | Telling Shopify the order is paid with `orderMarkAsPaid`, at most once per order, only after Pey confirms the exact amount. Moves the Charge `PAID` → `SETTLED` | `payment.settle`, `ShopifyAdmin.mark_paid`, `settledBy` claim | "Pagado" (Shopify's status) |
| **Refund** | Not automated. The merchant returns the money from their bank app and records the refund in Shopify; the Charge goes `NEEDS_ATTENTION` → `REFUNDED_MANUAL` | `State.REFUNDED_MANUAL`, event `REFUND_RECORDED` | "Devuelve el pago desde tu app bancaria … y registra el reembolso en Shopify" |
| **Webhook (Shopify)** | A signed (HMAC) Shopify delivery: `orders/create`, `orders/cancelled`, `app/uninstalled`, the three GDPR topics. Deduped by `X-Shopify-Webhook-Id` | `shopify_webhooks.py`, `POST /shopify/webhooks` | — |
| **Webhook (Pey)** | A Standard Webhooks delivery from Pey (`codi.pn.payment_received`), signed with the shop's own `whsec_…` secret. Deduped by `webhook-id` | `pey_webhooks.py`, `POST /pey/webhooks/{shopKey}` | — |
| **UCP** | Universal Commerce Protocol (`2026-08-25`): the open standard AI agents use to discover a store and check out. This app serves one UCP business endpoint per shop | `app/ar2p_checkout/ucp/`, `/s/{shopKey}/ucp/…` | — |
| **AP2** | An open agent-payments mandate standard that UCP can carry. Not implemented; `ar2p`'s spending mandate is a lighter, AP2-inspired JWS | — | — |
| **Mandate** (spending mandate) | The shopper's signed limits for what an agent may buy. This app only verifies it on agent checkout `complete`; issuing and limits live in `ar2p` | `dev.ar2p.spending_mandate` in UCP requests | — |
