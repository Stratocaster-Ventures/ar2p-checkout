"""ChargeRepository against real DynamoDB semantics: moto always, DynamoDB Local when it's up."""

from datetime import UTC, datetime, timedelta, timezone

import pytest
from botocore.exceptions import ClientError

from ar2p_checkout.charges import (
    Charge,
    ChargeNotFound,
    ChargeRepository,
    ConcurrentUpdate,
    Event,
    ForbiddenTransition,
    OrderStatus,
    ResendNotAllowed,
    State,
)
from ar2p_checkout.charges.repository import SETTLE_LEASE

from .conftest import SHOP

T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
EXP = T0 + timedelta(seconds=360)


@pytest.fixture(params=["moto", "local"])
def repo(request: pytest.FixtureRequest) -> ChargeRepository:
    r: ChargeRepository = request.getfixturevalue(f"{request.param}_repo")
    return r


def new_charge(cid: str = "01CHARGE1", order: str = "1001", amount: int = 64900) -> Charge:
    return Charge(cid, SHOP, order, amount, created_at=T0, num_ref=42)


def requested(repo: ChargeRepository, cid: str = "01CHARGE1", order: str = "1001") -> Charge:
    repo.create(new_charge(cid, order))
    return repo.apply(
        cid, Event.PUSH_ACCEPTED, T0, pey_transaction_id=f"tx-{cid}", codi_id="k", expires_at=EXP
    ).charge


class Order:
    """Stand-in for the Shopify order: records every mark-paid call."""

    def __init__(self, status: OrderStatus = OrderStatus.OPEN) -> None:
        self.status = status
        self.marked: list[str] = []

    def read(self, _c: Charge) -> OrderStatus:
        return self.status

    def mark_paid(self, c: Charge) -> None:
        self.marked.append(c.charge_id)
        self.status = OrderStatus.PAID


def test_roundtrip_and_head(repo: ChargeRepository) -> None:
    c = requested(repo)
    got = repo.get(c.charge_id)
    assert got == c
    assert got.expires_at == EXP and got.num_ref == 42 and got.amount_centavos == 64900
    assert repo.head(SHOP, "1001") == c
    assert repo.head(SHOP, "nope") is None


def test_get_missing_raises(repo: ChargeRepository) -> None:
    with pytest.raises(ChargeNotFound):
        repo.get("missing")


def test_create_is_idempotent_per_order(repo: ChargeRepository) -> None:
    first = repo.create(new_charge("A"))
    again = repo.create(new_charge("B"))  # same shop+order, e.g. orders/create delivered twice
    assert again == first
    with pytest.raises(ChargeNotFound):
        repo.get("B")


def test_create_rejects_non_fresh_charge(repo: ChargeRepository) -> None:
    with pytest.raises(ValueError):
        repo.create(Charge("X", SHOP, "1", 100, created_at=T0, state=State.PAID))


def test_duplicate_webhook_writes_once(repo: ChargeRepository) -> None:
    c = requested(repo)
    first = repo.record_payment(c.charge_id, 64900, T0)
    second = repo.record_payment(c.charge_id, 64900, T0 + timedelta(seconds=1))
    assert (first.changed, second.changed) == (True, False)
    assert repo.get(c.charge_id).version == first.charge.version == 2
    assert repo.get(c.charge_id).paid_at == T0


def test_amount_mismatch_needs_attention(repo: ChargeRepository) -> None:
    c = requested(repo)
    out = repo.record_payment(c.charge_id, 1, T0)
    assert out.charge.state is State.NEEDS_ATTENTION
    order = Order()
    assert repo.settle(c.charge_id, T0, order.read, order.mark_paid).state is State.NEEDS_ATTENTION
    assert order.marked == []


def test_forbidden_transition_writes_nothing(repo: ChargeRepository) -> None:
    repo.create(new_charge())
    with pytest.raises(ForbiddenTransition):
        repo.apply("01CHARGE1", Event.ORDER_MARKED_PAID, T0)
    assert repo.get("01CHARGE1").version == 0


