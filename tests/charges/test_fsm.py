"""Pure Charge FSM: transition table, replays, guards, resend, settlement decision, UCP mapping (§5)."""

from datetime import UTC, datetime, timedelta
from itertools import product

import pytest
from hypothesis import given
from hypothesis import strategies as st

from ar2p_checkout.charges import fsm
from ar2p_checkout.charges.fsm import (
    Charge,
    Claim,
    Decision,
    Event,
    ForbiddenTransition,
    OrderStatus,
    ResendNotAllowed,
    State,
    TooEarly,
)

T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
S, E = State, Event

# The §5 diagram, written out independently of the implementation's table.
SPEC_EDGES = {
    (S.CREATED, E.PUSH_ACCEPTED, S.REQUESTED),
    (S.CREATED, E.PUSH_REJECTED, S.FAILED),
    (S.CREATED, E.PUSH_RETRYABLE, S.CREATED),
    (S.REQUESTED, E.PAYMENT_RECEIVED, S.PAID),
    (S.REQUESTED, E.EXPIRY_CONFIRMED, S.EXPIRED),
    (S.EXPIRED, E.PAYMENT_RECEIVED, S.PAID),
    (S.REQUESTED, E.SUPERSEDED, S.SUPERSEDED),
    (S.SUPERSEDED, E.PAYMENT_RECEIVED, S.PAID),
    (S.PAID, E.ORDER_MARKED_PAID, S.SETTLED),
    (S.PAID, E.ORDER_ALREADY_CLOSED, S.NEEDS_ATTENTION),
    (S.REQUESTED, E.AMOUNT_MISMATCH, S.NEEDS_ATTENTION),
    (S.EXPIRED, E.AMOUNT_MISMATCH, S.NEEDS_ATTENTION),
    (S.SUPERSEDED, E.AMOUNT_MISMATCH, S.NEEDS_ATTENTION),
    (S.NEEDS_ATTENTION, E.REFUND_RECORDED, S.REFUNDED_MANUAL),
    # review of PR #3: a push with an unconfirmed outcome can still be paid → a human looks at it
    (S.CREATED, E.PAYMENT_RECEIVED, S.NEEDS_ATTENTION),
    (S.CREATED, E.AMOUNT_MISMATCH, S.NEEDS_ATTENTION),
    (S.FAILED, E.PAYMENT_RECEIVED, S.NEEDS_ATTENTION),
    (S.FAILED, E.AMOUNT_MISMATCH, S.NEEDS_ATTENTION),
    # ADR 008: an uncertain push (timeout, or a worker that died mid-push) is never pushed again
    (S.CREATED, E.PUSH_UNCERTAIN, S.NEEDS_ATTENTION),
}
ALLOWED = {(s, e): d for s, e, d in SPEC_EDGES}
FORBIDDEN = sorted(set(product(State, Event)) - ALLOWED.keys() - fsm.REPLAYS)


def charge(state: State = S.CREATED, **kw: object) -> Charge:
    base: dict[str, object] = {
        "charge_id": "c1",
        "shop": "demo.myshopify.com",
        "order_id": "1001",
        "amount_centavos": 64900,
        "created_at": T0,
        "state": state,
    }
    if state is not S.CREATED:
        base |= {
            "pey_transaction_id": "tx1",
            "codi_id": "codi1",
            "requested_at": T0,
            "expires_at": T0 + timedelta(seconds=360),
        }
    return Charge(**(base | kw))  # type: ignore[arg-type]


def test_table_matches_spec_diagram() -> None:
    assert fsm.TRANSITIONS == ALLOWED


@pytest.mark.parametrize(("state", "event"), sorted(ALLOWED))
def test_every_allowed_transition(state: State, event: Event) -> None:
    assert fsm.transition(state, event) is ALLOWED[(state, event)]


@pytest.mark.parametrize(("state", "event"), FORBIDDEN)
def test_every_forbidden_transition_raises(state: State, event: Event) -> None:
    with pytest.raises(ForbiddenTransition) as exc:
        fsm.transition(state, event)
    assert (exc.value.state, exc.value.event) == (state, event)


@pytest.mark.parametrize(("state", "event"), FORBIDDEN)
def test_forbidden_transition_raises_through_apply(state: State, event: Event) -> None:
    c = charge(state, attempt=0)
    with pytest.raises(fsm.ChargeError):
        fsm.apply(c, event, T0 + timedelta(hours=1))


def test_forbidden_set_is_not_empty_and_terminals_accept_nothing_new() -> None:
    assert len(FORBIDDEN) > 50
    for st_ in fsm.TERMINAL:
        assert not [e for e in Event if (st_, e) in ALLOWED]


