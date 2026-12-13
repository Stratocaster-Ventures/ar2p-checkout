"""Admin GraphQL for the agent path (UCP): shop facts, catalog search, draft orders. Pinned to 2026-10.

Every document below was validated against the 2026-10 Admin schema with the shopify.dev validator (Dec 1,
2026; `inventoryItem { requiresShipping }` on Dec 12, 2026, readable with `read_products`). Scopes:
`read_products`, `write_draft_orders`, `read_legal_policies` (shop policies) and `read_payment_terms` (the
draft's terms, checked before completing).
Spike S4 (`docs/spikes/S04-draft-orders.md`): `draftOrderComplete(paymentPending:)` is deprecated; a draft
created with "due on receipt" payment terms completes into a payment-pending order instead, and the
existing settle path marks it paid with `orderMarkAsPaid`.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from ar2p_checkout.shopify_admin import ShopifyAdmin, ShopifyError

SHOP_QUERY = """
query ShopForUcp {
  shop { name currencyCode shopPolicies { type url } }
  paymentTermsTemplates(paymentTermsType: RECEIPT) { id paymentTermsType }
}
"""

CATALOG_QUERY = """
query CatalogSearch($first: Int!, $query: String!, $after: String) {
  products(first: $first, query: $query, after: $after) {
    nodes {
      id
      title
      description
      status
      publishedAt
      variants(first: 10) { nodes { id title price availableForSale } }
    }
    pageInfo { hasNextPage endCursor }
  }
}
"""

VARIANTS_QUERY = """
query VariantsForCheckout($ids: [ID!]!) {
  nodes(ids: $ids) {
    ... on ProductVariant {
      id
      availableForSale
      product { status publishedAt }
      inventoryItem { requiresShipping }
    }
  }
}
"""

_DRAFT_FIELDS = """
fragment DraftFields on DraftOrder {
  id
  status
  taxesIncluded
  currencyCode
  subtotalPriceSet { shopMoney { amount currencyCode } }
  totalShippingPriceSet { shopMoney { amount currencyCode } }
  totalTaxSet { shopMoney { amount currencyCode } }
  totalPriceSet { shopMoney { amount currencyCode } }
  lineItems(first: 10) {
    nodes {
      title
      quantity
      variant { id }
      originalUnitPriceSet { shopMoney { amount currencyCode } }
      discountedTotalSet { shopMoney { amount currencyCode } }
    }
  }
  paymentTerms { id paymentTermsType }
  order { id name statusPageUrl }
}
"""

DRAFT_CREATE = (
    """
mutation DraftCreate($input: DraftOrderInput!) {
  draftOrderCreate(input: $input) {
    draftOrder { ...DraftFields }
    userErrors { field message }
  }
}
"""
    + _DRAFT_FIELDS
)

DRAFT_UPDATE = (
    """
mutation DraftUpdate($id: ID!, $input: DraftOrderInput!) {
  draftOrderUpdate(id: $id, input: $input) {
    draftOrder { ...DraftFields }
    userErrors { field message }
  }
}
"""
    + _DRAFT_FIELDS
)

DRAFT_GET = (
    """
