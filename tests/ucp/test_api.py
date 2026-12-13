"""The Lambda routes: shop lookup, the UCP-Agent allowlist, the profile and catalog search shapes."""

from __future__ import annotations

import json
from typing import Any

import pytest

from ar2p_checkout import shop_tokens
from ar2p_checkout.ucp import api
from ar2p_checkout.ucp.catalog import shopify_query
from tests.ucp.conftest import PLATFORM_PROFILE, SHOP_KEY, UCP, World, assert_valid, checkout_body, shop_item

AGENT = {"UCP-Agent": f'profile="{PLATFORM_PROFILE}"'}


def _no_fetch(url: str) -> None:
    raise AssertionError(f"unexpected profile fetch: {url}")


def call(w: World, route: str, body: Any = None, headers: dict[str, str] | None = AGENT,
         cid: str | None = None, key: str = SHOP_KEY, ip: str = "203.0.113.7",
         verify_profile: Any = _no_fetch) -> tuple[int, Any]:  # fmt: skip
    event: dict[str, Any] = {
        "routeKey": route,
        "pathParameters": {"shopKey": key} | ({"id": cid} if cid else {}),
        "headers": headers or {},
        "requestContext": {"domainName": "api.test", "http": {"sourceIp": ip}},
    }
    if body is not None:
        event["body"] = json.dumps(body)
    out = api.route(event, w.ctx.deps, w.ctx.store, w.ctx.platform, "sandbox", lim=w.limiter,
                    verify_profile=verify_profile)  # fmt: skip
    return out["statusCode"], json.loads(out["body"])


def test_profile_is_a_valid_business_profile_advertising_codi_push(world: World) -> None:
    status, body = call(world, api.PROFILE, headers=None)
    assert status == 200
    assert_valid(UCP + "profile.json#/$defs/business_schema", body)
    ucp = body["ucp"]
    assert ucp["services"]["dev.ucp.shopping"][0]["endpoint"] == f"https://api.test/s/{SHOP_KEY}/ucp/v1"
    handler = ucp["payment_handlers"]["dev.ar2p.codi_push"][0]
    assert handler["id"] == "codi_push_demo" and handler["config"]["beneficiary_name"] == "Demo"
    assert_valid("https://ar2p.dev/handlers/codi_push/types/business_config.json", handler["config"])
    assert {"dev.ar2p.spending_mandate", "dev.ucp.shopping.catalog.search"} <= set(ucp["capabilities"])
    assert "keys" not in body  # keys[] is the profile owner's; the platform's keys are config, not ours


@pytest.mark.parametrize("over", [{"status": "UNINSTALLED"}, {"agentSalesEnabled": False}])
def test_shop_without_agent_sales_is_not_found(world: World, over: dict[str, Any]) -> None:
    world.shops_table.put_item(Item=shop_item(**over))
    assert call(world, api.PROFILE)[0] == 404
    assert call(world, api.CREATE, checkout_body((world.mug, 1)))[0] == 404


def test_unknown_shop_key_is_not_found(world: World) -> None:
    assert call(world, api.PROFILE, key="nope")[0] == 404


@pytest.mark.parametrize(
    "headers",
    [None, {"UCP-Agent": 'profile="https://evil.test/.well-known/ucp"'}, {"ucp-agent": "garbage"}],
)
def test_agent_routes_need_the_allowlisted_platform(world: World, headers: dict[str, str] | None) -> None:
    status, body = call(world, api.CREATE, checkout_body((world.mug, 1)), headers=headers)
    assert (status, body["code"]) == (403, "agent_not_allowed") and not world.shopify.calls


def test_missing_platform_config_fails_closed(world: World) -> None:
    out = api.route({"routeKey": api.CREATE, "pathParameters": {"shopKey": SHOP_KEY}, "headers": AGENT},
                    world.ctx.deps, world.ctx.store, None, "sandbox")  # fmt: skip
    assert out["statusCode"] == 403


def test_create_get_complete_over_http(world: World) -> None:
    status, co = call(world, api.CREATE, checkout_body((world.mug, 1)))
    assert status == 201 and co["status"] == "ready_for_complete"
    total = next(t["amount"] for t in co["totals"] if t["type"] == "total")
    status, done = call(world, api.COMPLETE, world.signer.complete_body(co["id"], total), cid=co["id"])
    assert status == 200 and done["status"] == "complete_in_progress"
    assert call(world, api.GET, cid=co["id"])[1] == done


def test_bad_json_and_unknown_checkout(world: World) -> None:
    event = {"routeKey": api.CREATE, "pathParameters": {"shopKey": SHOP_KEY}, "headers": AGENT, "body": "[1"}
    assert (
        api.route(event, world.ctx.deps, world.ctx.store, world.ctx.platform, "sandbox")["statusCode"] == 400
    )
    assert call(world, api.GET, cid="chk_missing")[0] == 404
    assert call(world, api.CREATE, ["not", "an", "object"])[0] == 400


