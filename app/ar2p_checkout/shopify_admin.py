"""The two Admin GraphQL calls the checkout path needs, pinned to 2026-10.

Both documents were validated against the 2026-10 Admin schema (shopify.dev validator, Dec 1, 2026).
`Customer.phone` is deprecated there, so the customer's phone comes from `defaultPhoneNumber.phoneNumber`.
The access token only lives in the httpx client's headers: never in a log, exception or repr.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx
from pydantic import SecretStr

API_VERSION = "2026-10"

ORDER_QUERY = """
query OrderForCharge($id: ID!) {
  order(id: $id) {
    id
    name
    phone
    paymentGatewayNames
    displayFinancialStatus
    cancelledAt
    totalOutstandingSet { shopMoney { amount currencyCode } }
    shippingAddress { phone }
    billingAddress { phone }
    customer { defaultPhoneNumber { phoneNumber } }
  }
}
"""

MARK_PAID_MUTATION = """
mutation MarkPaid($input: OrderMarkAsPaidInput!) {
  orderMarkAsPaid(input: $input) {
    order { id displayFinancialStatus }
    userErrors { field message }
  }
}
"""


class ShopifyError(Exception):
    """A failed Admin call. Carries the HTTP status and GraphQL error messages, never headers or bodies."""


@dataclass(frozen=True)
class Order:
    gid: str
    name: str
    gateways: tuple[str, ...]
    financial_status: str
    cancelled: bool
    outstanding: str  # decimal string, e.g. "649.00"
    currency: str
    phones: tuple[str, ...]  # priority order: order, shipping, billing, customer


def order_gid(order_id: str) -> str:
    return order_id if order_id.startswith("gid://") else f"gid://shopify/Order/{order_id}"


class ShopifyAdmin:
    def __init__(self, shop: str, token: SecretStr, http: httpx.Client | None = None) -> None:
        if not shop.endswith(".myshopify.com") or "/" in shop:
            raise ValueError("shop must be a *.myshopify.com domain")
        self._url = f"https://{shop}/admin/api/{API_VERSION}/graphql.json"
        self._http = http or httpx.Client(timeout=10.0)
        self._headers = {"X-Shopify-Access-Token": token.get_secret_value()}

    def __repr__(self) -> str:
        return f"ShopifyAdmin({self._url!r})"

    def _call(self, query: str, variables: dict[str, Any]) -> dict[str, Any]:
        try:
            resp = self._http.post(
                self._url, json={"query": query, "variables": variables}, headers=self._headers
            )
        except httpx.HTTPError as e:
            raise ShopifyError(f"Admin API unreachable: {type(e).__name__}") from None
        if resp.status_code != 200:
            raise ShopifyError(f"Admin API HTTP {resp.status_code}")
        body = resp.json()
        if body.get("errors"):
            raise ShopifyError(f"GraphQL errors: {[e.get('message') for e in body['errors']]}")
        data: dict[str, Any] = body["data"]
        return data

    def order(self, order_id: str) -> Order | None:
        o = self._call(ORDER_QUERY, {"id": order_gid(order_id)}).get("order")
        if o is None:
            return None
        money = (o.get("totalOutstandingSet") or {}).get("shopMoney") or {}
        customer_phone = ((o.get("customer") or {}).get("defaultPhoneNumber") or {}).get("phoneNumber")
        phones = (
            o.get("phone"),
            (o.get("shippingAddress") or {}).get("phone"),
            (o.get("billingAddress") or {}).get("phone"),
            customer_phone,
        )
        return Order(
            gid=o["id"],
            name=o.get("name") or "",
            gateways=tuple(o.get("paymentGatewayNames") or ()),
            financial_status=o.get("displayFinancialStatus") or "",
            cancelled=o.get("cancelledAt") is not None,
            outstanding=str(money.get("amount", "0")),
            currency=str(money.get("currencyCode", "")),
            phones=tuple(p for p in phones if p),
        )

    def mark_paid(self, order_id: str) -> None:
        out = self._call(MARK_PAID_MUTATION, {"input": {"id": order_gid(order_id)}})["orderMarkAsPaid"]
        errors = out.get("userErrors") or []
        if errors:
            raise ShopifyError(f"orderMarkAsPaid userErrors: {[e.get('message') for e in errors]}")