def test_stale_write_is_rejected(repo: ChargeRepository) -> None:
    c = requested(repo)
    repo.record_payment(c.charge_id, 64900, T0)  # someone else moved it after our read of `c`
    from ar2p_checkout.charges import fsm

    with pytest.raises(ConcurrentUpdate):
        repo._write(c, fsm.apply(c, Event.EXPIRY_CONFIRMED, EXP + timedelta(minutes=1)))
    assert repo.get(c.charge_id).state is State.PAID


def test_transition_keeps_attributes_owned_by_other_code(repo: ChargeRepository) -> None:
    c = requested(repo)
    repo._charges.update_item(
        Key={"chargeId": c.charge_id},
        UpdateExpression="SET concept = :c",
        ExpressionAttributeValues={":c": "Demo Pedido 1001"},
    )
    repo.record_payment(c.charge_id, 64900, T0)
    item = repo._charges.get_item(Key={"chargeId": c.charge_id})["Item"]
    assert item["concept"] == "Demo Pedido 1001" and item["state"] == "PAID"


def test_settle_runs_twice_marks_paid_once(repo: ChargeRepository) -> None:
    c = requested(repo)
    repo.record_payment(c.charge_id, 64900, T0)
    order = Order()
    assert repo.settle(c.charge_id, T0, order.read, order.mark_paid).state is State.SETTLED
    assert repo.settle(c.charge_id, T0, order.read, order.mark_paid).state is State.SETTLED
    assert order.marked == [c.charge_id]


def test_settle_requires_paid(repo: ChargeRepository) -> None:
    c = requested(repo)
    order = Order()
    with pytest.raises(ForbiddenTransition):
        repo.settle(c.charge_id, T0, order.read, order.mark_paid)


@pytest.mark.parametrize("status", [OrderStatus.PAID, OrderStatus.CANCELLED])
def test_settle_on_closed_order_needs_attention(repo: ChargeRepository, status: OrderStatus) -> None:
    c = requested(repo)
    repo.record_payment(c.charge_id, 64900, T0)
    order = Order(status)
    out = repo.settle(c.charge_id, T0, order.read, order.mark_paid)
    assert (out.state, out.error) == (State.NEEDS_ATTENTION, "order_already_closed")
    assert order.marked == []


def test_failed_mark_paid_is_retried_after_lease(repo: ChargeRepository) -> None:
    c = requested(repo)
    repo.record_payment(c.charge_id, 64900, T0)
    order = Order()

    def boom(_c: Charge) -> None:
        raise TimeoutError("shopify timeout")

    with pytest.raises(TimeoutError):
        repo.settle(c.charge_id, T0, order.read, boom)
    assert repo.get(c.charge_id).state is State.PAID
    with pytest.raises(ConcurrentUpdate):  # lease still held: another worker may be mid-call
        repo.settle(c.charge_id, T0 + timedelta(seconds=1), order.read, order.mark_paid)
    later = T0 + SETTLE_LEASE + timedelta(seconds=1)
    assert repo.settle(c.charge_id, later, order.read, order.mark_paid).state is State.SETTLED
    assert order.marked == [c.charge_id]


def test_crash_after_mark_paid_resumes_without_second_call(repo: ChargeRepository) -> None:
    c = requested(repo)
    repo.record_payment(c.charge_id, 64900, T0)
    order = Order()

    def marks_then_crashes(ch: Charge) -> None:
        order.mark_paid(ch)
        raise RuntimeError("lambda died before recording SETTLED")

    with pytest.raises(RuntimeError):
        repo.settle(c.charge_id, T0, order.read, marks_then_crashes)
    later = T0 + SETTLE_LEASE + timedelta(seconds=1)
    assert repo.settle(c.charge_id, later, order.read, order.mark_paid).state is State.SETTLED
    assert order.marked == [c.charge_id]


