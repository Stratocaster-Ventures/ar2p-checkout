"""UCP checkout sessions: Shopify computes the money, complete pushes once, settle shows `completed`."""

from __future__ import annotations

import dataclasses
from decimal import Decimal
from typing import Any

import pytest

from ar2p.pey import PeyGuardError, PeyInvalidState, PeyOutcomeUnknown, PeyRetryable, PushCreated
from ar2p_checkout import payment
from ar2p_checkout.charges import State
from ar2p_checkout.ucp import checkouts
from ar2p_checkout.ucp.common import UcpError
from tests.ucp.conftest import PHONE, World, assert_checkout, checkout_body

ACTION = "dev.ar2p.codi_approval.await_bank_approval"
MUG_TOTAL = 64900 * 2 + 9900  # 2 x $649.00 + $99.00 flat agent shipping


def create(w: World, *lines: tuple[str, int], **kw: Any) -> dict[str, Any]:
    return checkouts.create(w.ctx, checkout_body(*(lines or ((w.mug, 2),)), **kw))


def complete(w: World, co: dict[str, Any], amount: int = MUG_TOTAL, **over: Any) -> dict[str, Any]:
    return checkouts.complete(w.ctx, co["id"], w.signer.complete_body(co["id"], amount, **over))


def total(co: dict[str, Any]) -> int:
    return next(t["amount"] for t in co["totals"] if t["type"] == "total")


def settle_by_webhook(w: World, co: dict[str, Any]) -> None:
    """What the Pey webhook job does in the worker: record the payment, then settle."""
    charge = w.repo.head("demo.myshopify.com", co_order(w, co))
    assert charge is not None and charge.pey_transaction_id
    payment.record_payment(w.ctx.deps, charge.shop, charge.pey_transaction_id, charge.amount_centavos,
                           charge.charge_id, "webhook")  # fmt: skip


def co_order(w: World, co: dict[str, Any]) -> str:
    item = w.ctx.store.get(co["id"])
    assert item is not None
    return str(item["orderId"])


# ---- create / update / get ---------------------------------------------------------------------------


def test_create_returns_shopify_totals_and_a_valid_ucp_checkout(world: World) -> None:
    co = create(world)
    assert_checkout(co)
    assert co["status"] == "ready_for_complete"
    assert {t["type"]: t["amount"] for t in co["totals"]} == {"subtotal": 129800, "fulfillment": 9900,
                                                              "total": MUG_TOTAL}  # fmt: skip
    assert co["line_items"][0]["item"] == {"id": world.mug, "title": "Taza de barro", "price": 64900}
    assert {li["type"] for li in co["links"]} == {"terms_of_service", "privacy_policy", "refund_policy"}
    handler = co["ucp"]["payment_handlers"]["dev.ar2p.codi_push"][0]
    assert handler["config"]["checkout_binding"] == {"type": "dev.ucp.shopping.checkout", "id": co["id"]}
    sent = world.shopify.draft_inputs[0]
    assert sent["paymentTerms"] == {"paymentTermsTemplateId": "gid://shopify/PaymentTermsTemplate/1"}
    assert sent["shippingLine"]["priceWithCurrency"] == {"amount": "99.00", "currencyCode": "MXN"}
    assert sent["shippingAddress"]["countryCode"] == "MX" and sent["tags"] == ["ar2p-agent"]
    assert "reserveInventoryUntil" not in sent  # no stock held for an unauthenticated agent


def test_without_address_the_checkout_is_incomplete_and_cannot_complete(world: World) -> None:
    co = create(world, address=False)
    assert co["status"] == "incomplete" and co["messages"][0]["path"] == "$.fulfillment"
    after = complete(world, co)
    assert (
        after["status"] == "incomplete" and not world.pey.pushes and world.shopify.calls["DraftComplete"] == 0
    )


def test_update_recomputes_in_shopify_and_get_reads_the_snapshot(world: World) -> None:
    co = create(world)
    updated = checkouts.update(world.ctx, co["id"], checkout_body((world.plate, 3)))
    assert total(updated) == 3 * 12050 + 9900
    calls = sum(world.shopify.calls.values())
    got = checkouts.get(world.ctx, co["id"])
    assert got == updated and sum(world.shopify.calls.values()) == calls  # GET never calls Shopify


