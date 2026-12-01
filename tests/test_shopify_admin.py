"""Admin GraphQL boundary (2026-10), mocked at the HTTP layer with respx."""

from __future__ import annotations

import json

import httpx
import pytest
import respx
from pydantic import SecretStr

from ar2p_checkout.shopify_admin import (
    API_VERSION,
    MARK_PAID_MUTATION,
    ORDER_QUERY,
    ShopifyAdmin,
    ShopifyError,
)

SHOP = "demo.myshopify.com"
URL = f"https://{SHOP}/admin/api/2026-10/graphql.json"
TOKEN = "test-token-not-real"

ORDER = {
    "id": "gid://shopify/Order/1001",
    "name": "#1001",
    "phone": None,
    "paymentGatewayNames": ["Pagar con CoDi (pey)"],
    "displayFinancialStatus": "PENDING",
    "cancelledAt": None,
    "totalOutstandingSet": {"shopMoney": {"amount": "649.0", "currencyCode": "MXN"}},
    "shippingAddress": {"phone": "+52 00 0000 0000"},
    "billingAddress": None,
    "customer": {"defaultPhoneNumber": {"phoneNumber": "0000000001"}},
}


def admin() -> ShopifyAdmin:
    return ShopifyAdmin(SHOP, SecretStr(TOKEN))


def test_version_is_pinned() -> None:
    assert API_VERSION == "2026-10"


@respx.mock
def test_order_is_read_with_the_token_and_parsed() -> None:
    route = respx.post(URL).mock(return_value=httpx.Response(200, json={"data": {"order": ORDER}}))
    o = admin().order("1001")
    req = route.calls.last.request
    assert req.headers["X-Shopify-Access-Token"] == TOKEN
    sent = json.loads(req.content)
    assert sent == {"query": ORDER_QUERY, "variables": {"id": "gid://shopify/Order/1001"}}
    assert o is not None
    assert o.outstanding == "649.0" and o.currency == "MXN" and o.financial_status == "PENDING"
    assert o.phones == ("+52 00 0000 0000", "0000000001")  # order phone empty, then shipping, customer
    assert not o.cancelled and o.gateways == ("Pagar con CoDi (pey)",)


@respx.mock
def test_missing_order_is_none() -> None:
    respx.post(URL).mock(return_value=httpx.Response(200, json={"data": {"order": None}}))
    assert admin().order("1001") is None


@respx.mock
def test_mark_paid_sends_the_order_gid() -> None:
    route = respx.post(URL).mock(
        return_value=httpx.Response(
            200,
            json={"data": {"orderMarkAsPaid": {"order": {"id": "x"}, "userErrors": []}}},
        )
    )
    admin().mark_paid("1001")
    assert json.loads(route.calls.last.request.content) == {
        "query": MARK_PAID_MUTATION,
        "variables": {"input": {"id": "gid://shopify/Order/1001"}},
    }


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, json={"data": {"orderMarkAsPaid": {"userErrors": [{"message": "x"}]}}}),
        httpx.Response(200, json={"errors": [{"message": "Throttled"}]}),
        httpx.Response(401, text="bad token"),
        httpx.Response(502),
    ],
)
@respx.mock
def test_failures_raise_without_leaking_the_token(response: httpx.Response) -> None:
    respx.post(URL).mock(return_value=response)
    with pytest.raises(ShopifyError) as e:
        admin().mark_paid("1001")
    assert TOKEN not in str(e.value) and TOKEN not in repr(admin())


@respx.mock
def test_network_error_raises_shopify_error() -> None:
    respx.post(URL).mock(side_effect=httpx.ConnectTimeout("t"))
    with pytest.raises(ShopifyError, match="unreachable"):
        admin().order("1001")


def test_shop_must_be_a_myshopify_domain() -> None:
    with pytest.raises(ValueError):
        ShopifyAdmin("evil.example.com/x", SecretStr(TOKEN))
