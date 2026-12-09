# S04: Draft orders on Admin API 2026-10 (agent path)

| | |
|---|---|
| **Date** | Dec 1, 2026 |
| **Status** | Verified offline against shopify.dev 2026-10 docs and the schema validator. **Live check pending** (steps below). The app has been installed on the dev store since Dec 2, so the steps can run now; no live result is recorded yet. |
| **Answers** | Q-DRAFT, Q-SHOP-DRAFT-PENDING (repo `docs/open-questions.md`, PR #5) |
| **Decision** | [ADR 009](../adr/009-agent-orders-complete-with-receipt-terms.md) |

## Question

1. `draftOrderComplete(paymentPending: true)` is deprecated in 2026-10. What replaces it for "turn the draft
   into an order now, mark it paid when the CoDi payment arrives"?
2. How does an agent order end **Paid** after CoDi settles, and can it reuse the checkout path's settle step
   (`orderMarkAsPaid`, once per order, PR #3/#7)?
3. Which `DraftOrderInput` fields exist in 2026-10 for the plan's draft (`reserveInventoryUntil`,
   `presentmentCurrencyCode`, the shipping line)?

## What I did

- Searched the 2026-10 Admin docs with the Shopify AI toolkit (`search_docs`, `--api admin --version 2026-10`,
  telemetry opted out) and validated every GraphQL document the app sends with its validator (`validate.mjs`,
  same version). All 9 documents are **VALID**; they live in `app/ar2p_checkout/ucp/admin.py` and
  `app/ar2p_checkout/shopify_admin.py`.
- Modeled the observed semantics in `tests/ucp/fake_shopify.py` and ran the whole flow locally
  (`scripts/e2e_ucp_agent.py`).

## Result

### 1. `paymentPending` is replaced by payment terms

From the 2026-10 `draftOrderComplete` reference
(<https://shopify.dev/docs/api/admin-graphql/2026-10/mutations/draftOrderComplete>):

- Arguments: `id: ID!`, `paymentGatewayId: ID` ("The gateway for the completed draft order"), `sourceName:
  String`, and `paymentPending: Boolean` marked **Deprecated** (default `false`).
- "You can complete a draft order with different payment scenarios: **Mark the order as paid immediately. Set
  the order as payment pending using payment terms.** Specify a custom payment amount. Select a specific payment
  gateway."
- "Requires `write_draft_orders` access scope. Also: The user must have access to mark as paid, or set payment
  terms."

So the replacement is **payment terms on the draft**: `DraftOrderInput.paymentTerms: PaymentTermsInput`
(`paymentTermsTemplateId`, `paymentSchedules`;
<https://shopify.dev/docs/api/admin-graphql/2026-10/input-objects/PaymentTermsInput>), with the template from
`paymentTermsTemplates(paymentTermsType: RECEIPT)` ("Due on receipt", `paymentTermsType: RECEIPT`;
<https://shopify.dev/docs/api/admin-graphql/2026-10/queries/paymentTermsTemplates>). The template id must be read
from the shop, never hard-coded (the docs' example id `gid://shopify/PaymentTermsTemplate/1` is illustrative).

**Danger, verified in the docs:** completing a draft with neither payment terms nor a payment amount takes the
default scenario, "mark the order as paid immediately". An agent order completed that way would be Paid before any
money moved. The app therefore refuses to complete any draft whose `paymentTerms.paymentTermsType` isn't
`RECEIPT` (`DraftFields.paymentTerms`, needs `read_payment_terms`).

`paymentGatewayId` is **not** needed: we don't pick a gateway; a manual payment method's gateway id has no Admin
query we could find (Q-SHOP-MANUAL stays open, but it no longer blocks the agent path).

### 2. Paid after settle: the existing path, unchanged

The order created from a "due on receipt" draft is payment-pending: `displayFinancialStatus` `PENDING`, with
`totalOutstandingSet` = the total. That is exactly what the checkout path's settle step expects
(`payment.settle` → `orderMarkAsPaid` only if `PENDING`/`PARTIALLY_PAID` and the outstanding equals the charge).
`orderMarkAsPaid` docs (2026-10): "An order can be marked as paid only if it has a positive outstanding balance
and its financial status isn't already PAID", for "payments received outside the standard checkout process".

So the agent Charge is an ordinary Charge keyed by the **order** id, and Pey's `codi.pn.payment_received`
settles it through the unchanged worker path.

### 3. Draft input fields (all validated against 2026-10)

`lineItems[{variantId, quantity}]`, `email`, `shippingAddress` (`MailingAddressInput`: `firstName lastName
address1 address2 city provinceCode zip countryCode`; `province`, a state name, is deprecated but
still accepted and is used only when the agent sends a name instead of a code), `shippingLine{title, priceWithCurrency{amount,
currencyCode}}` (`price` is deprecated), `tags`, `reserveInventoryUntil`, `presentmentCurrencyCode`,
`paymentTerms{paymentTermsTemplateId}`. Totals read back: `subtotalPriceSet`, `totalShippingPriceSet`,
`totalTaxSet`, `totalPriceSet` (`shopMoney`), `taxesIncluded`, `lineItems{title quantity variant{id}
originalUnitPriceSet discountedTotalSet}`, `order{id name statusPageUrl}`.

Scopes the validator reports beyond the planned ones: **`read_legal_policies`** (`shop.shopPolicies`, for the
checkout `links`) and **`read_payment_terms`** (the draft's `paymentTerms`). Setting terms through
`DraftOrderInput.paymentTerms` may also need `write_payment_terms` (the standalone `paymentTermsCreate` does);
the docs don't say for the draft input, so the live check confirms it.

## Not verified offline (live check, the maintainer)

Nothing here needs Pey or money. On the dev store, after the app install, with the Admin API at 2026-10 and
the scopes `read_products,write_draft_orders,read_orders,write_orders,read_legal_policies,read_payment_terms`
(+ `write_payment_terms` if step 2 errors):

1. `query { paymentTermsTemplates(paymentTermsType: RECEIPT) { id paymentTermsType } }` → note the id.
2. `draftOrderCreate` with one variant, a Mexican `shippingAddress`, `shippingLine` "Envío" 99.00 MXN,
   `presentmentCurrencyCode: MXN`, `reserveInventoryUntil` now + 15 min, and `paymentTerms:
   {paymentTermsTemplateId: <id>}`. Expect no `userErrors`; `paymentTerms.paymentTermsType` = `RECEIPT`;
   `totalPriceSet` = items + 99.00 (check whether IVA is included: `taxesIncluded`).
3. `draftOrderComplete(id:)` with no other argument. Expect an order; in the admin it shows **Payment pending**.
   Query `order(id){ displayFinancialStatus totalOutstandingSet{shopMoney{amount}} paymentGatewayNames }`:
   expect `PENDING`, outstanding = the draft total. Record `paymentGatewayNames` (expected empty or "manual").
4. Complete the same draft again: record the `userErrors` message (the app never does this; it re-reads
   `draftOrder.order` first).
5. `orderMarkAsPaid(input:{id})` on that order → `PAID`, outstanding 0. A second call → record the error
   (Q-SHOP-MARKPAID-TWICE).
6. Check that `orders/create` fired for the order and that the worker ignored it (its gateway isn't "Pagar con
   CoDi (pey)"); the logs show `order.ignored`.
7. Repeat step 3 for a draft **without** `paymentTerms` on a throwaway draft and confirm the order is created
   **Paid**: this is the case the app refuses, so the guard is justified.
8. Delete the test orders and drafts.

If step 3 shows anything other than `PENDING`, stop the agent path (turn `agentSalesEnabled` off) and fall back
to the docs' earlier plan: complete the draft only after the payment (ADR 009, option B).
