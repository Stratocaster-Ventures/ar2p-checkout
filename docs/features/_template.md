# Feature name

| | |
|---|---|
| **Status** | planned \| in PR #n \| shipped (date) |
| **Code** | paths to the handlers, modules, extension and infra this feature lives in |
| **Related** | ADRs, user stories (`US-NN`), open questions (`Q-…`), other feature docs |

## Behavior

What it does, from the outside in: inputs, outputs, states and transitions, who calls it. Tables and diagrams over
prose. Only fields that exist in `spec/pey-openapi.json`, Shopify `2026-10`, the pinned UCP version or our own schemas.

## Edge cases

Retries, duplicates, timeouts, concurrency, expiry, bad input, and what happens in each.

## Tests

Which test files prove the behavior, and which scenarios (`E…`) in [reference/testing.md](../reference/testing.md)
cover it end to end.
