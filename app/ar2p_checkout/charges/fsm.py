"""Charge state machine (docs/architecture.md §5). Pure: no I/O, no clock; callers pass `now`."""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any


class State(StrEnum):
    CREATED = "CREATED"
    REQUESTED = "REQUESTED"
    PAID = "PAID"
    EXPIRED = "EXPIRED"
    SUPERSEDED = "SUPERSEDED"
    SETTLED = "SETTLED"
    FAILED = "FAILED"
    NEEDS_ATTENTION = "NEEDS_ATTENTION"
    REFUNDED_MANUAL = "REFUNDED_MANUAL"


class Event(StrEnum):
    PUSH_ACCEPTED = "PUSH_ACCEPTED"  # POST /codi/pn 200
    PUSH_REJECTED = "PUSH_REJECTED"  # Pey 4xx
    # Only a clean 429/503 (Pey rejected the request; ar2p's docs/reference/pey-api.md §11). A timeout,
    # reset or other 5xx is `PeyOutcomeUnknown` in the Pey client: no event, the charge stays CREATED and
    # must not be re-pushed.
    PUSH_RETRYABLE = "PUSH_RETRYABLE"
    # `PeyOutcomeUnknown`, or a worker that died mid-push (push-intent lease ran out): the push may have
    # reached the buyer, so never push again; a human looks at it (ADR 005, ADR 008).
    PUSH_UNCERTAIN = "PUSH_UNCERTAIN"
    PAYMENT_RECEIVED = "PAYMENT_RECEIVED"  # webhook codi.pn.payment_received or poll PAID, amount matches
    AMOUNT_MISMATCH = "AMOUNT_MISMATCH"  # payment arrived with a different amount
    EXPIRY_CONFIRMED = "EXPIRY_CONFIRMED"  # expires_at + 30 s passed and poll still PENDING
    SUPERSEDED = "SUPERSEDED"  # resend from REQUESTED after the cooldown
    ORDER_MARKED_PAID = "ORDER_MARKED_PAID"  # orderMarkAsPaid / draftOrderComplete OK
    ORDER_ALREADY_CLOSED = "ORDER_ALREADY_CLOSED"  # order paid/cancelled, or another charge settled it
    REFUND_RECORDED = "REFUND_RECORDED"  # merchant returned the money and recorded it


S, E = State, Event

TRANSITIONS: dict[tuple[State, Event], State] = {
    (S.CREATED, E.PUSH_ACCEPTED): S.REQUESTED,
    (S.CREATED, E.PUSH_REJECTED): S.FAILED,
    (S.CREATED, E.PUSH_RETRYABLE): S.CREATED,
    (S.CREATED, E.PUSH_UNCERTAIN): S.NEEDS_ATTENTION,
    (S.REQUESTED, E.PAYMENT_RECEIVED): S.PAID,
    (S.EXPIRED, E.PAYMENT_RECEIVED): S.PAID,  # late payment: the money arrived, still honor it
    (S.SUPERSEDED, E.PAYMENT_RECEIVED): S.PAID,  # payment on a superseded charge still counts
    (S.REQUESTED, E.AMOUNT_MISMATCH): S.NEEDS_ATTENTION,
    (S.EXPIRED, E.AMOUNT_MISMATCH): S.NEEDS_ATTENTION,
    (S.SUPERSEDED, E.AMOUNT_MISMATCH): S.NEEDS_ATTENTION,
    # A push whose outcome we never confirmed (CREATED after PeyOutcomeUnknown, FAILED after a 5xx Pey
    # actually processed) can still be paid: the money moved, but never auto-mark an unconfirmed push paid.
    (S.CREATED, E.PAYMENT_RECEIVED): S.NEEDS_ATTENTION,
    (S.CREATED, E.AMOUNT_MISMATCH): S.NEEDS_ATTENTION,
    (S.FAILED, E.PAYMENT_RECEIVED): S.NEEDS_ATTENTION,
    (S.FAILED, E.AMOUNT_MISMATCH): S.NEEDS_ATTENTION,
    (S.REQUESTED, E.EXPIRY_CONFIRMED): S.EXPIRED,
    (S.REQUESTED, E.SUPERSEDED): S.SUPERSEDED,
    (S.PAID, E.ORDER_MARKED_PAID): S.SETTLED,
    (S.PAID, E.ORDER_ALREADY_CLOSED): S.NEEDS_ATTENTION,
    (S.NEEDS_ATTENTION, E.REFUND_RECORDED): S.REFUNDED_MANUAL,
}

