"""Checkout path orchestration: every step run twice has one effect (one push, one orderMarkAsPaid)."""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal

import pytest

from ar2p.pey import PeyInvalidState, PeyOutcomeUnknown, PeyRetryable
from ar2p_checkout import payment
from ar2p_checkout.charges import State
from tests.payment.conftest import METHOD, PHONE, SHOP, World

ORDER = "1001"


def create(w: World, gateways: list[str] | None = None) -> None:
    payment.start_charge(w.deps, SHOP, ORDER, [METHOD] if gateways is None else gateways)


def pay(w: World, cents: int = 64900, txn: str = "txn-1") -> None:
    payment.record_payment(w.deps, SHOP, txn, cents, w.charge().charge_id, "webhook")


# ---- orders/create → push ----------------------------------------------------------------------------------


def test_codi_order_pushes_once_even_when_delivered_twice(world: World) -> None:
    create(world)
    create(world)
    c = world.charge()
    assert c.state is State.REQUESTED
    assert len(world.pey.pushes) == 1
    push = world.pey.pushes[0]
    assert push["amount"] == world.pey.paid_amount  # 649.00 as Decimal, from integer centavos
    assert push["phone"] == PHONE
    assert push["metadata"] == {"chargeId": c.charge_id, "shop": SHOP, "ref": "1001"}
    assert push["num_ref"] == "1" and push["expiration"] == 360
    assert [s.charge_id for s in world.scheduled] == [c.charge_id]


def test_other_gateway_is_ignored_without_an_admin_call(world: World) -> None:
    create(world, gateways=["Transferencia bancaria"])
    assert world.repo.head(SHOP, ORDER) is None
    world.admin.order_ = replace(world.admin.order_, gateways=("Efectivo",))
    create(world)  # payload agreed, the re-read order didn't
    assert world.repo.head(SHOP, ORDER) is None and world.pey.pushes == []


@pytest.mark.parametrize(
    ("phones", "error"), [((), "phone_missing"), (("123", "+1 555 000 0000"), "phone_invalid")]
)
def test_bad_phone_fails_visibly_and_never_pushes(world: World, phones: tuple[str, ...], error: str) -> None:
    world.admin.order_ = replace(world.admin.order_, phones=phones)
    create(world)
    create(world)
    assert world.charge().state is State.FAILED and world.charge().error == error
    assert world.pey.pushes == []


def test_first_valid_phone_in_priority_order_wins(world: World) -> None:
    world.admin.order_ = replace(world.admin.order_, phones=("abc", "+52 00 0000 0001"))
    create(world)
    assert world.pey.pushes[0]["phone"] == "0000000001"


@pytest.mark.parametrize("status", ["PAID", "REFUNDED"])
def test_order_not_awaiting_payment_makes_no_charge(world: World, status: str) -> None:
    world.admin.order_ = replace(world.admin.order_, financial_status=status)
    create(world)
    assert world.repo.head(SHOP, ORDER) is None


def test_non_mxn_order_makes_no_charge(world: World) -> None:
    world.admin.order_ = replace(world.admin.order_, currency="USD")
    create(world)
    assert world.repo.head(SHOP, ORDER) is None and world.pey.pushes == []


def test_unknown_outcome_needs_attention_and_is_never_resent(world: World) -> None:
    world.pey.outcomes = [PeyOutcomeUnknown(None, "DEADLINE_EXCEEDED", "timeout")]
    create(world)
    create(world)
    assert world.charge().state is State.NEEDS_ATTENTION
    assert world.charge().error == "push_outcome_unknown"
    assert len(world.pey.pushes) == 1
    assert [c.charge_id for c in world.attention] == [world.charge().charge_id]


def test_clean_429_retries_and_the_third_fails(world: World) -> None:
    world.pey.outcomes = [PeyRetryable(429, "CALL_LIMIT_REACHED", "slow down")] * 3
    for _ in range(2):
        with pytest.raises(payment.RetryLater):
            create(world)
        assert world.charge().state is State.CREATED
    create(world)
    assert world.charge().state is State.FAILED
    assert len(world.pey.pushes) == 3


def test_invalid_state_fails(world: World) -> None:
    world.pey.outcomes = [PeyInvalidState(400, "INVALID_STATE", "API key does not have CoDi enabled")]
    create(world)
    assert world.charge().state is State.FAILED and world.charge().error == "INVALID_STATE"