def test_payment_on_unconfirmed_push_never_marks_paid(repo: ChargeRepository) -> None:
    repo.create(new_charge())  # push outcome unknown: still CREATED
    out = repo.record_payment("01CHARGE1", 64900, T0)
    assert out.charge.state is State.NEEDS_ATTENTION
    order = Order()
    assert repo.settle("01CHARGE1", T0, order.read, order.mark_paid).state is State.NEEDS_ATTENTION
    assert order.marked == []


def test_expiry_timer_on_paid_charge_is_a_noop(repo: ChargeRepository) -> None:
    c = requested(repo)
    repo.record_payment(c.charge_id, 64900, T0)
    out = repo.apply(c.charge_id, Event.EXPIRY_CONFIRMED, EXP + timedelta(seconds=30))
    assert out.changed is False and out.charge.state is State.PAID


def test_settle_takes_the_lease_before_reading_the_order(repo: ChargeRepository) -> None:
    c = requested(repo)
    repo.record_payment(c.charge_id, 64900, T0)
    seen: list[object] = []

    def read(ch: Charge) -> OrderStatus:
        seen.append(repo._head_item(ch.shop, ch.order_id).get("settledBy"))  # type: ignore[union-attr]
        return OrderStatus.OPEN

    repo.settle(c.charge_id, T0, read, Order().mark_paid)
    assert seen == [c.charge_id]


def test_times_stored_in_utc_and_lease_as_epoch_number(repo: ChargeRepository) -> None:
    cdmx = timezone(timedelta(hours=-6))
    repo.create(Charge("TZ", SHOP, "2002", 100, created_at=T0.astimezone(cdmx)))
    item = repo._charges.get_item(Key={"chargeId": "TZ"})["Item"]
    assert item["createdAt"] == "2026-12-01T12:00:00+00:00"
    assert repo.get("TZ").created_at == T0
    repo.apply("TZ", Event.PUSH_ACCEPTED, T0, pey_transaction_id="t", codi_id="k", expires_at=EXP)
    repo.record_payment("TZ", 100, T0)
    repo.settle("TZ", T0.astimezone(cdmx), Order().read, Order().mark_paid)
    head = repo._head_item(SHOP, "2002")
    assert head is not None
    assert head["settleLeaseUntil"] == int(T0.timestamp()) + 60


def test_naive_datetime_rejected(repo: ChargeRepository) -> None:
    with pytest.raises(ValueError, match="timezone"):
        repo.create(Charge("N", SHOP, "3003", 100, created_at=datetime(2026, 12, 1)))  # noqa: DTZ001


def test_crash_before_mark_paid_then_merchant_paid_needs_attention(repo: ChargeRepository) -> None:
    c = requested(repo)
    repo.record_payment(c.charge_id, 64900, T0)
    order = Order()

    def read_then_crash(_c: Charge) -> OrderStatus:
        raise RuntimeError("lambda died after taking the lease, before calling mark_paid")

    with pytest.raises(RuntimeError):
        repo.settle(c.charge_id, T0, read_then_crash, order.mark_paid)
    order.status = OrderStatus.PAID  # merchant marked it paid by hand meanwhile
    later = T0 + SETTLE_LEASE + timedelta(seconds=1)
    out = repo.settle(c.charge_id, later, order.read, order.mark_paid)
    assert (out.state, out.error) == (State.NEEDS_ATTENTION, "order_already_closed")
    assert order.marked == []


def test_attempted_mark_paid_then_order_paid_is_settled(repo: ChargeRepository) -> None:
    c = requested(repo)
    repo.record_payment(c.charge_id, 64900, T0)
    order = Order()

    def lost_response(ch: Charge) -> None:
        order.mark_paid(ch)  # Shopify applied it, but our call errored
        raise TimeoutError("shopify response lost")

    with pytest.raises(TimeoutError):
        repo.settle(c.charge_id, T0, order.read, lost_response)
    head = repo._head_item(SHOP, "1001")
    assert head is not None and head["markAttemptedBy"] == c.charge_id
    later = T0 + SETTLE_LEASE + timedelta(seconds=1)
    assert repo.settle(c.charge_id, later, order.read, order.mark_paid).state is State.SETTLED
    assert order.marked == [c.charge_id]