@pytest.mark.parametrize("state", [S.PAID, S.SETTLED, S.NEEDS_ATTENTION, S.REFUNDED_MANUAL])
def test_duplicate_payment_is_a_noop(state: State) -> None:
    c = charge(state)
    assert fsm.apply(c, E.PAYMENT_RECEIVED, T0) is c
    assert fsm.apply(c, fsm.payment_event(c, c.amount_centavos), T0) is c


@pytest.mark.parametrize(("state", "event"), sorted(fsm.REPLAYS))
def test_every_replay_returns_same_charge(state: State, event: Event) -> None:
    c = charge(state)
    assert fsm.transition(state, event) is state
    assert fsm.apply(c, event, T0) is c


def test_happy_path_sets_fields_and_bumps_version() -> None:
    c = charge()
    exp = T0 + timedelta(seconds=360)
    c = fsm.apply(c, E.PUSH_ACCEPTED, T0, pey_transaction_id="tx1", codi_id="k1", expires_at=exp)
    assert (c.state, c.version, c.requested_at, c.expires_at) == (S.REQUESTED, 1, T0, exp)
    c = fsm.apply(c, fsm.payment_event(c, 64900), T0 + timedelta(seconds=5))
    assert (c.state, c.version, c.paid_at) == (S.PAID, 2, T0 + timedelta(seconds=5))
    c = fsm.apply(c, E.ORDER_MARKED_PAID, T0 + timedelta(seconds=6))
    assert (c.state, c.version, c.settled_at) == (S.SETTLED, 3, T0 + timedelta(seconds=6))


def test_push_accepted_requires_pey_ids() -> None:
    with pytest.raises(ValueError, match="pey_transaction_id"):
        fsm.apply(charge(), E.PUSH_ACCEPTED, T0)


def test_retryable_push_counts_attempts_then_fails() -> None:
    c = fsm.apply(charge(), E.PUSH_RETRYABLE, T0)
    assert (c.state, c.attempt) == (S.CREATED, 1)
    c = fsm.apply(c, E.PUSH_RETRYABLE, T0)
    assert (c.state, c.attempt) == (S.CREATED, 2)
    c = fsm.apply(c, E.PUSH_RETRYABLE, T0)
    assert (c.state, c.error) == (S.FAILED, "push_retries_exhausted")


def test_amount_mismatch_needs_attention_never_paid() -> None:
    c = charge(S.REQUESTED)
    ev = fsm.payment_event(c, 64899)
    assert ev is E.AMOUNT_MISMATCH
    c = fsm.apply(c, ev, T0)
    assert (c.state, c.error) == (S.NEEDS_ATTENTION, "amount_mismatch")
    with pytest.raises(ForbiddenTransition):
        fsm.apply(c, E.ORDER_MARKED_PAID, T0)


def test_expiry_waits_for_grace_period() -> None:
    c = charge(S.REQUESTED)
    assert c.expires_at is not None
    with pytest.raises(TooEarly):
        fsm.apply(c, E.EXPIRY_CONFIRMED, c.expires_at + timedelta(seconds=29))
    assert fsm.apply(c, E.EXPIRY_CONFIRMED, c.expires_at + timedelta(seconds=30)).state is S.EXPIRED


@pytest.mark.parametrize("state", [S.CREATED, S.FAILED])
@pytest.mark.parametrize("amount", [64900, 1])
def test_payment_on_unconfirmed_push_needs_attention(state: State, amount: int) -> None:
    c = charge(state)
    c = fsm.apply(c, fsm.payment_event(c, amount), T0)
    assert c.state is S.NEEDS_ATTENTION and c.paid_at == T0
    assert c.error in {"payment_on_unconfirmed_request", "amount_mismatch"}
    with pytest.raises(ForbiddenTransition):
        fsm.apply(c, E.ORDER_MARKED_PAID, T0)


@pytest.mark.parametrize(
    "state", [S.PAID, S.SETTLED, S.SUPERSEDED, S.EXPIRED, S.FAILED, S.NEEDS_ATTENTION, S.REFUNDED_MANUAL]
)
def test_expiry_timer_after_requested_is_a_noop(state: State) -> None:
    c = charge(state)
    assert fsm.apply(c, E.EXPIRY_CONFIRMED, T0) is c  # even before expires_at: never TooEarly, never raises
    assert fsm.apply(c, E.EXPIRY_CONFIRMED, T0 + timedelta(days=1)) is c


def test_naive_now_is_rejected() -> None:
    with pytest.raises(ValueError, match="timezone"):
        fsm.apply(charge(S.REQUESTED), E.PAYMENT_RECEIVED, datetime(2026, 12, 1, 12, 0))  # noqa: DTZ001


def test_late_payment_after_expiry_is_honored() -> None:
    c = charge(S.EXPIRED)
    assert fsm.apply(c, E.PAYMENT_RECEIVED, T0 + timedelta(hours=1)).state is S.PAID