def test_worker_dying_mid_push_never_pushes_again(world: World) -> None:
    def die() -> None:
        raise SystemExit("Lambda killed after Pey accepted")

    world.pey.on_push = die
    with pytest.raises(SystemExit):
        create(world)
    world.pey.on_push = None
    with pytest.raises(payment.RetryLater):  # lease still live: maybe another worker is mid-push
        create(world)
    world.clock.advance(seconds=91)
    create(world)  # lease over and still CREATED: the push may exist
    assert world.charge().state is State.NEEDS_ATTENTION
    assert len(world.pey.pushes) == 1


# ---- payment → orderMarkAsPaid -----------------------------------------------------------------------------


def test_payment_marks_the_order_paid_once(world: World) -> None:
    create(world)
    pay(world)
    pay(world)  # duplicate webhook
    payment.expiry_check(world.deps, world.charge().charge_id)  # timer fires after settlement
    assert world.charge().state is State.SETTLED
    assert world.admin.mark_calls == 1


def test_amount_mismatch_never_marks_paid(world: World) -> None:
    create(world)
    pay(world, cents=100)
    assert world.charge().state is State.NEEDS_ATTENTION and world.admin.mark_calls == 0
    assert len(world.attention) == 1


def test_order_paid_by_hand_first_needs_attention(world: World) -> None:
    create(world)
    world.admin.order_ = replace(world.admin.order_, financial_status="PAID")
    pay(world)
    assert world.charge().state is State.NEEDS_ATTENTION and world.admin.mark_calls == 0


def test_webhook_before_the_push_is_recorded_waits(world: World) -> None:
    def webhook_races_create() -> None:
        with pytest.raises(payment.RetryLater):
            pay(world)

    world.pey.on_push = webhook_races_create
    create(world)
    pay(world)  # the SQS retry, after PUSH_ACCEPTED
    assert world.charge().state is State.SETTLED and world.admin.mark_calls == 1


def test_payment_for_another_transaction_is_not_applied(world: World) -> None:
    create(world)
    pay(world, txn="someone-elses")
    assert world.charge().state is State.REQUESTED and world.admin.mark_calls == 0


def test_failed_mark_paid_is_retried_after_the_lease(world: World) -> None:
    create(world)
    world.admin.fail_mark = 1
    with pytest.raises(RuntimeError):
        pay(world)
    assert world.charge().state is State.PAID
    with pytest.raises(payment.RetryLater):  # lease held by the failed attempt
        payment.settle(world.deps, world.charge().charge_id)
    world.clock.advance(seconds=61)
    payment.settle(world.deps, world.charge().charge_id)
    assert world.charge().state is State.SETTLED and world.admin.mark_calls == 2


# ---- expiry and poll ---------------------------------------------------------------------------------------


def test_expiry_before_deadline_retries(world: World) -> None:
    create(world)
    with pytest.raises(payment.RetryLater):
        payment.expiry_check(world.deps, world.charge().charge_id)


def test_never_paid_expires_then_late_payment_still_settles(world: World) -> None:
    create(world)
    world.clock.advance(seconds=391)
    payment.expiry_check(world.deps, world.charge().charge_id)
    payment.expiry_check(world.deps, world.charge().charge_id)
    assert world.charge().state is State.EXPIRED and world.admin.mark_calls == 0
    pay(world)
    assert world.charge().state is State.SETTLED and world.admin.mark_calls == 1


def test_lost_webhook_is_found_by_the_poll(world: World) -> None:
    create(world)
    world.pey.status = "PAID"
    world.clock.advance(seconds=391)
    payment.expiry_check(world.deps, world.charge().charge_id)
    assert world.charge().state is State.SETTLED and world.admin.mark_calls == 1


def test_sweeper_catches_lost_timers_and_stuck_paid(world: World) -> None:
    create(world)
    world.clock.advance(seconds=391)
    assert payment.sweep(world.deps) == 0
    assert world.charge().state is State.EXPIRED
    world.admin.fail_mark = 1
    with pytest.raises(RuntimeError):
        pay(world)
    world.clock.advance(minutes=3)
    assert payment.sweep(world.deps) == 0
    assert world.charge().state is State.SETTLED and world.admin.mark_calls == 2