_PAYMENT_EVENTS = (E.PAYMENT_RECEIVED, E.AMOUNT_MISMATCH)
_POST_PAYMENT = (S.PAID, S.SETTLED, S.NEEDS_ATTENTION, S.REFUNDED_MANUAL)
# The expiry timer fires for every pushed charge; once it is no longer REQUESTED the timer has nothing to do.
_PAST_REQUESTED = (S.PAID, S.SETTLED, S.SUPERSEDED, S.FAILED, S.NEEDS_ATTENTION, S.REFUNDED_MANUAL)

# Redelivered or overtaken events: no write, no side effect. An event that already moved the charge to
# `dst` arriving again at `dst`; any payment notice once the charge is past payment (duplicate/out-of-order
# webhook or poll); the expiry timer on a charge that already left REQUESTED.
REPLAYS: frozenset[tuple[State, Event]] = frozenset(
    {(dst, ev) for (src, ev), dst in TRANSITIONS.items() if src != dst}
    | {(st, ev) for st in _POST_PAYMENT for ev in _PAYMENT_EVENTS}
    | {(st, E.EXPIRY_CONFIRMED) for st in _PAST_REQUESTED}
)
assert not REPLAYS & TRANSITIONS.keys()

TERMINAL = frozenset({S.SETTLED, S.REFUNDED_MANUAL})  # FAILED is not: a late payment can still arrive
MAX_PUSH_ATTEMPTS = 3
MAX_AMOUNT_CENTAVOS = 100_000_000  # /codi/pn max: 1,000,000 MXN
EXPIRY_GRACE = timedelta(seconds=30)
RESEND_COOLDOWN = timedelta(seconds=60)

# §5 "UCP checkout status mapping". Rows marked * are not in §5 (see README "Open questions").
UCP_STATUS: dict[State | None, str] = {
    None: "ready_for_complete",
    S.CREATED: "complete_in_progress",  # *
    S.REQUESTED: "complete_in_progress",
    S.PAID: "complete_in_progress",  # * settling
    S.SUPERSEDED: "complete_in_progress",  # * a newer charge is the live one
    S.EXPIRED: "incomplete",
    S.FAILED: "incomplete",
    S.SETTLED: "completed",
    S.NEEDS_ATTENTION: "complete_in_progress",  # * money may have moved; never invite a second charge
    S.REFUNDED_MANUAL: "canceled",  # *
}


class ChargeError(Exception):
    pass


class ForbiddenTransition(ChargeError):
    def __init__(self, state: State, event: Event) -> None:
        super().__init__(f"{event} not allowed in {state}")
        self.state, self.event = state, event


class ResendNotAllowed(ChargeError):
    pass


class TooEarly(ChargeError):
    pass


@dataclass(frozen=True)
class Charge:
    charge_id: str
    shop: str
    order_id: str
    amount_centavos: int
    created_at: datetime
    currency: str = "MXN"
    state: State = S.CREATED
    version: int = 0
    attempt: int = 0
    num_ref: int | None = None
    pey_transaction_id: str | None = None
    codi_id: str | None = None
    requested_at: datetime | None = None
    expires_at: datetime | None = None
    paid_at: datetime | None = None
    settled_at: datetime | None = None
    superseded_by: str | None = None
    error: str | None = None

    def __post_init__(self) -> None:
        # bool is an int subclass; reject it and anything that is not a positive whole number of centavos
        amt = self.amount_centavos
        if type(amt) is not int or not 0 < amt <= MAX_AMOUNT_CENTAVOS:
            raise ValueError("amount_centavos must be an int in 1..100,000,000 (1,000,000 MXN)")
        if self.currency != "MXN":
            raise ValueError("only MXN is supported")


def transition(state: State, event: Event) -> State:
    """Next state. A replay returns `state` unchanged; anything else not in the table raises."""
    if (state, event) in REPLAYS:
        return state
    try:
        return TRANSITIONS[(state, event)]
    except KeyError:
        raise ForbiddenTransition(state, event) from None


def is_replay(state: State, event: Event) -> bool:
    return (state, event) in REPLAYS


def payment_event(charge: Charge, amount_centavos: int) -> Event:
    return E.PAYMENT_RECEIVED if amount_centavos == charge.amount_centavos else E.AMOUNT_MISMATCH


