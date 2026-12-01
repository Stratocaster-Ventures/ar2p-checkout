# ADR 009: Agent checkouts complete into a payment-pending order, then reuse the checkout settle path

- **Status:** accepted (PR #8); the S04 live check is still pending
- **Date:** Dec 1, 2026
- **Spike:** [S04](../spikes/S04-draft-orders.md)

## Context

The agent path (UCP checkout sessions over Shopify draft orders, completed with `dev.ar2p.codi_push`) needs an
order that ends Paid when the CoDi payment arrives. `draftOrderComplete(paymentPending: true)`, the old way to
create an unpaid order from a draft, is deprecated in Admin API 2026-10. The checkout path (PR #7) already has a
hardened settle step: one Charge per order, conditional FSM writes, the push-intent lease (ADR 008), and
`orderMarkAsPaid` at most once per order.

## Options

| | Option | For | Against |
|---|---|---|---|
| A | **Draft with "due on receipt" payment terms; `draftOrderComplete` at `complete`, before the push**; the Charge is keyed by the new order; Pey's webhook settles it with the existing `orderMarkAsPaid` | Reuses the Charge FSM, push, webhook, expiry and settle code unchanged. Inventory is committed when the buyer commits. The order exists for the merchant to see while the bank app asks. | Unpaid agent orders exist when the buyer never approves (they need cancelling later). Needs payment-terms scopes. If terms are missing, completing would mark the order Paid: must be guarded. |
| B | Keep the draft until payment; on PAID, `draftOrderComplete(id)` with no terms (marks it paid) | No unpaid orders. The planning docs' default. | A second settle path for drafts (the worker's settle reads orders), a Charge keyed by a draft id the FSM's order guard doesn't model, and the inventory reservation can lapse between push and payment (stock sold out under a paid buyer). |
| C | `orderCreate` directly with a pending financial status | No drafts | Shopify doesn't compute totals, taxes or shipping for us; the agent path would compute money itself. Rejected outright. |

## Decision

**Option A.** It's the documented 2026-10 replacement for `paymentPending` (S04) and it keeps every
money-moving step on code that is already reviewed and tested. Guards:

- The draft is created with `paymentTerms: {paymentTermsTemplateId: <the shop's RECEIPT template>}`; the app
  refuses to create a checkout when the shop has no such template, and refuses to complete a draft whose terms
  aren't `RECEIPT` (otherwise Shopify would mark the order paid immediately).
- After completion the app re-reads the order: it must be `PENDING`, MXN, with outstanding equal to the amount
  the purchase authorization signed; otherwise no push.
- The draft completes at most once: a lease on the checkout, plus re-reading `draftOrder.order` before
  completing.

## Consequences

- New scopes: `read_legal_policies`, `read_payment_terms` (and maybe `write_payment_terms`, S04 step 2).
- An agent order whose CoDi request is never approved stays payment-pending. Cancelling it (and releasing stock)
  after the final expiry is follow-up work (Q-UCP-ABANDONED).
- Shopify sends `orders/create` for agent orders; the checkout path ignores them (wrong gateway), and the Charge
  is idempotent per order even if it didn't.
- Fallback if the live check fails: Option B, behind the same UCP API.