# ---- carts where nothing ships (inventoryItem.requiresShipping = false) ------------------------------


def test_the_variants_query_asks_shopify_whether_each_line_ships() -> None:
    # The fake answers this field; the document must select it (validated against Admin 2026-10).
    assert "inventoryItem { requiresShipping }" in checkouts.shopify.VARIANTS_QUERY


def test_a_cart_where_nothing_ships_completes_without_address_or_shipping(world: World) -> None:
    cent = world.shopify.add(301, "Un centavo", "0.01", requires_shipping=False)
    co = create(world, (cent, 1), address=False)
    assert_checkout(co)
    assert co["status"] == "ready_for_complete" and "messages" not in co
    assert {t["type"]: t["amount"] for t in co["totals"]} == {"subtotal": 1, "total": 1}
    sent = world.shopify.draft_inputs[0]
    assert "shippingLine" not in sent and "shippingAddress" not in sent
    out = complete(world, co, amount=1)
    assert out["status"] == "complete_in_progress" and len(world.pey.pushes) == 1
    again = complete(world, co, amount=1)  # idempotency unchanged: same Action, no second push or order
    assert again["actions"] == out["actions"] and len(world.pey.pushes) == 1
    assert world.shopify.calls["DraftComplete"] == 1


def test_an_address_sent_for_a_cart_where_nothing_ships_is_kept_without_a_fee(world: World) -> None:
    cent = world.shopify.add(301, "Un centavo", "0.01", requires_shipping=False)
    co = create(world, (cent, 1))
    assert co["status"] == "ready_for_complete" and total(co) == 1
    assert world.shopify.draft_inputs[0]["shippingAddress"]["countryCode"] == "MX"


def test_a_mixed_cart_without_address_is_missing_the_address(world: World) -> None:
    cent = world.shopify.add(301, "Un centavo", "0.01", requires_shipping=False)
    co = create(world, (cent, 1), (world.mug, 1), address=False)
    assert co["status"] == "incomplete"
    assert co["messages"][0]["code"] == "missing" and co["messages"][0]["severity"] == "recoverable"
    assert co["messages"][0]["path"] == "$.fulfillment"
    assert complete(world, co, amount=1 + 64900 + 9900)["status"] == "incomplete" and not world.pey.pushes


def test_update_between_shipping_and_non_shipping_carts_moves_the_fee_and_the_missing_address(
    world: World,
) -> None:
    cent = world.shopify.add(301, "Un centavo", "0.01", requires_shipping=False)
    co = create(world, (cent, 1), address=False)
    to_mug = checkouts.update(world.ctx, co["id"], checkout_body((world.mug, 1), address=False))
    assert to_mug["status"] == "incomplete" and total(to_mug) == 64900 + 9900  # now it ships: fee, address
    back = checkouts.update(world.ctx, co["id"], checkout_body((cent, 1), address=False))
    assert back["status"] == "ready_for_complete" and total(back) == 1
    # Leaving shippingLine out of an update would keep the old fee: it is set to $0 instead.
    assert world.shopify.draft_inputs[-1]["shippingLine"]["priceWithCurrency"]["amount"] == "0.00"


def test_a_checkout_stored_before_ships_existed_still_needs_an_address(world: World) -> None:
    co = create(world, address=False)
    world.ctx.store._table.update_item(Key={"checkoutId": co["id"]}, UpdateExpression="REMOVE ships")
    assert checkouts.get(world.ctx, co["id"])["status"] == "incomplete"


@pytest.mark.parametrize(
    "bad",
    [
        {"line_items": []},
        {"line_items": [{"item": {"id": "gid://shopify/ProductVariant/101"}, "quantity": 11}]},
        {"line_items": [{"item": {"id": "gid://shopify/ProductVariant/101"}, "quantity": 0}]},
        {"line_items": [{"item": {"id": "gid://shopify/ProductVariant/101"}, "quantity": True}]},
        {"line_items": [{"item": {"id": "gid://shopify/Product/1"}, "quantity": 1}]},
        {"line_items": [{"item": {"id": "gid://shopify/ProductVariant/101"}, "quantity": 1}] * 2},
        {
            "line_items": [
                {"item": {"id": f"gid://shopify/ProductVariant/{i}"}, "quantity": 1} for i in range(11)
            ]
        },
    ],
)
def test_bad_line_items_are_refused_before_shopify(world: World, bad: dict[str, Any]) -> None:
    with pytest.raises(UcpError) as e:
        checkouts.create(world.ctx, bad)
    assert e.value.status == 400 and not world.shopify.calls