@pytest.mark.parametrize(
    ("state", "elapsed", "ok"),
    [
        (S.EXPIRED, 0, True),
        (S.REQUESTED, 59, False),
        (S.REQUESTED, 60, True),
        (S.CREATED, 999, False),
        (S.PAID, 999, False),
        (S.SUPERSEDED, 999, False),
        (S.SETTLED, 999, False),
    ],
)
def test_resend_rules(state: State, elapsed: int, ok: bool) -> None:
    old = charge(state)
    now = T0 + timedelta(seconds=elapsed)
    if not ok:
        with pytest.raises(ResendNotAllowed):
            fsm.resend(old, "c2", now)
        return
    old2, new = fsm.resend(old, "c2", now)
    assert old2.superseded_by == "c2"
    assert old2.version == old.version + 1
    assert old2.state is (S.SUPERSEDED if state is S.REQUESTED else S.EXPIRED)
    assert (new.state, new.order_id, new.amount_centavos, new.created_at) == (S.CREATED, "1001", 64900, now)


def test_resend_only_once_per_charge() -> None:
    old2, _ = fsm.resend(charge(S.EXPIRED), "c2", T0)
    with pytest.raises(ResendNotAllowed, match="already replaced"):
        fsm.resend(old2, "c3", T0)


def test_resend_from_requested_without_timestamp_is_refused() -> None:
    with pytest.raises(ResendNotAllowed):
        fsm.check_resend(charge(S.REQUESTED, requested_at=None), T0 + timedelta(days=1))


@pytest.mark.parametrize(
    ("claim", "order", "decision"),
    [
        (Claim.NEW, OrderStatus.OPEN, Decision.MARK_PAID),
        (Claim.NEW, OrderStatus.PAID, Decision.NEEDS_ATTENTION),
        (Claim.NEW, OrderStatus.CANCELLED, Decision.NEEDS_ATTENTION),
        (Claim.MINE, OrderStatus.OPEN, Decision.MARK_PAID),
        (Claim.MINE, OrderStatus.PAID, Decision.ALREADY_SETTLED),
        (Claim.MINE, OrderStatus.CANCELLED, Decision.NEEDS_ATTENTION),
        (Claim.OTHER, OrderStatus.OPEN, Decision.NEEDS_ATTENTION),
        (Claim.OTHER, OrderStatus.PAID, Decision.NEEDS_ATTENTION),
        (Claim.OTHER, OrderStatus.CANCELLED, Decision.NEEDS_ATTENTION),
    ],
)
def test_settlement_decision(claim: Claim, order: OrderStatus, decision: Decision) -> None:
    assert fsm.settlement_decision(claim, order) is decision


@pytest.mark.parametrize(
    ("state", "status"),
    [
        (None, "ready_for_complete"),
        (S.REQUESTED, "complete_in_progress"),
        (S.EXPIRED, "incomplete"),
        (S.SETTLED, "completed"),
        (S.FAILED, "incomplete"),
    ],
)
def test_ucp_status_mapping_from_spec(state: State | None, status: str) -> None:
    assert fsm.ucp_status(state) == status


def test_ucp_status_defined_for_every_state() -> None:
    assert {fsm.ucp_status(s) for s in State} <= {
        "ready_for_complete",
        "complete_in_progress",
        "incomplete",
        "completed",
        "canceled",
    }
    # money may have moved: never tell the agent to complete (and pay) again
    assert fsm.ucp_status(S.NEEDS_ATTENTION) != "incomplete"
    assert fsm.ucp_status(S.PAID) != "incomplete"


@pytest.mark.parametrize("bad", [0, -1, 100_000_001, True, 1.5, "100"])
def test_charge_rejects_bad_amounts(bad: object) -> None:
    with pytest.raises(ValueError):
        charge(amount_centavos=bad)


def test_charge_rejects_non_mxn() -> None:
    with pytest.raises(ValueError, match="MXN"):
        charge(currency="USD")


@given(st.lists(st.sampled_from(list(Event)), max_size=30))
def test_any_event_sequence_follows_the_table(events: list[Event]) -> None:
    c = charge()
    now = T0
    for ev in events:
        now += timedelta(minutes=10)
        before = c
        try:
            c = fsm.apply(
                c, ev, now, pey_transaction_id="tx", codi_id="k", expires_at=now, superseded_by="c2"
            )
        except fsm.ChargeError:
            continue
        if c is before:
            assert (before.state, ev) in fsm.REPLAYS
        else:
            assert c.version == before.version + 1
            assert (before.state, ev) in fsm.TRANSITIONS or ev is E.PUSH_RETRYABLE
        if before.state in fsm.TERMINAL:
            assert c.state is before.state
