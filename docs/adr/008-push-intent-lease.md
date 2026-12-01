# 008: Record a push intent with a lease before calling Pey

Status: proposed, in the codi-checkout-payment PR (Dec 1, 2026)

## Context

`POST /codi/pn` has no idempotency key, and a second push can charge the buyer twice. [ADR 005](005-uncertain-push-needs-attention.md)
covers the uncertain outcomes the Pey client can see: timeout, reset, other 5xx, `PeyOutcomeUnknown`. One case is
outside the client: the worker dies (Lambda timeout, OOM, crash) **after** Pey accepted the push but **before** we
recorded `REQUESTED`. SQS then redelivers `orders/create`, the charge is still `CREATED`, and a naive worker pushes
again. Two workers can also take the same message at once (SQS is at-least-once). Feature:
[CoDi payment in the checkout](../features/codi-checkout-payment.md). Stories: US-15, US-30.

## Decision

- Before calling Pey, the worker runs `ChargeRepository.claim_push`, one conditional update on the charge:
  `SET pushAttempt = attempt, pushLeaseUntil = now + 90 s`, only if `state = CREATED`, `version` is unchanged, and
  `pushAttempt` is absent or lower than the current `attempt`.
  - **GO**: the claim succeeded, so push.
  - **IN_FLIGHT**: the same attempt is claimed and the lease is live, so another worker may be pushing. Raise
    `RetryLater` (SQS redelivers).
  - **UNCERTAIN**: the same attempt is claimed and the lease has run out, but the charge is still `CREATED`. A push
    may exist, so the charge goes to `NEEDS_ATTENTION` with the new event `PUSH_UNCERTAIN` and is never pushed
    again.
- `PeyOutcomeUnknown` also fires `PUSH_UNCERTAIN`. That fills in ADR 005: the charge doesn't stay `CREATED`, so
  the operator sees it in `NEEDS_ATTENTION` and the `ChargeNeedsAttention` alarm fires.
- A clean 429/503 (`PUSH_RETRYABLE`) bumps `attempt`, so the next attempt claims afresh. That is the only
  automatic re-push.
- The lease (90 s) is longer than the Pey client's create deadline (20 s) and the worker timeout (60 s).
- A payment webhook for a `CREATED` charge whose lease is live means the webhook beat our own create response. It
  is retried (`RetryLater`) rather than sent to `NEEDS_ATTENTION`.
- A missing or invalid phone moves the charge to `FAILED` (`PUSH_REJECTED`, error `phone_missing` /
  `phone_invalid`), without a push, so the merchant can see why.

## Alternatives

| Option | Why not |
|--------|---------|
| Lookup-before-retry in `GET /transaction/api-key` on every redelivery | Whether PENDING pushes are listed right away is unknown (Q-PEY-PENDING); a miss proves nothing |
| No marker; rely on SQS not redelivering | SQS is at-least-once, and a crashed Lambda's message always comes back |
| A marker without a lease | Can't tell a worker that is still pushing from a dead one: either double pushes or false alarms |
| Keep the charge `CREATED` on `PeyOutcomeUnknown` (ADR 005 as written) | Nobody is alerted unless a payment arrives; a redelivery then sees `CREATED` |

## Consequences

- The FSM gains `CREATED --PUSH_UNCERTAIN--> NEEDS_ATTENTION`. A later payment on that charge is a replay (no
  write). The merchant reconciles it by hand, as with any `NEEDS_ATTENTION`.
- Two new Charge attributes, `pushAttempt` and `pushLeaseUntil` (number, epoch seconds). The FSM model doesn't map
  them, so transitions leave them alone.
- Tests: `test_worker_dying_mid_push_never_pushes_again`, `test_unknown_outcome_needs_attention_and_is_never_resent`,
  `test_webhook_before_the_push_is_recorded_waits`, and the interleaving property test.
- The planned Thank-you block (US-12) will need a way out of `FAILED (phone_*)` once the buyer enters a phone
  (Q-PHONE-FAILED).