query DraftGet($id: ID!) {
  draftOrder(id: $id) { ...DraftFields }
}
"""
    + _DRAFT_FIELDS
)

DRAFT_COMPLETE = """
mutation DraftComplete($id: ID!) {
  draftOrderComplete(id: $id) {
    draftOrder { id status order { id name statusPageUrl } }
    userErrors { field message }
  }
}
"""

# UCP link types for Shopify ShopPolicyType values (2026-10).
_POLICY_LINKS = {
    "TERMS_OF_SERVICE": "terms_of_service",
    "PRIVACY_POLICY": "privacy_policy",
    "REFUND_POLICY": "refund_policy",
    "SHIPPING_POLICY": "shipping_policy",
}


class DraftRejected(ShopifyError):
    """Shopify refused a draft mutation with userErrors (bad variant, address…). Message is safe to log."""


def cents(amount: Any) -> int:
    """A Shopify decimal string ("649.0", "0.00") as integer centavos. Zero is fine (shipping, tax)."""
    try:
        value = Decimal(str(amount))
    except InvalidOperation:
        raise ValueError("not a decimal amount") from None
    if not value.is_finite() or value < 0 or value != value.quantize(Decimal("0.01")):
        raise ValueError("amount must be a non-negative decimal with at most 2 places")
    return int((value * 100).quantize(Decimal(1), ROUND_HALF_UP))


def _money(node: dict[str, Any] | None) -> tuple[int, str]:
    shop_money = (node or {}).get("shopMoney") or {}
    return cents(shop_money.get("amount", "0")), str(shop_money.get("currencyCode", ""))


@dataclass(frozen=True)
class ShopInfo:
    currency: str
    links: tuple[tuple[str, str], ...]  # (UCP link type, url)
    receipt_terms_id: str | None  # the "Due on receipt" PaymentTermsTemplate


@dataclass(frozen=True)
class PlacedOrder:
    gid: str
    name: str
    url: str

    @property
    def order_id(self) -> str:
        return self.gid.rsplit("/", 1)[-1]  # numeric id, like orders/create payloads give it


@dataclass(frozen=True)
class DraftLine:
    variant_id: str
    title: str
    quantity: int
    unit_price: int  # centavos
    total: int  # centavos, after line discounts


@dataclass(frozen=True)
class Draft:
    gid: str
    status: str
    currency: str
    taxes_included: bool
    subtotal: int
    shipping: int
    tax: int
    total: int
    lines: tuple[DraftLine, ...]
    order: PlacedOrder | None
    pays_on_receipt: (
        bool  # "due on receipt" terms: completing gives a payment-pending order, never a paid one
    )


def _placed(node: dict[str, Any] | None) -> PlacedOrder | None:
    if not node:
        return None
    return PlacedOrder(gid=node["id"], name=node.get("name") or "", url=node.get("statusPageUrl") or "")


def _draft(d: dict[str, Any]) -> Draft:
    total, currency = _money(d.get("totalPriceSet"))
    lines = tuple(
        DraftLine(
            variant_id=((n.get("variant") or {}).get("id")) or "",
            title=n.get("title") or "",
            quantity=int(n["quantity"]),
            unit_price=_money(n.get("originalUnitPriceSet"))[0],
            total=_money(n.get("discountedTotalSet"))[0],
        )
        for n in (d.get("lineItems") or {}).get("nodes") or []
    )
    return Draft(
        gid=d["id"],
        status=d.get("status") or "",
        currency=str(d.get("currencyCode") or currency),
        taxes_included=bool(d.get("taxesIncluded")),
        subtotal=_money(d.get("subtotalPriceSet"))[0],
        shipping=_money(d.get("totalShippingPriceSet"))[0],
        tax=_money(d.get("totalTaxSet"))[0],
        total=total,
        lines=lines,
        order=_placed(d.get("order")),
        pays_on_receipt=(d.get("paymentTerms") or {}).get("paymentTermsType") == "RECEIPT",
    )


def _payload(out: dict[str, Any], field: str) -> dict[str, Any]:
    errors = out.get("userErrors") or []
    if errors:
        # Field paths only: Shopify's messages can quote what the agent sent (address, email).
        raise DraftRejected(f"{field} userErrors on {[e.get('field') for e in errors]}")
    node: dict[str, Any] | None = out.get("draftOrder")
    if node is None:
        raise ShopifyError(f"{field} returned no draftOrder")
    return node


def shop_info(admin: ShopifyAdmin) -> ShopInfo:
    data = admin.call(SHOP_QUERY, {})
    shop = data.get("shop") or {}
    links = tuple(
        (_POLICY_LINKS[p["type"]], p["url"])
        for p in shop.get("shopPolicies") or []
        if p.get("type") in _POLICY_LINKS and p.get("url")
    )
    terms = [
        t["id"] for t in data.get("paymentTermsTemplates") or [] if t.get("paymentTermsType") == "RECEIPT"
    ]
    return ShopInfo(
        currency=str(shop.get("currencyCode", "")), links=links, receipt_terms_id=next(iter(terms), None)
    )


def search_products(
    admin: ShopifyAdmin, query: str, first: int, after: str | None
) -> tuple[list[dict[str, Any]], bool, str | None]:
    """(product nodes, has next page, end cursor). The caller filters; `query` is already sanitized."""
    out = admin.call(CATALOG_QUERY, {"first": first, "query": query, "after": after})["products"]
    page = out.get("pageInfo") or {}
    return list(out.get("nodes") or []), bool(page.get("hasNextPage")), page.get("endCursor")


def sellable_variants(admin: ShopifyAdmin, ids: list[str]) -> dict[str, bool]:
    """The `ids` that are active, on the Online Store, and available for sale right now, each mapped to
    whether it needs shipping (`inventoryItem.requiresShipping`; unknown counts as needing it)."""
    nodes = admin.call(VARIANTS_QUERY, {"ids": ids}).get("nodes") or []
    return {
        n["id"]: (n.get("inventoryItem") or {}).get("requiresShipping") is not False
        for n in nodes
        if n
        and n.get("availableForSale")
        and (n.get("product") or {}).get("status") == "ACTIVE"
        # publishedAt, not onlineStoreUrl: a password-protected store (every dev store) has no URL
        and (n.get("product") or {}).get("publishedAt")
    }


def create_draft(admin: ShopifyAdmin, draft_input: dict[str, Any]) -> Draft:
    out = admin.call(DRAFT_CREATE, {"input": draft_input})["draftOrderCreate"]
    return _draft(_payload(out, "draftOrderCreate"))


def update_draft(admin: ShopifyAdmin, gid: str, draft_input: dict[str, Any]) -> Draft:
    out = admin.call(DRAFT_UPDATE, {"id": gid, "input": draft_input})["draftOrderUpdate"]
    return _draft(_payload(out, "draftOrderUpdate"))


def get_draft(admin: ShopifyAdmin, gid: str) -> Draft | None:
    node = admin.call(DRAFT_GET, {"id": gid}).get("draftOrder")
    return _draft(node) if node else None


def complete_draft(admin: ShopifyAdmin, gid: str) -> PlacedOrder:
    """Turn the draft into an order. With "due on receipt" terms the order is payment-pending (S4)."""
    out = admin.call(DRAFT_COMPLETE, {"id": gid})["draftOrderComplete"]
    placed = _placed(_payload(out, "draftOrderComplete").get("order"))
    if placed is None:
        raise ShopifyError("draftOrderComplete returned no order")
    return placed
