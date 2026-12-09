# Charge state machine and repository

| | |
|---|---|
| **Status** | shipped (PR #3, 2026-12-01); called by the worker (PR #7) and the UCP endpoint (PR #8). |
| **Code** | `app/ar2p_checkout/charges/fsm.py` (pure), `repository.py` (boto3), `README.md` (full API) |
| **Related** | [architecture.md §5](../architecture.md#5-charge-state-machine), §7; [ADR 005](../adr/005-uncertain-push-needs-attention.md); US-11 to US-15, US-30; Q-LATE-PAID; [data-infra.md](data-infra.md) |

One place decides which charge state change is legal and writes it safely, so a CoDi payment marks the order paid
exactly once whatever order webhooks, polls, resends and retries arrive in.

## Behavior

- **Pure FSM** (`fsm.py`, no I/O, time passed in as `now`): `State`, `Event`, `TRANSITIONS`, `REPLAYS`, `Charge`
  (frozen; `amount_centavos` int in 1..100,000,000, MXN only), `transition`, `apply`, `payment_event`,
  `check_resend` / `resend`, `settlement_decision`, `ucp_status`.
- Events: `PUSH_ACCEPTED`, `PUSH_REJECTED`, `PUSH_RETRYABLE` (clean 429/503 only), `PAYMENT_RECEIVED`,
  `AMOUNT_MISMATCH`, `EXPIRY_CONFIRMED`, `SUPERSEDED`, `ORDER_MARKED_PAID`, `ORDER_ALREADY_CLOSED`, `REFUND_RECORDED`.
- **Repository** (`ChargeRepository`; tables from `CHARGES_TABLE` / `SHOPS_TABLE`): `create`, `get`, `head`,
  `apply`, `record_payment`, `resend`, `settle(id, now, read_order_status, mark_paid)`, `next_num_ref(shop)`. Shopify
  and Pey are injected callables; the package makes no network calls.
- **Every write is conditional** on the `state` and `version` read. The loser of a race gets `ConcurrentUpdate`,
  re-reads, and its retry is a replay (`Applied.changed is False`).
- **Order record** `order#{shop}#{orderId}` in the Charges table (no `state`, so outside the sparse GSIs):
  - `create` puts it only if absent → one charge per order even if `orders/create` arrives twice.
  - `resend` moves `headChargeId` from the expected old charge and marks the old charge in one transaction → one
    successor, at most one `REQUESTED` per order.
  - `settle` claims `settledBy` with a 60 s lease (`settleLeaseUntil`) before reading the order or calling
    `mark_paid`. A second paid charge finds the slot taken → `NEEDS_ATTENTION`.
  - Crash recovery: `markAttemptedBy` is written just before `mark_paid`. After the lease, `settle` re-reads the
    order: still open → retry; paid and we attempted → `SETTLED` without a second call; paid but we never attempted →
    `NEEDS_ATTENTION`.
- **numRef**: atomic `ADD` on `Shops.numRefSeq`, mod 10^7, skipping 0. The shop row must exist.
- Transitions update only changed fields, so attributes owned by other code (`phoneEnc`, `concept`, `kind`) survive.

## Edge cases

| Case | What happens |
|------|--------------|
| Same payment webhook twice or concurrently | One transition, `version` +1 once |
| Amount differs from the charge | `NEEDS_ATTENTION`; `mark_paid` never called |
| Late payment after `EXPIRED` | `PAID` |
| Payment on a `SUPERSEDED` charge | `PAID`; if the order is already settled → `NEEDS_ATTENTION` |
| Payment on `CREATED` (push outcome unknown) or `FAILED` | `NEEDS_ATTENTION` (ADR 005) |
| Resend on `REQUESTED` younger than 60 s | `ResendNotAllowed` |
| Two charges of one order both paid | One `mark_paid`, the other `NEEDS_ATTENTION` |
| Order already paid or cancelled by someone else | `NEEDS_ATTENTION`, no `mark_paid` |
| `settle` crashes after `mark_paid` succeeded | Retry records `SETTLED` without calling again |
| `mark_paid` takes > 60 s | A second worker may retry after re-reading the order (`shortcut:` in code) |
| Expiry before `expires_at + 30 s` | `TooEarly` |
| Third clean 429/503 | `FAILED` |
| Expiry timer fires after the charge left `REQUESTED` | Replay, no write, so timers don't retry into the DLQ |

## Tests

- `tests/charges/test_fsm.py`: table equals the diagram; every allowed transition; every forbidden transition raises
  (generated); replays; resend cooldown; settlement decisions; UCP mapping; amount/currency validation; hypothesis.
- `tests/charges/test_repository.py` (moto + DynamoDB Local): create idempotent, **duplicate webhook writes once**,
  **settle twice → `mark_paid` once**, stale write rejected, crash recovery, resend moves the head, numRef wraparound.
- `tests/charges/test_properties.py`: random event sequences → never two `SETTLED`, never two `REQUESTED`,
  `mark_paid` at most once.
- `tests/charges/test_concurrency.py` (DynamoDB Local, 8 threads): one winner per race; numRef 320 values, no
  duplicates. Skips cleanly when `:8000` is down.
- E2, E3, E4, E12 end to end once the worker exists.

## Open

- UCP status for states §5 didn't list (`CREATED`, `PAID`, `SUPERSEDED`, `NEEDS_ATTENTION` → `complete_in_progress`;
  `REFUNDED_MANUAL` → `canceled`): PR #3 defaults, awaiting the maintainer.
- Logging and metrics (`charge.paid`, `charge.needs_attention`, `paid_via`, `ChargeNeedsAttention`) belong to the
  handlers that call this package.
- No `tests/conftest.py` guard against `PEY_API_KEY` yet (`.claude/rules/testing.md` asks for one).
