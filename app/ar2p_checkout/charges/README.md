# `ar2p_checkout.charges`

The Charge state machine (`fsm.py`, pure, no I/O, no clock) and its DynamoDB repository (`repository.py`).
The spec is [`docs/architecture.md`](../../../docs/architecture.md) §5 (states and rules), §6 (money, numRef) and §7
(`Charges`, `Shops`).

One **Charge** = one Pey payment request. An order can have several charges over time (resends), but at most one
is `REQUESTED` at a time and at most one marks the order paid.

```mermaid
stateDiagram-v2
  [*] --> CREATED: order/checkout needs CoDi
  CREATED --> REQUESTED: POST /codi/pn 200 (store transactionId, codiId)
  CREATED --> FAILED: Pey 4xx (INVALID_STATE, INVALID_PARAMETER…)
  CREATED --> CREATED: Pey 429/5xx (retry w/ backoff, max 3)
  CREATED --> NEEDS_ATTENTION: push outcome unknown or worker died mid-push (ADR 008)
  REQUESTED --> PAID: webhook codi.pn.payment_received OR poll status=PAID
  REQUESTED --> EXPIRED: expires_at + 30s and poll status=PENDING
  EXPIRED --> PAID: late webhook/poll PAID (money arrived; still honor)
  REQUESTED --> SUPERSEDED: merchant/buyer resend (new Charge created)
  PAID --> SETTLED: orderMarkAsPaid / draftOrderComplete OK
  PAID --> NEEDS_ATTENTION: order already paid/cancelled → duplicate payment
  SETTLED --> [*]
  FAILED --> [*]
  NEEDS_ATTENTION --> REFUNDED_MANUAL: merchant returns via bank app, records refund
  REFUNDED_MANUAL --> [*]
```

Edges the §5 rules add to the diagram:

- `SUPERSEDED --> PAID`: a payment on a superseded charge still counts.
- `REQUESTED | EXPIRED | SUPERSEDED --> NEEDS_ATTENTION` on an amount mismatch.
- `CREATED | FAILED --> NEEDS_ATTENTION` on any payment. The push may have reached the buyer even though we never
  confirmed it: the create call timed out (`PeyOutcomeUnknown`, the charge stays CREATED), or Pey processed a
  request it answered with a 5xx. The money moved, but an unconfirmed request is never marked paid automatically.
  So FAILED is not terminal.

