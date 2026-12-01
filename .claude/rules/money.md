---
paths:
  - "packages/**/*.py"
  - "services/**/*.py"
  - "app/**/*.py"
---

# Money

- **`Decimal` in Python, always.** Never `float` for an amount, not even transiently. Parse Shopify decimal strings
  with `Decimal(s)`. `float(` near an amount is a review finding.
- **Integer centavos at boundaries** (storage, queue messages, UCP minor units):
  `centavos = int((Decimal(s) * 100).quantize(Decimal(1), ROUND_HALF_UP))`.
- **Pey takes a JSON `number` in MXN with 2 decimals.** Convert once, at the Pey client edge: `centavos / 100` as a
  2-decimal value. Nowhere else.
- Reject: non-MXN currency, amounts ≤ 0, more than 2 decimals, above 1,000,000 MXN (the `/codi/pn` max).
- **Live cap:** the Pey client refuses any amount above `PEY_MAX_LIVE_AMOUNT` (default `0.01`) unless Jose raises it.
  Outside `STAGE=prod`, the client refuses any payer phone other than `CODI_TEST_PHONE`.
- Amount on a webhook must equal the charge amount; a mismatch → `NEEDS_ATTENTION`, never mark paid.
- Phone and amount for an agent payment come from the **mandate and the checkout**, never from tool input.
- Never reconcile by `concept`; use `transactionId` and `metadata` (`chargeId`, `shop`, `ref`, scalars, no PII).
