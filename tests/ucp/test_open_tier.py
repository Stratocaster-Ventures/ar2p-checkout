"""S21 spike: an agent with nothing from AR2P (no platform profile, no mandate) completes with a phone,
behind the shop's `agentOpenEnabled` flag. Fake Shopify and fake Pey only; never the live API."""

from __future__ import annotations

from typing import Any

from ar2p_checkout.ucp import api
from tests.ucp.conftest import HANDLER_ID, PHONE, World, assert_checkout, checkout_body, shop_item
from tests.ucp.test_api import call
from tests.ucp.test_checkouts import settle_by_webhook

STRANGER = {"UCP-Agent": 'profile="https://some-agent.test/.well-known/ucp"'}


def open_shop(w: World, **over: Any) -> None:
    w.shops_table.put_item(Item=shop_item(agentOpenEnabled=True, **over))


def phone_only(cid: str, phone: str = PHONE) -> dict[str, Any]:
    """What an outside agent sends: the handler's instrument, no `dev.ar2p.spending_mandate`."""
    credential = {"type": "codi_phone", "phone_number": phone}
    instrument = {"id": "pi_1", "handler_id": HANDLER_ID, "type": "codi_phone", "credential": credential}
    return {"payment": {"instruments": [instrument]}}


def test_anonymous_agent_profile_search_create_complete_push_webhook_paid(world: World) -> None:
    open_shop(world)
    status, prof = call(world, api.PROFILE, headers=None)
    handler = prof["ucp"]["payment_handlers"]["dev.ar2p.codi_push"][0]
    assert status == 200 and handler["id"] == HANDLER_ID

    for headers in (None, STRANGER):  # no header at all, or a profile we don't know
        world.pey.pushes.clear()
        status, found = call(world, api.SEARCH, {"query": "taza"}, headers=headers)
        assert status == 200 and found["products"]
        status, co = call(world, api.CREATE, checkout_body((world.plate, 1), address=True), headers=headers)
        assert status == 201 and co["status"] == "ready_for_complete"

        status, done = call(world, api.COMPLETE, phone_only(co["id"]), headers=headers, cid=co["id"])
        assert status == 200 and done["status"] == "complete_in_progress", done
        assert_checkout(done)
        [push] = world.pey.pushes
        assert push["phone"] == PHONE and push["concept"].startswith("Demo Pedido")

        again = call(world, api.COMPLETE, phone_only(co["id"]), headers=headers, cid=co["id"])[1]
        assert again == done and len(world.pey.pushes) == 1  # one open push per checkout

        settle_by_webhook(world, co)
        got = call(world, api.GET, headers=headers, cid=co["id"])[1]
        assert got["status"] == "completed" and got["order"]["id"]


def test_without_the_shop_flag_strangers_still_get_403(world: World) -> None:
    status, body = call(world, api.CREATE, checkout_body((world.mug, 1)), headers=STRANGER)
    assert (status, body["code"]) == (403, "agent_not_allowed") and not world.shopify.calls


def test_open_tier_caps_the_amount_and_sends_nothing_above_it(world: World) -> None:
    open_shop(world)
    _, co = call(world, api.CREATE, checkout_body((world.mug, 5)), headers=None)  # 5 x $649 + $99 > $2,000
    _, out = call(world, api.COMPLETE, phone_only(co["id"]), headers=None, cid=co["id"])
    [refusal] = out["messages"]
    assert refusal["code"] == "payment_failed" and "reglas de gasto" in refusal["content"]
    assert not world.pey.pushes and world.shopify.calls["DraftComplete"] == 0


def test_the_platform_tier_still_needs_its_mandate_on_an_open_shop(world: World) -> None:
    open_shop(world)
    _, co = call(world, api.CREATE, checkout_body((world.mug, 1)))
    _, out = call(world, api.COMPLETE, phone_only(co["id"]), cid=co["id"])  # AGENT header, no JWS
    assert "AUTH_MISSING" in out["messages"][0]["content"] and not world.pey.pushes