`PUSH_RETRYABLE` is only for a clean 429/503, where Pey rejected the request (`ar2p`'s `docs/reference/pey-api.md` §11). The full table is
`fsm.TRANSITIONS`.

## Public API

Pure (`fsm.py`, all times passed in as `now`):

| Name | What it does |
|---|---|
| `State`, `Event` | The states and events. Events: `PUSH_ACCEPTED`, `PUSH_REJECTED`, `PUSH_RETRYABLE`, `PUSH_UNCERTAIN`, `PAYMENT_RECEIVED`, `AMOUNT_MISMATCH`, `EXPIRY_CONFIRMED`, `SUPERSEDED`, `ORDER_MARKED_PAID`, `ORDER_ALREADY_CLOSED`, `REFUND_RECORDED` |
| `Charge` | Frozen dataclass. `amount_centavos` must be an `int` in 1..100,000,000; currency MXN only |
| `transition(state, event)` | Next state; a replay returns `state`; anything else raises `ForbiddenTransition` |
| `apply(charge, event, now, **fields)` | New `Charge` with `version + 1` and timestamps set; the same object on a replay. Raises `TooEarly` for an expiry before `expires_at + 30 s`. The third `PUSH_RETRYABLE` becomes `FAILED` |
| `payment_event(charge, amount_centavos)` | `PAYMENT_RECEIVED` or `AMOUNT_MISMATCH` |
| `check_resend` / `resend(old, new_id, now)` | Resend from `EXPIRED`, or from `REQUESTED` after 60 s (→ `SUPERSEDED`); once per charge. Raises `ResendNotAllowed` |
| `settlement_decision(claim, order_status)` | The order guard: `MARK_PAID`, `ALREADY_SETTLED` or `NEEDS_ATTENTION` |
| `ucp_status(state_or_None)` | UCP checkout status (§5 table) |

Repository (`ChargeRepository(charges_table=None, shops_table=None, dynamodb=None)`; table names default to
`CHARGES_TABLE` / `SHOPS_TABLE`, and boto3 picks the endpoint, so DynamoDB Local is
`AWS_ENDPOINT_URL_DYNAMODB=http://localhost:8000`):

| Method | What it does |
|---|---|
| `create(charge)` | First charge of an order. Idempotent per shop + order: a repeat returns the existing one |
| `get(id)`, `head(shop, order_id)` | Consistent reads; `head` is the order's latest charge |
| `apply(id, event, now, **fields)` → `Applied(charge, changed)` | Conditional update on `state` + `version` |
| `record_payment(id, amount_centavos, now)` | Webhook or poll said PAID |
| `resend(old_id, new_id, now)` | One transaction: old charge updated, order head moved, new charge put |
| `settle(id, now, read_order_status, mark_paid)` | `PAID` → `SETTLED` or `NEEDS_ATTENTION`. Shopify is injected: `read_order_status(charge) -> OrderStatus`, `mark_paid(charge)` |
| `claim_push(charge, now)` → `PushClaim` | Push-intent lease before calling Pey: `GO`, `IN_FLIGHT` (retry later) or `UNCERTAIN` (never push again; ADR 008) |
| `push_in_flight(id, now)` | True while the push-intent lease of the charge's current attempt is live (a cleanly rejected attempt is over) |
| `by_txn(transaction_id)` | Charge by Pey `transactionId` (GSI `byTxn`, eventually consistent) |
| `due(state, before)` | Charges in `state` with `expiresAt < before` (GSI `byStateDue`), for the sweeper |
| `next_num_ref(shop)` | Atomic `ADD` on `Shops.numRefSeq`, mod 10^7, skipping 0. The shop row must exist |

Errors: `ForbiddenTransition`, `TooEarly`, `ResendNotAllowed`, `ConcurrentUpdate` (re-read and retry),
`ChargeNotFound`; all subclass `ChargeError`.

## Idempotency rules

- **Every write is conditional** on the `state` and `version` that were read. Of two writers racing from the same read,
  exactly one wins; the loser gets `ConcurrentUpdate` and retries, and the retry is then a replay.
- **Replays write nothing** (`Applied.changed is False`): any payment notice once the charge is `PAID` or later, and
  any event redelivered to the state it already produced, and the expiry timer once the charge has left
  REQUESTED (PAID, SETTLED, SUPERSEDED, …), so timers of paid charges don't retry into the DLQ (`fsm.REPLAYS`). Duplicate and out-of-order webhooks are
  safe to process. Webhook-id dedupe in `Events` sits in front of this and is not part of this package.
- **One order head item** in the Charges table (`chargeId = order#{shop}#{orderId}`, no `state`, so it stays out of
  the sparse GSIs) holds `headChargeId`, `settledBy`, `settleLeaseUntil` and `markAttemptedBy`:
  - `create` puts it only if absent, so `orders/create` delivered twice makes one charge.
  - `resend` moves `headChargeId` only from the expected old charge, and marks the old charge in the same
    transaction, so concurrent resends create one successor and there is at most one `REQUESTED` per order.
  - `settle` claims `settledBy` (with a 60 s lease) before it reads the Shopify order or calls `mark_paid`. A second paid charge of the same
    order finds the slot taken and goes to `NEEDS_ATTENTION`; so does a charge whose order was already paid or
    cancelled. `mark_paid` is called at most once per order unless the first call failed or outlived the lease.
- **Crash recovery.** Just before calling `mark_paid`, `settle` writes `markAttemptedBy` on the order head. If the
  call raises or the worker dies, the charge stays `PAID` with the claim. After the lease, `settle` re-reads the
  order: still open → retry `mark_paid`; paid and we had attempted → record `SETTLED` without calling it again;
  paid but we never attempted (someone else paid it) → `NEEDS_ATTENTION`.
- **Money** is integer centavos on the charge and in DynamoDB. A payment whose amount differs goes to
  `NEEDS_ATTENTION` and is never marked paid.

## Attributes

Charge attributes are the camelCase names from §7.1 (`chargeId`, `amountCentavos`, `peyTransactionId`, `numRef`,
…), plus `orderKey` (`{shop}#{orderId}`, the `byOrder` GSI key) and `requestedAt` (for the resend cooldown).
Datetimes must be timezone-aware. They are stored as ISO 8601 strings normalized to UTC, so they sort
chronologically. The settle lease `settleLeaseUntil` is epoch seconds stored as a number, so it is compared
numerically. Attributes this package doesn't model (`phoneEnc`, `concept`, `kind`, `pushAttempt`, `pushLeaseUntil`, …) are
left untouched by transitions.
