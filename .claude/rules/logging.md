---
paths:
  - "packages/**/*.py"
  - "services/**/*.py"
  - "app/**/*.py"
  - "tools/**/*.py"
---

# Logging

- Structured JSON only (Lambda Powertools `Logger`). No `print`, no f-string-only messages.
- Every entry: `message`, `event` (`<object>.<action>`, e.g. `charge.paid`, `webhook.duplicate`), and the correlation
  id `chargeId` when one exists. Add `shop`, `mandateId`, `transactionId` as context, never as message text.
- **Never log:** the Pey API key, any `Authorization` header, Pey webhook secrets (`whsec_…`), Shopify client secret
  or access/refresh tokens, mandate codes or secrets, CLABE, full phone numbers, names, addresses, full request or
  response bodies.
- **Phones are masked** to first 2 + last 2: `55******78`. Use the shared `mask_phone()` helper; don't hand-roll it.
- HTTP debug logging (httpx event hooks) must redact headers before logging. Exceptions from the Pey client carry
  `requestId` and status, not the request body.
- Errors: log the exception object (`logger.exception(...)`) with the event name; don't stringify away the type.
- Levels: `debug` (local only), `info` (normal transitions), `warning` (recoverable: retry, duplicate webhook),
  `error` (needs a human: `NEEDS_ATTENTION`, DLQ, signature failure spike).
- Retention 14 days. Metrics (`SecondsToPaid`, `paid_via=poll|webhook`) via Powertools `Metrics`, not log parsing.