def test_unpublished_or_sold_out_variants_are_refused(world: World) -> None:
    hidden = world.shopify.add(201, "Oculta", "10.00", online=False)
    sold_out = world.shopify.add(202, "Agotada", "10.00", available=False)
    for v in (hidden, sold_out):
        with pytest.raises(checkouts.BusinessError):
            create(world, (v, 1))
    assert world.shopify.calls["DraftCreate"] == 0


def test_a_shop_without_receipt_terms_never_gets_a_draft(world: World) -> None:
    world.shopify.receipt_terms = False
    with pytest.raises(checkouts.BusinessError):
        create(world)
    assert world.shopify.calls["DraftCreate"] == 0


def test_update_after_complete_is_locked(world: World) -> None:
    co = create(world)
    complete(world, co)
    with pytest.raises(UcpError) as e:
        checkouts.update(world.ctx, co["id"], checkout_body((world.plate, 1)))
    assert e.value.status == 409


def test_another_shops_checkout_is_not_found(world: World) -> None:
    co = create(world)
    world.ctx.store._table.update_item(Key={"checkoutId": co["id"]}, UpdateExpression="SET shop = :s",
                                       ExpressionAttributeValues={":s": "other.myshopify.com"})  # fmt: skip
    with pytest.raises(UcpError) as e:
        checkouts.get(world.ctx, co["id"])
    assert e.value.status == 404


# ---- complete ------------------------------------------------------------------------------------------


def test_complete_places_a_pending_order_pushes_once_and_returns_the_action(world: World) -> None:
    co = create(world)
    done = complete(world, co)
    assert_checkout(done)
    assert done["status"] == "complete_in_progress" and "order" not in done
    action = done["actions"][ACTION][0]["config"]
    assert action["amount"] == MUG_TOTAL and action["phone_last4"] == "XX00"
    assert action["codi_reference"] == "codi-1" and "$1,397.00" in action["instructions_es"]
    [push] = world.pey.pushes
    assert push["amount"] == Decimal("1397.00") and push["phone"] == PHONE
    assert push["metadata"]["ref"] == co_order(world, co)
    assert world.shopify.orders[co_order(world, co)]["status"] == "PENDING"
    assert len(world.scheduled) == 1


def test_complete_twice_returns_the_same_action_without_a_second_push_or_order(world: World) -> None:
    co = create(world)
    first = complete(world, co)
    calls = dict(world.shopify.calls)
    second = complete(world, co)
    assert second == first
    assert len(world.pey.pushes) == 1 and world.shopify.calls["DraftComplete"] == 1
    assert dict(world.shopify.calls) == calls  # the repeat touched neither Shopify nor Pey


def test_settle_by_webhook_then_get_shows_completed_with_the_order(world: World) -> None:
    co = create(world)
    complete(world, co)
    settle_by_webhook(world, co)
    got = checkouts.get(world.ctx, co["id"])
    assert_checkout(got)
    oid = co_order(world, co)
    assert got["status"] == "completed" and "actions" not in got
    url = f"https://demo.myshopify.com/orders/{oid}/authenticate"
    assert got["order"] == {"id": oid, "label": f"#{oid}", "permalink_url": url}
    assert world.shopify.orders[oid]["status"] == "PAID"
    assert complete(world, co)["status"] == "completed" and len(world.pey.pushes) == 1


@pytest.mark.parametrize(
    ("over", "reason"),
    [
        ({"aud": "codi_push_other"}, "AUTH_WRONG_MERCHANT"),
        ({"amount": 100}, "AUTH_WRONG_AMOUNT"),
        ({"phone": "0000000009"}, "AUTH_PHONE_MISMATCH"),
    ],
)
def test_a_bad_authorization_refuses_without_order_or_push(
    world: World, over: dict[str, Any], reason: str
) -> None:
    co = create(world)
    if "phone" in over:
        body = world.signer.complete_body(co["id"], MUG_TOTAL, phone=over["phone"])
    elif "amount" in over:
        body = world.signer.complete_body(co["id"], over["amount"])
    else:
        body = world.signer.complete_body(co["id"], MUG_TOTAL, **over)
    out = checkouts.complete(world.ctx, co["id"], body)
    assert out["ucp"]["status"] == "error" and out["status"] == "ready_for_complete"
    assert out["messages"][0]["code"] == "payment_failed" and reason in out["messages"][0]["content"]
    assert not world.pey.pushes and world.shopify.calls["DraftComplete"] == 0


