"""A stateful fake of the Admin GraphQL API (2026-10) for the agent path, behind httpx.MockTransport.

It answers the operations the app sends (by operation name) with the fields those documents select, and
computes draft totals itself, the way Shopify would: unit price x quantity + the shipping line. The real
`ShopifyAdmin` client talks to it, so our GraphQL parsing is exercised. Used by tests/ucp and the local e2e.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

import httpx
from pydantic import SecretStr

from ar2p_checkout.shopify_admin import ShopifyAdmin

_OP = re.compile(r"(?:query|mutation)\s+(\w+)")
TOKEN = "test-token-not-real"
RECEIPT_TERMS = "gid://shopify/PaymentTermsTemplate/1"


def _money(amount: Decimal) -> dict[str, Any]:
    return {"shopMoney": {"amount": str(amount), "currencyCode": "MXN"}}


@dataclass
class Variant:
    gid: str
    title: str
    price: Decimal
    product_title: str = "Taza de barro"
    status: str = "ACTIVE"
    online: bool = True
    available: bool = True
    requires_shipping: bool = True


@dataclass
class FakeShopify:
    shop: str
    variants: dict[str, Variant] = field(default_factory=dict)
    drafts: dict[str, dict[str, Any]] = field(default_factory=dict)
    orders: dict[str, dict[str, Any]] = field(default_factory=dict)
    calls: Counter[str] = field(default_factory=Counter)
    draft_inputs: list[dict[str, Any]] = field(default_factory=list)
    currency: str = "MXN"
    receipt_terms: bool = True
    fail_next: str | None = None  # operation name whose next call answers HTTP 503

    def add(self, vid: int, title: str, price: str, **kw: Any) -> str:
        gid = f"gid://shopify/ProductVariant/{vid}"
        self.variants[gid] = Variant(gid, title, Decimal(price), **kw)
        return gid

    def admin(self) -> ShopifyAdmin:
        http = httpx.Client(transport=httpx.MockTransport(self.handle))
        return ShopifyAdmin(self.shop, SecretStr(TOKEN), http=http)

    # ---- transport -----------------------------------------------------------------------------------

    def handle(self, request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/admin/api/2026-10/graphql.json"
        assert request.headers["X-Shopify-Access-Token"] == TOKEN
        body = json.loads(request.content)
        m = _OP.search(body["query"])
        assert m, "every document is a named operation"
        op = m.group(1)
        self.calls[op] += 1
        if self.fail_next == op:
            self.fail_next = None
            return httpx.Response(503)
        data = getattr(self, f"_op_{op}")(body.get("variables") or {})
        return httpx.Response(200, json={"data": data})

    # ---- operations ----------------------------------------------------------------------------------

    def _op_ShopForUcp(self, v: dict[str, Any]) -> dict[str, Any]:
        terms = [{"id": RECEIPT_TERMS, "paymentTermsType": "RECEIPT"}] if self.receipt_terms else []
        return {
            "shop": {
                "name": "Demo",
                "currencyCode": self.currency,
                "shopPolicies": [
                    {"type": "TERMS_OF_SERVICE", "url": f"https://{self.shop}/policies/terms-of-service"},
                    {"type": "PRIVACY_POLICY", "url": f"https://{self.shop}/policies/privacy-policy"},
                    {"type": "REFUND_POLICY", "url": f"https://{self.shop}/policies/refund-policy"},
                    {"type": "CONTACT_INFORMATION", "url": f"https://{self.shop}/policies/contact"},
                ],
            },
            "paymentTermsTemplates": terms,
        }

    def _op_CatalogSearch(self, v: dict[str, Any]) -> dict[str, Any]:
        self.last_query = v["query"]
        words = [w for w in v["query"].lower().split() if ":" not in w]
        by_product: dict[str, list[Variant]] = {}
        for var in self.variants.values():
            if all(w in var.product_title.lower() for w in words):
                by_product.setdefault(var.product_title, []).append(var)
        nodes = [
            {
                "id": f"gid://shopify/Product/{i}",
                "title": title,
                "description": f"{title} hecha a mano",
                "status": vs[0].status,
                "publishedAt": "2026-12-01T00:00:00Z" if vs[0].online else None,
                "variants": {
                    "nodes": [
                        {
                            "id": x.gid,
                            "title": x.title,
                            "price": str(x.price),
                            "availableForSale": x.available,
                        }
                        for x in vs
                    ]
                },
            }
            for i, (title, vs) in enumerate(sorted(by_product.items()), start=1)
        ][: v["first"]]
        return {"products": {"nodes": nodes, "pageInfo": {"hasNextPage": False, "endCursor": None}}}

    def _op_VariantsForCheckout(self, v: dict[str, Any]) -> dict[str, Any]:
        out = []
        for gid in v["ids"]:
            var = self.variants.get(gid)
            out.append(
                None
                if var is None
                else {
                    "id": gid,
                    "availableForSale": var.available,
                    "product": {
                        "status": var.status,
                        "publishedAt": "2026-12-01T00:00:00Z" if var.online else None,
                    },
                    "inventoryItem": {"requiresShipping": var.requires_shipping},
                }
            )
        return {"nodes": out}

    def _draft_node(self, d: dict[str, Any]) -> dict[str, Any]:
        lines = []
        subtotal = Decimal(0)
        for li in d["lineItems"]:
            var = self.variants[li["variantId"]]
            line_total = var.price * li["quantity"]
            subtotal += line_total
            lines.append(
                {
                    "title": var.product_title,
                    "quantity": li["quantity"],
                    "variant": {"id": var.gid},
                    "originalUnitPriceSet": _money(var.price),
                    "discountedTotalSet": _money(line_total),
                }
            )
        line = d.get("shippingLine")
        shipping = Decimal(line["priceWithCurrency"]["amount"]) if line else Decimal("0.00")
        return {
            "id": d["id"],
            "status": "COMPLETED" if d.get("order") else "OPEN",
            "taxesIncluded": True,
            "currencyCode": self.currency,
            "subtotalPriceSet": _money(subtotal),
            "totalShippingPriceSet": _money(shipping),
            "totalTaxSet": _money(Decimal("0.00")),
            "totalPriceSet": _money(subtotal + shipping),
            "lineItems": {"nodes": lines},
            "paymentTerms": d.get("paymentTerms"),
            "order": d.get("order"),
        }

    def _errors_for(self, inp: dict[str, Any]) -> list[dict[str, Any]]:
        bad = [li["variantId"] for li in inp.get("lineItems", []) if li["variantId"] not in self.variants]
        return [{"field": ["lineItems"], "message": "Variant not found"}] if bad else []

    def _op_DraftCreate(self, v: dict[str, Any]) -> dict[str, Any]:
        inp = v["input"]
        self.draft_inputs.append(inp)
        if errors := self._errors_for(inp):
            return {"draftOrderCreate": {"draftOrder": None, "userErrors": errors}}
        gid = f"gid://shopify/DraftOrder/{len(self.drafts) + 1}"
        terms = inp.get("paymentTerms")
        self.drafts[gid] = {
            **inp,
            "id": gid,
            "paymentTerms": {"id": "gid://shopify/PaymentTerms/9", "paymentTermsType": "RECEIPT"}
            if terms
            else None,
        }
        return {"draftOrderCreate": {"draftOrder": self._draft_node(self.drafts[gid]), "userErrors": []}}

    def _op_DraftUpdate(self, v: dict[str, Any]) -> dict[str, Any]:
        inp = v["input"]
        self.draft_inputs.append(inp)
        if errors := self._errors_for(inp):
            return {"draftOrderUpdate": {"draftOrder": None, "userErrors": errors}}
        self.drafts[v["id"]].update(inp)
        return {"draftOrderUpdate": {"draftOrder": self._draft_node(self.drafts[v["id"]]), "userErrors": []}}

    def _op_DraftGet(self, v: dict[str, Any]) -> dict[str, Any]:
        d = self.drafts.get(v["id"])
        return {"draftOrder": self._draft_node(d) if d else None}

    def _op_DraftComplete(self, v: dict[str, Any]) -> dict[str, Any]:
        d = self.drafts[v["id"]]
        if d.get("order"):
            err = [{"field": ["id"], "message": "This order has already been completed"}]
            return {"draftOrderComplete": {"draftOrder": None, "userErrors": err}}
        oid = str(5000 + len(self.orders) + 1)
        total = Decimal(self._draft_node(d)["totalPriceSet"]["shopMoney"]["amount"])
        pending = bool(d.get("paymentTerms"))  # without terms Shopify marks the order paid (S4)
        self.orders[oid] = {"status": "PENDING" if pending else "PAID", "total": total, "cancelled": False}
        d["order"] = {"id": f"gid://shopify/Order/{oid}", "name": f"#{oid}",
                      "statusPageUrl": f"https://{self.shop}/orders/{oid}/authenticate"}  # fmt: skip
        node = {"id": d["id"], "status": "COMPLETED", "order": d["order"]}
        return {"draftOrderComplete": {"draftOrder": node, "userErrors": []}}

    def _op_OrderForCharge(self, v: dict[str, Any]) -> dict[str, Any]:
        oid = v["id"].rsplit("/", 1)[1]
        o = self.orders.get(oid)
        if o is None:
            return {"order": None}
        return {
            "order": {
                "id": f"gid://shopify/Order/{oid}",
                "name": f"#{oid}",
                "phone": None,  # agent orders: the phone comes from the verified instrument only
                "paymentGatewayNames": [],
                "displayFinancialStatus": o["status"],
                "cancelledAt": "2026-12-01T00:00:00Z" if o["cancelled"] else None,
                "totalOutstandingSet": _money(Decimal(0) if o["status"] == "PAID" else o["total"]),
                "shippingAddress": None,
                "billingAddress": None,
                "customer": None,
            }
        }

    def _op_MarkPaid(self, v: dict[str, Any]) -> dict[str, Any]:
        oid = v["input"]["id"].rsplit("/", 1)[1]
        self.orders[oid]["status"] = "PAID"
        out = {"order": {"id": v["input"]["id"], "displayFinancialStatus": "PAID"}, "userErrors": []}
        return {"orderMarkAsPaid": out}
