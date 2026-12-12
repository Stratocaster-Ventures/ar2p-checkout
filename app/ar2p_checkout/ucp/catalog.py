"""UCP `POST /catalog/search` over the shop's Admin API products (`dev.ucp.shopping.catalog.search`).

Only what an agent can actually buy: ACTIVE products on the Online Store, variants available for sale, in a
shop whose currency is MXN. The agent's text is reduced to letters, digits and spaces before it reaches
Shopify's search syntax, so it can't add filters (`status:draft`, `OR`); the filters are checked again here.
"""

from __future__ import annotations

import re
from typing import Any

from ar2p_checkout.ucp import admin as shopify
from ar2p_checkout.ucp.common import UCP_VERSION, BusinessError, Ctx, UcpError

MAX_RESULTS = 10
MAX_QUERY = 100
DEFAULT_VARIANT = "Default Title"  # Shopify's title for the one variant of a product without options
_UNSAFE = re.compile(r"[^\w ]+", re.UNICODE)
_SHOPIFY_FILTERS = "status:active published_status:online_store_channel"


def shopify_query(text: Any) -> str:
    words = _UNSAFE.sub(" ", text if isinstance(text, str) else "")[:MAX_QUERY].split()
    words = [w for w in words if w.upper() not in ("OR", "AND", "NOT")]
    return " ".join([*words, _SHOPIFY_FILTERS])


def _price(centavos: int) -> dict[str, Any]:
    return {"amount": centavos, "currency": "MXN"}


def search(ctx: Ctx, body: dict[str, Any]) -> dict[str, Any]:
    raw_page = body.get("pagination")
    page: dict[str, Any] = raw_page if isinstance(raw_page, dict) else {}
    limit = page.get("limit", MAX_RESULTS)
    if type(limit) is not int or not 1 <= limit <= MAX_RESULTS:
        raise UcpError(400, "invalid_pagination", f"limit va de 1 a {MAX_RESULTS}.")
    cursor = page.get("cursor")
    admin = ctx.deps.admin_for(ctx.shop)
    if shopify.shop_info(admin).currency != "MXN":
        raise BusinessError("store_not_configured", "Esta tienda no vende en MXN.", "unrecoverable")
    nodes, has_next, end = shopify.search_products(
        admin, shopify_query(body.get("query")), limit, cursor if isinstance(cursor, str) else None
    )
    products = []
    for p in nodes:
        if p.get("status") != "ACTIVE" or not p.get("publishedAt"):  # on the Online Store, password or not
            continue
        product_title = p.get("title") or ""
        description = {"plain": (p.get("description") or product_title)[:1000]}
        variants = []
        for v in (p.get("variants") or {}).get("nodes") or []:
            if not v.get("availableForSale"):
                continue
            try:
                amount = shopify.cents(v.get("price"))
            except ValueError:
                continue
            # An agent reads these aloud: never Shopify's placeholder, and the product's text, not the title.
            title = v.get("title") or ""
            title = product_title if title == DEFAULT_VARIANT else title
            variants.append(
                {"id": v["id"], "title": title, "description": description, "price": _price(amount)}
            )
        if not variants:
            continue
        amounts = [v["price"]["amount"] for v in variants]
        products.append(
            {
                "id": p["id"],
                "title": product_title,
                "description": description,
                "price_range": {"min": _price(min(amounts)), "max": _price(max(amounts))},
                "variants": variants,
            }
        )
    pagination: dict[str, Any] = {"has_next_page": has_next and bool(end)}
    if pagination["has_next_page"]:
        pagination["cursor"] = end
    return {
        "ucp": {
            "version": UCP_VERSION,
            "status": "success",
            "capabilities": {"dev.ucp.shopping.catalog.search": [{"version": UCP_VERSION}]},
        },
        "products": products,
        "pagination": pagination,
    }