def test_the_agent_cannot_pay_less_by_editing_the_snapshot_total(world: World) -> None:
    co = create(world)
    item = world.ctx.store.get(co["id"])
    assert item is not None
    cheap = item["snapshot"].replace(str(MUG_TOTAL), "100")
    world.ctx.store._table.update_item(Key={"checkoutId": co["id"]}, UpdateExpression="SET #s = :s",
                                       ExpressionAttributeNames={"#s": "snapshot"},
                                       ExpressionAttributeValues={":s": cheap})  # fmt: skip
    out = complete(world, co, amount=100)
    assert "AUTH_WRONG_AMOUNT" in out["messages"][0]["content"] and not world.pey.pushes


def test_draft_without_receipt_terms_is_never_completed(world: World) -> None:
    co = create(world)
    item = world.ctx.store.get(co["id"])
    assert item is not None
    world.shopify.drafts[item["draftOrderId"]]["paymentTerms"] = None  # merchant removed the terms
    out = complete(world, co)
    assert out["messages"][0]["code"] == "store_not_configured"
    assert world.shopify.calls["DraftComplete"] == 0 and not world.pey.pushes


def test_order_total_differs_from_authorized_amount_no_push(world: World) -> None:
    co = create(world)
    item = world.ctx.store.get(co["id"])
    assert item is not None
    world.shopify.drafts[item["draftOrderId"]]["order"] = None
    orig = world.shopify._op_DraftComplete

    def complete_with_new_tax(v: dict[str, Any]) -> dict[str, Any]:
        out = orig(v)
        oid = out["draftOrderComplete"]["draftOrder"]["order"]["id"].rsplit("/", 1)[1]
        world.shopify.orders[oid]["total"] += Decimal("1.00")
        return out

    world.shopify._op_DraftComplete = complete_with_new_tax  # type: ignore[method-assign]
    out = complete(world, co)
    assert out["messages"][0]["severity"] == "unrecoverable" and not world.pey.pushes


def test_crash_after_draft_completion_reuses_the_order(world: World) -> None:
    """The draft completed but our write was lost: the retry reads draftOrder.order, never completes again."""
    co = create(world)
    item = world.ctx.store.get(co["id"])
    assert item is not None
    world.shopify._op_DraftComplete({"id": item["draftOrderId"]})  # Shopify did it; we never recorded it
    done = complete(world, co)
    assert done["status"] == "complete_in_progress" and len(world.pey.pushes) == 1
    assert len(world.shopify.orders) == 1


# ---- push outcomes -------------------------------------------------------------------------------------


def test_pey_invalid_state_is_unrecoverable_payment_failed(world: World) -> None:
    world.pey.outcomes = [PeyInvalidState(400, "INVALID_STATE", "codi not active")]
    out = complete(world, create(world))
    assert out["status"] == "incomplete"
    content = "Esta tienda no puede cobrar con CoDi ahora."
    assert out["messages"][0] == {"type": "error", "code": "payment_failed", "severity": "unrecoverable",
                                  "content": content, "path": "$.payment"}  # fmt: skip


def test_live_guard_refusal_says_it_is_the_test_cap_not_the_number(world: World) -> None:
    # Dec 12 live run: a $159 cart hit the $0.01 live cap and the agent guessed the phone was wrong.
    world.pey.outcomes = [PeyGuardError("amount above PEY_MAX_LIVE_AMOUNT")]
    out = complete(world, create(world))
    assert out["status"] == "incomplete" and out["messages"][0]["severity"] == "unrecoverable"
    content = out["messages"][0]["content"]
    assert "$0.01" in content and "se cobró nada" in content and "revisa tu número" not in content


def test_uncertain_push_is_in_progress_and_never_pushed_again(world: World) -> None:
    world.pey.outcomes = [PeyOutcomeUnknown(None, "TIMEOUT", "no response")]
    co = create(world)
    out = complete(world, co)
    assert out["status"] == "complete_in_progress" and "actions" not in out and "messages" not in out
    again = complete(world, co)
    assert again["status"] == "complete_in_progress" and len(world.pey.pushes) == 1
    charge = world.repo.head("demo.myshopify.com", co_order(world, co))
    assert charge is not None and charge.state is State.NEEDS_ATTENTION


