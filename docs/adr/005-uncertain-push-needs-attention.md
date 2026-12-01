# 005: An uncertain push outcome goes to NEEDS_ATTENTION, never a blind resend

Status: proposed, in PR #3 (Nov 30, 2026)

## Context

Pey has no sandbox and no idempotency key on `POST /codi/pn`. If the create call times out, resets, or returns a 5xx
other than a clean 503, Pey may still have sent the push to the buyer's phone. Re-sending blindly could charge the
buyer twice. Pey also has no failure, decline or expiry event: only `codi.pn.payment_received`. Feature:
[Charge state machine](../features/charge-state-machine.md). Stories: US-13, US-30.

## Decision

- Only a **clean 429 or 503** (Pey rejected the request) is retryable: event `PUSH_RETRYABLE`, the charge stays
  `CREATED`, and the third one becomes `FAILED`.
- A timeout, connection reset or any other 5xx is `PeyOutcomeUnknown` in the Pey client. No FSM event fires, the
  charge stays `CREATED`, and it **must not be re-pushed** automatically.
- If a payment later arrives for a charge we never confirmed (`CREATED`, or `FAILED` after a 5xx Pey actually
  processed), the charge goes to `NEEDS_ATTENTION`. The money moved, but an unconfirmed push is never auto-marked
  paid. So `FAILED` is not terminal.
- The same goes for any payment whose amount differs from the charge, and for a second paid charge on an order that
  is already settled.

Code: `app/ar2p_checkout/charges/fsm.py` (`TRANSITIONS`, comments on `PUSH_RETRYABLE`) in PR #3.

## Alternatives

| Option | Why not |
|--------|---------|
| Retry every 5xx and timeout with backoff | Can send two pushes for one order; the buyer may approve both |
| Look up our `chargeId` in `GET /transaction/api-key` before retrying | The right long-term rule, but whether PENDING pushes and `metadata` show up there is unknown until live run L4 (Q-PEY-PENDING) |
| Mark an unconfirmed-but-paid charge `SETTLED` automatically | Marks an order paid on a charge we can't tie to it with certainty |

## Consequences

- The buyer sees "Revisa tu app bancaria" and the merchant can resend by hand; the operator sees the charge in
  "Requieren atención" and the `ChargeNeedsAttention` alarm.
- The [architecture diagram](../architecture.md#5-charge-state-machine) gains edges §5 of the planning docs didn't
  draw (`CREATED | FAILED → NEEDS_ATTENTION`, `SUPERSEDED → PAID`).
- Planning `TESTING.md` §2 said "429/503 → retryable", and planning `ARCHITECTURE.md` §5 drew `CREATED → CREATED`
  on any 429/5xx; this ADR narrows that to clean 429/503.
- Revisit once Q-PEY-PENDING is answered: a lookup-before-retry could replace the manual step.
