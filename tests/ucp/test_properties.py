"""Properties: the agent can't set a price or break quantity limits; complete N times = 1 push."""

from __future__ import annotations

from typing import Any

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from ar2p_checkout.ucp import checkouts
from ar2p_checkout.ucp.common import MAX_QUANTITY, UcpError
from tests.ucp.conftest import checkout_body, make_world

PROPS = settings(max_examples=30, deadline=None, suppress_health_check=[HealthCheck.too_slow])
junk = st.one_of(st.integers(), st.text(max_size=8), st.none(), st.booleans(), st.floats(allow_nan=False))


@PROPS
@given(
    quantity=st.one_of(st.integers(-5, 50), junk),
    fake_price=st.integers(0, 10**9),
    extra=st.dictionaries(st.sampled_from(["price", "title", "totals", "amount", "unit_price"]), junk),
)
def test_agent_input_never_sets_a_price_and_quantity_stays_in_limits(
    quantity: Any, fake_price: int, extra: dict[str, Any]
) -> None:
    with make_world() as w:
        body = checkout_body((w.mug, 1))
        body["line_items"][0] = {
            "item": {"id": w.mug, "price": fake_price, **extra},
            "quantity": quantity,
            **extra,
        }
        body["totals"] = [{"type": "total", "amount": fake_price}]
        try:
            co = checkouts.create(w.ctx, body)
        except UcpError as e:
            assert not (type(quantity) is int and 1 <= quantity <= MAX_QUANTITY)
            assert e.status == 400 and not w.shopify.draft_inputs
            return
        assert type(quantity) is int and 1 <= quantity <= MAX_QUANTITY
        [sent] = w.shopify.draft_inputs
        assert sent["lineItems"] == [
            {"variantId": w.mug, "quantity": quantity}
        ]  # nothing else reaches Shopify
        totals = {t["type"]: t["amount"] for t in co["totals"]}
        assert totals["total"] == 64900 * quantity + 9900  # Shopify's arithmetic, not the agent's


@PROPS
@given(calls=st.lists(st.sampled_from(["complete", "get"]), min_size=1, max_size=6))
def test_any_sequence_of_completes_sends_one_push_and_one_order(calls: list[str]) -> None:
    with make_world() as w:
        co = checkouts.create(w.ctx, checkout_body((w.mug, 1)))
        amount = 64900 + 9900
        seen_actions = set()
        for call in ["complete", *calls]:
            if call == "get":
                out = checkouts.get(w.ctx, co["id"])
            else:  # each retry signs a fresh authorization (new jti) for the same checkout
                out = checkouts.complete(w.ctx, co["id"], w.signer.complete_body(co["id"], amount))
            assert out["status"] == "complete_in_progress"
            seen_actions.add(out["actions"]["dev.ar2p.codi_approval.await_bank_approval"][0]["id"])
        assert len(w.pey.pushes) == 1 and w.shopify.calls["DraftComplete"] == 1
        assert len(w.shopify.orders) == 1 and len(seen_actions) == 1