def test_clean_429_is_recoverable_and_complete_again_pushes(world: World) -> None:
    world.pey.outcomes = [PeyRetryable(429, "CALL_LIMIT_REACHED", "slow down")]
    co = create(world)
    out = complete(world, co)
    assert out["status"] == "incomplete" and out["messages"][0]["severity"] == "recoverable"
    # no wait: the rejected attempt is over, so its push-intent lease doesn't block the next one
    out = complete(world, co)
    assert out["status"] == "complete_in_progress" and ACTION in out["actions"]
    assert len(world.pey.pushes) == 2 and world.shopify.calls["DraftComplete"] == 1


def test_push_in_flight_elsewhere_is_in_progress_without_a_push(world: World) -> None:
    co = create(world)
    calls: list[dict[str, Any]] = []

    def concurrent_complete() -> None:  # a second complete arrives while Pey is answering the first
        calls.append(complete(world, co))

    world.pey.on_push = concurrent_complete
    complete(world, co)
    world.pey.on_push = None
    assert calls[0]["status"] == "complete_in_progress" and len(world.pey.pushes) == 1


# ---- expiry and resend ---------------------------------------------------------------------------------


def expire(world: World, co: dict[str, Any]) -> None:
    charge = world.repo.head("demo.myshopify.com", co_order(world, co))
    assert charge is not None
    world.clock.advance(seconds=400)
    payment.expiry_check(world.ctx.deps, charge.charge_id)


def test_expired_request_is_incomplete_and_resend_needs_a_new_authorization(world: World) -> None:
    world.pey.status = "PENDING"
    co = create(world)
    complete(world, co)
    expire(world, co)
    got = checkouts.get(world.ctx, co["id"])
    assert got["status"] == "incomplete" and got["messages"][0]["code"] == "codi_request_expired"
    assert_checkout(got)

    # Replaying the first authorization (same jti) must not send a second request.
    first_jti = world.ctx.store.get(co["id"])["jti"]  # type: ignore[index]
    replay = world.signer.complete_body(co["id"], MUG_TOTAL, jti=first_jti,
                                        iat=int(world.clock().timestamp()), exp=int(world.clock().timestamp()) + 600)  # fmt: skip  # noqa: E501
    out = checkouts.complete(world.ctx, co["id"], replay)
    assert "AUTH_REPLAYED" in out["messages"][0]["content"] and len(world.pey.pushes) == 1

    now = int(world.clock().timestamp())
    out = complete(world, co, iat=now, exp=now + 600)
    assert out["status"] == "complete_in_progress" and ACTION in out["actions"]
    assert len(world.pey.pushes) == 2 and world.shopify.calls["DraftComplete"] == 1
    nums = {p["num_ref"] for p in world.pey.pushes}
    assert len(nums) == 2 and "None" not in nums  # the resend got its own numRef


def test_agent_order_is_ignored_by_the_orders_create_path(world: World) -> None:
    """Shopify also sends orders/create for the agent order: the checkout path must not push again."""
    co = create(world)
    complete(world, co)
    payment.start_charge(world.ctx.deps, "demo.myshopify.com", co_order(world, co), [])
    assert len(world.pey.pushes) == 1


def test_push_created_without_codi_id_uses_the_transaction_id_as_reference(world: World) -> None:
    world.pey.outcomes = [PushCreated(transactionId="txn-9", codiId=None)]
    out = complete(world, create(world))
    assert out["actions"][ACTION][0]["config"]["codi_reference"] == "txn-9"


# ---- review fixes: time budget, update vs complete -----------------------------------------------------


def test_too_little_time_left_defers_the_push_and_complete_again_sends_it(world: World) -> None:
    co = create(world)
    world.ctx.time_left = lambda: 10.0  # Shopify ate the invocation's budget
    out = complete(world, co)
    assert out["status"] == "incomplete" and out["messages"][0]["severity"] == "recoverable"
    assert not world.pey.pushes and world.shopify.calls["DraftComplete"] == 1
    world.ctx.time_left = lambda: 28.0
    out = complete(world, co)
    assert out["status"] == "complete_in_progress" and len(world.pey.pushes) == 1
    assert world.shopify.calls["DraftComplete"] == 1