def test_resend_supersedes_and_moves_head(repo: ChargeRepository) -> None:
    c = requested(repo)
    with pytest.raises(ResendNotAllowed):
        repo.resend(c.charge_id, "01CHARGE2", T0 + timedelta(seconds=59))
    new = repo.resend(c.charge_id, "01CHARGE2", T0 + timedelta(seconds=60))
    assert new.state is State.CREATED
    assert new.num_ref is not None and repo.get("01CHARGE2").num_ref == new.num_ref  # Pey needs a numRef
    old = repo.get(c.charge_id)
    assert (old.state, old.superseded_by) == (State.SUPERSEDED, "01CHARGE2")
    assert repo.head(SHOP, "1001") == new
    with pytest.raises(ResendNotAllowed):
        repo.resend(c.charge_id, "01CHARGE3", T0 + timedelta(hours=1))


def test_resend_from_expired_then_late_payment_on_old_and_new(repo: ChargeRepository) -> None:
    c = requested(repo)
    repo.apply(c.charge_id, Event.EXPIRY_CONFIRMED, EXP + timedelta(seconds=30))
    repo.resend(c.charge_id, "01CHARGE2", EXP + timedelta(seconds=31))
    repo.apply("01CHARGE2", Event.PUSH_ACCEPTED, EXP, pey_transaction_id="tx2", codi_id="k2", expires_at=EXP)
    order = Order()
    # both pushes get approved: the old (expired) one first
    repo.record_payment(c.charge_id, 64900, EXP + timedelta(minutes=2))
    repo.record_payment("01CHARGE2", 64900, EXP + timedelta(minutes=2))
    assert repo.settle(c.charge_id, EXP, order.read, order.mark_paid).state is State.SETTLED
    assert repo.settle("01CHARGE2", EXP, order.read, order.mark_paid).state is State.NEEDS_ATTENTION
    assert order.marked == [c.charge_id]


def test_resend_refused_once_paid(repo: ChargeRepository) -> None:
    c = requested(repo)
    repo.record_payment(c.charge_id, 64900, T0)
    with pytest.raises(ResendNotAllowed):
        repo.resend(c.charge_id, "01CHARGE2", T0 + timedelta(minutes=5))
    assert repo.head(SHOP, "1001") == repo.get(c.charge_id)


def test_num_ref_sequence_and_wraparound(repo: ChargeRepository) -> None:
    assert [repo.next_num_ref(SHOP) for _ in range(3)] == [1, 2, 3]
    repo._shops.update_item(
        Key={"shop": SHOP},
        UpdateExpression="SET numRefSeq = :n",
        ExpressionAttributeValues={":n": 10**7 - 2},
    )
    assert [repo.next_num_ref(SHOP) for _ in range(3)] == [9_999_999, 1, 2]  # 10^7 % 10^7 == 0 is skipped


def test_num_ref_unknown_shop_fails(repo: ChargeRepository) -> None:
    with pytest.raises(ClientError):
        repo.next_num_ref("ghost.myshopify.com")


def test_table_names_from_env(moto_repo: ChargeRepository, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CHARGES_TABLE", moto_repo._charges.name)
    monkeypatch.setenv("SHOPS_TABLE", moto_repo._shops.name)
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    r = ChargeRepository()
    r.create(new_charge())
    assert r.get("01CHARGE1").state is State.CREATED


def test_push_in_flight_ends_when_the_attempt_is_rejected(repo: ChargeRepository) -> None:
    """A clean 429 bumps `attempt`: the old push intent is over even while its lease runs (ADR 008)."""
    c = repo.create(new_charge())
    assert not repo.push_in_flight(c.charge_id, T0)
    repo.claim_push(c, T0)
    assert repo.push_in_flight(c.charge_id, T0)
    repo.apply(c.charge_id, Event.PUSH_RETRYABLE, T0)
    assert not repo.push_in_flight(c.charge_id, T0 + timedelta(seconds=1))