def test_shopify_outage_is_503_without_details(world: World) -> None:
    world.shopify.fail_next = "VariantsForCheckout"
    status, body = call(world, api.CREATE, checkout_body((world.mug, 1)))
    assert (status, body["code"]) == (503, "upstream_unavailable")


def test_business_errors_are_200_with_ucp_error_status(world: World) -> None:
    gone = world.shopify.add(301, "Agotada", "10.00", available=False)
    status, body = call(world, api.CREATE, checkout_body((gone, 1)))
    assert status == 200 and body["ucp"]["status"] == "error"
    assert body["messages"][0]["code"] == "item_unavailable"


# ---- catalog -------------------------------------------------------------------------------------------


def test_catalog_returns_only_buyable_variants_in_minor_units(world: World) -> None:
    world.shopify.add(103, "Grande", "799.99", available=False)
    world.shopify.add(401, "Única", "50.00", product_title="Taza oculta", online=False)
    status, body = call(world, api.SEARCH, {"query": "taza"})
    assert status == 200
    [product] = body["products"]
    assert product["title"] == "Taza de barro"
    assert [v["price"] for v in product["variants"]] == [{"amount": 64900, "currency": "MXN"}]
    assert product["price_range"] == {"min": {"amount": 64900, "currency": "MXN"},
                                      "max": {"amount": 64900, "currency": "MXN"}}  # fmt: skip
    assert body["pagination"] == {"has_next_page": False}
    assert_valid(UCP + "ucp.json#/$defs/response_catalog_schema", body["ucp"])
    for p in body["products"]:
        assert_valid(UCP + "common/types/description.json", p["description"])


def test_catalog_never_shows_shopifys_default_variant_title(world: World) -> None:
    """Dec 12 rehearsal: an agent read the description "Default Title" aloud."""
    world.shopify.add(501, "Default Title", "0.01", product_title="Prueba CoDi")
    world.shopify.add(502, "Grande", "1.00", product_title="Prueba CoDi")
    _, body = call(world, api.SEARCH, {"query": "prueba"})
    [product] = body["products"]
    assert [v["title"] for v in product["variants"]] == ["Prueba CoDi", "Grande"]
    assert {v["description"]["plain"] for v in product["variants"]} == {"Prueba CoDi hecha a mano"}
    assert "Default Title" not in json.dumps(body)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("taza", "taza status:active published_status:online_store_channel"),
        ("taza OR status:draft", "taza status draft status:active published_status:online_store_channel"),
        ('") or (vendor:*', "vendor status:active published_status:online_store_channel"),
        (None, "status:active published_status:online_store_channel"),
    ],
)
def test_agent_text_cannot_add_shopify_search_filters(text: Any, expected: str) -> None:
    assert shopify_query(text) == expected


def test_catalog_limit_is_capped(world: World) -> None:
    assert call(world, api.SEARCH, {"query": "taza", "pagination": {"limit": 50}})[0] == 400


def test_shopify_refusing_the_draft_is_a_business_error_not_an_outage(world: World) -> None:
    status, co = call(world, api.CREATE, checkout_body((world.mug, 1)))
    world.shopify._errors_for = lambda inp: [{"field": ["lineItems"], "message": "Not enough inventory"}]  # type: ignore[method-assign]
    status, body = call(world, api.UPDATE, checkout_body((world.mug, 2)), cid=co["id"])
    assert status == 200 and body["messages"][0]["code"] == "item_unavailable"


@pytest.mark.parametrize(
    ("error", "status", "code"),
    [
        (shop_tokens.ShopNotActiveError("uninstalled or invalid_grant"), 404, "not_found"),
        (shop_tokens.RefreshFailedError("server_error"), 503, "upstream_unavailable"),
    ],
)
def test_admin_token_failures_map_to_clean_errors(
    world: World, error: Exception, status: int, code: str
) -> None:
    """The Admin token comes from shop_tokens.access_token(): a dead one is 404, a failed refresh 503."""

    def no_token(shop: Any) -> Any:
        raise error

    world.ctx.deps.admin_for = no_token
    got_status, body = call(world, api.CREATE, checkout_body((world.mug, 1)))
    assert (got_status, body["code"]) == (status, code)


def test_handler_environment_is_production_whenever_pey_is_live(monkeypatch):
    # Pey has no sandbox: a dev stage on live Pey must not advertise "sandbox" to agents.
    from ar2p_checkout.ucp.api import handler_environment

    monkeypatch.setenv("STAGE", "dev")
    monkeypatch.delenv("PEY_LIVE", raising=False)
    assert handler_environment() == "sandbox"
    monkeypatch.setenv("PEY_LIVE", "1")
    assert handler_environment() == "production"
    monkeypatch.delenv("PEY_LIVE")
    monkeypatch.setenv("STAGE", "prod")
    assert handler_environment() == "production"