def test_complete_waits_while_an_update_is_changing_the_draft(world: World) -> None:
    co = create(world)
    assert world.ctx.store.lock_update(co["id"], world.clock())  # an update is talking to Shopify
    out = complete(world, co)
    assert world.shopify.calls["DraftComplete"] == 0 and not world.pey.pushes
    assert out["status"] == "ready_for_complete"
    with pytest.raises(UcpError) as e:  # and a second update waits too
        checkouts.update(world.ctx, co["id"], checkout_body((world.plate, 1)))
    assert e.value.status == 409
    world.clock.advance(seconds=61)  # the update lease runs out (the update crashed)
    assert complete(world, co)["status"] == "complete_in_progress"


def test_update_never_starts_once_complete_has_claimed(world: World) -> None:
    co = create(world)
    assert world.ctx.store.claim_complete(co["id"], "pa_x", world.clock())
    with pytest.raises(UcpError) as e:
        checkouts.update(world.ctx, co["id"], checkout_body((world.plate, 1)))
    assert e.value.status == 409 and world.shopify.calls["DraftUpdate"] == 0


@pytest.mark.parametrize(
    ("region", "expected"), [("CMX", {"provinceCode": "CMX"}), ("Jalisco", {"province": "Jalisco"})]
)
def test_region_code_or_name_reaches_shopify(world: World, region: str, expected: dict[str, str]) -> None:
    body = checkout_body((world.mug, 1))
    body["fulfillment"]["methods"][0]["destinations"][0]["address_region"] = region
    checkouts.create(world.ctx, body)
    sent = world.shopify.draft_inputs[0]["shippingAddress"]
    assert {k: v for k, v in sent.items() if k.startswith("province")} == expected


# ---- self-test gate (US-05) --------------------------------------------------------------------------------


def test_prod_refuses_before_completing_until_the_self_test_passes(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("STAGE", "prod")
    co = create(world)
    out = complete(world, co)
    assert out["messages"][0]["code"] == "store_not_configured"
    assert out["messages"][0]["severity"] == "unrecoverable"
    assert not world.pey.pushes and world.shopify.calls["DraftComplete"] == 0  # no order, no push
    assert_checkout(out)

    world.ctx.shop = dataclasses.replace(world.ctx.shop, self_test_passed=True)
    assert complete(world, co)["status"] == "complete_in_progress" and len(world.pey.pushes) == 1


# ---- the client's stage guard, before any order (readiness F2) ---------------------------------------------


def _real_client(max_live: str, allowed: str) -> Any:
    """The real `PeyClient` with its stage guards, at a fake base URL: a refusal happens before any HTTP."""
    from pydantic import SecretStr

    from ar2p.pey import PeyClient

    return lambda shop, payer=None: PeyClient(SecretStr("test-key-not-real"), base_url="https://pey.test",
                                              stage="dev", max_live_amount=Decimal(max_live),
                                              allowed_phones={allowed})  # fmt: skip


def _no_key(shop: Any, payer: Any = None) -> Any:
    from ar2p_checkout.shops import ShopNotFound

    raise ShopNotFound(shop.shop)


@pytest.mark.parametrize(
    "pey_for",
    [
        _real_client("0.01", PHONE),  # the order is above the live cap (the Dec 12 rehearsal case)
        _real_client("10000", "0000000009"),  # the instrument's phone is not the allowlisted test phone
        _no_key,  # no Pey key saved yet
    ],
)
def test_a_push_the_client_would_refuse_places_no_order_even_twice(
    world: World, monkeypatch: pytest.MonkeyPatch, pey_for: Any
) -> None:
    monkeypatch.setattr(world.ctx.deps, "pey_for", pey_for)
    co = create(world)
    first, second = complete(world, co), complete(world, co)
    for out in (first, second):
        assert out["ucp"]["status"] == "error" and out["status"] == "ready_for_complete"
        assert out["messages"][0]["code"] == "payment_failed"
        assert out["messages"][0]["severity"] == "unrecoverable"
        assert_checkout(out)
    assert world.shopify.calls["DraftComplete"] == 0 and not world.shopify.orders  # no unpaid order
    assert not world.pey.pushes