def test_order_edited_after_the_charge_is_not_marked_paid(world: World) -> None:
    create(world)
    world.admin.order_ = replace(world.admin.order_, outstanding="700.00")  # merchant added an item
    pay(world)
    assert world.charge().state is State.NEEDS_ATTENTION and world.admin.mark_calls == 0


def test_missing_pey_key_leaves_no_push_intent(world: World) -> None:
    def broken(shop: object, payer: object = None) -> object:
        raise RuntimeError("no peyApiKey")

    world.deps.pey_for = broken  # type: ignore[assignment]
    with pytest.raises(RuntimeError):
        create(world)
    world.deps.pey_for = lambda shop, payer=None: world.pey  # type: ignore[assignment,return-value]
    world.clock.advance(seconds=91)
    create(world)  # fixed config: pushes normally, not "uncertain"
    assert world.charge().state is State.REQUESTED and len(world.pey.pushes) == 1


def test_shop_without_a_pey_key_fails_visibly_once_and_a_later_key_serves_new_orders(world: World) -> None:
    shops = world.repo._shops
    shops.update_item(Key={"shop": SHOP}, UpdateExpression="REMOVE peyApiKey")
    # The worker's real behavior: Shop.secret() raises ShopNotFound when the attribute is missing.
    world.deps.pey_for = lambda shop, payer=None: (shop.secret("peyApiKey"), world.pey)[1]  # type: ignore[assignment,return-value]

    create(world)
    first = world.charge()
    create(world)  # SQS redelivery: no exception, no second transition
    assert first.state is State.FAILED and first.error == "pey_not_configured"
    assert world.charge().version == first.version
    assert world.pey.pushes == [] and world.attention == []
    assert not world.repo.push_in_flight(first.charge_id, world.clock())

    shops.update_item(
        Key={"shop": SHOP},
        UpdateExpression="SET peyApiKey = :k",
        ExpressionAttributeValues={":k": b"test-key-not-real"},
    )
    create(world)  # the same order again: its charge stays FAILED
    assert world.charge().state is State.FAILED and world.pey.pushes == []
    payment.start_charge(world.deps, SHOP, "1002", [METHOD])  # a new order pushes
    assert len(world.pey.pushes) == 1


def test_poll_with_an_unreadable_amount_needs_attention(world: World) -> None:
    create(world)
    world.pey.status, world.pey.paid_amount = "PAID", Decimal("649.001")
    world.clock.advance(seconds=391)
    payment.expiry_check(world.deps, world.charge().charge_id)
    assert world.charge().state is State.NEEDS_ATTENTION and world.admin.mark_calls == 0


def test_redelivered_order_does_not_spend_a_num_ref(world: World) -> None:
    create(world)
    create(world)
    shop = world.repo._shops.get_item(Key={"shop": SHOP})["Item"]
    assert shop["numRefSeq"] == 1


# ---- self-test gate (US-05, merchant-onboarding.md "The gate") ---------------------------------------------


def test_prod_blocks_real_amounts_until_the_self_test_passes(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("STAGE", "prod")
    create(world)
    first = world.charge()
    create(world)  # redelivery: no second transition
    assert first.state is State.FAILED and first.error == "self_test_required"
    assert world.charge().version == first.version
    assert world.pey.pushes == [] and world.attention == []
    assert not world.repo.push_in_flight(first.charge_id, world.clock())  # no intent claimed

    world.repo._shops.update_item(
        Key={"shop": SHOP}, UpdateExpression="SET selfTestPassedAt = :t", ExpressionAttributeValues={":t": 1}
    )
    payment.start_charge(world.deps, SHOP, "1002", [METHOD])  # after a pass, a new order pushes
    assert len(world.pey.pushes) == 1


def test_prod_allows_one_centavo_without_a_pass(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STAGE", "prod")
    world.admin.order_ = replace(world.admin.order_, outstanding="0.01")
    create(world)
    assert world.charge().state is State.REQUESTED and len(world.pey.pushes) == 1


@pytest.mark.parametrize("stage", ["dev", None])
def test_no_gate_outside_prod(world: World, monkeypatch: pytest.MonkeyPatch, stage: str | None) -> None:
    if stage:
        monkeypatch.setenv("STAGE", stage)
    else:
        monkeypatch.delenv("STAGE", raising=False)
    create(world)
    assert world.charge().state is State.REQUESTED