def apply(charge: Charge, event: Event, now: datetime, **fields: Any) -> Charge:
    """Return the charge after `event`; the same object on a replay. Bumps `version` on every real change.

    `fields` carries event data: PUSH_ACCEPTED needs `pey_transaction_id`, `codi_id`, `expires_at`;
    PUSH_REJECTED may carry `error`; SUPERSEDED needs `superseded_by`.
    """
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    if is_replay(charge.state, event):
        return charge
    if event is E.PUSH_RETRYABLE and charge.attempt + 1 >= MAX_PUSH_ATTEMPTS:
        event, fields = E.PUSH_REJECTED, {"error": "push_retries_exhausted"}
    if event is E.EXPIRY_CONFIRMED and (charge.expires_at is None or now < charge.expires_at + EXPIRY_GRACE):
        raise TooEarly(f"expiry check before expires_at + {EXPIRY_GRACE}")
    new_state = transition(charge.state, event)
    stamps: dict[Event, dict[str, Any]] = {
        E.PUSH_ACCEPTED: {"requested_at": now},
        E.PUSH_RETRYABLE: {"attempt": charge.attempt + 1},
        E.PAYMENT_RECEIVED: {"paid_at": now}
        | ({"error": "payment_on_unconfirmed_request"} if new_state is S.NEEDS_ATTENTION else {}),
        E.AMOUNT_MISMATCH: {"paid_at": now, "error": "amount_mismatch"},
        E.ORDER_MARKED_PAID: {"settled_at": now},
        E.ORDER_ALREADY_CLOSED: {"error": "order_already_closed"},
        E.PUSH_UNCERTAIN: {"error": "push_outcome_unknown"},
    }
    stamp = stamps.get(event, {})
    if event is E.PUSH_ACCEPTED:
        for k in ("pey_transaction_id", "codi_id", "expires_at"):
            if fields.get(k) is None:
                raise ValueError(f"PUSH_ACCEPTED needs {k}")
    if event is E.SUPERSEDED and not fields.get("superseded_by"):
        raise ValueError("SUPERSEDED needs superseded_by")
    return dataclasses.replace(charge, state=new_state, version=charge.version + 1, **{**stamp, **fields})


def check_resend(old: Charge, now: datetime) -> None:
    """Raise unless `old` may be replaced by a new charge: EXPIRED, or REQUESTED for at least 60 s."""
    if old.superseded_by:
        raise ResendNotAllowed(f"{old.charge_id} already replaced by {old.superseded_by}")
    if old.state is S.EXPIRED:
        return
    if old.state is S.REQUESTED:
        if old.requested_at is None or now - old.requested_at < RESEND_COOLDOWN:
            raise ResendNotAllowed(f"cooldown: wait {RESEND_COOLDOWN} after the push")
        return
    raise ResendNotAllowed(f"cannot resend from {old.state}")


def resend(old: Charge, new_charge_id: str, now: datetime) -> tuple[Charge, Charge]:
    """(old after resend, new CREATED charge). REQUESTED → SUPERSEDED; EXPIRED stays EXPIRED but is linked."""
    check_resend(old, now)
    if old.state is S.REQUESTED:
        old2 = apply(old, E.SUPERSEDED, now, superseded_by=new_charge_id)
    else:
        old2 = dataclasses.replace(old, superseded_by=new_charge_id, version=old.version + 1)
    new = Charge(
        new_charge_id, old.shop, old.order_id, old.amount_centavos, created_at=now, currency=old.currency
    )
    return old2, new


class OrderStatus(StrEnum):
    OPEN = "OPEN"  # unpaid and not cancelled
    PAID = "PAID"
    CANCELLED = "CANCELLED"


class Claim(StrEnum):
    """Result of claiming the order's single settlement slot for a charge."""

    NEW = "NEW"  # this charge holds the slot and has not called mark-paid yet
    MINE = "MINE"  # this charge already called mark-paid once (retry after a crash or a failed call)
    OTHER = "OTHER"  # another charge of the same order holds it


class Decision(StrEnum):
    MARK_PAID = "MARK_PAID"  # call orderMarkAsPaid, then ORDER_MARKED_PAID
    ALREADY_SETTLED = "ALREADY_SETTLED"  # we marked it before crashing; just record ORDER_MARKED_PAID
    NEEDS_ATTENTION = "NEEDS_ATTENTION"  # record ORDER_ALREADY_CLOSED, never mark paid


def settlement_decision(claim: Claim, order: OrderStatus) -> Decision:
    """Order guard (§5): one mark-paid per order; a second paid charge or a closed order needs a human."""
    if claim is Claim.OTHER or order is OrderStatus.CANCELLED:
        return Decision.NEEDS_ATTENTION
    if order is OrderStatus.OPEN:
        return Decision.MARK_PAID
    # order is PAID: by us on an earlier attempt, or by someone else before we ever claimed
    return Decision.ALREADY_SETTLED if claim is Claim.MINE else Decision.NEEDS_ATTENTION


def ucp_status(state: State | None) -> str:
    return UCP_STATUS[state]
