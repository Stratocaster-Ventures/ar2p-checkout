"""The Thank-you block's backend: `GET /ext/charges?order_id=<order GID>` (thank-you-extension.md).

Read-only on purpose: the block shows the CoDi request's live state and never triggers a push, so a stranger
with a valid session token for one shop can at most read the state of that shop's order, never send requests.
The shop comes only from the verified session token (`dest`), never from the request.
"""

from __future__ import annotations

import json
import re
from functools import cache
from typing import Any

from aws_lambda_powertools import Logger
from shopify_app import ShopifyApp
from shopify_app.types import RequestInput

from ar2p_checkout import shop_tokens
from ar2p_checkout.charges import ChargeRepository
from ar2p_checkout.charges.fsm import State

logger = Logger(service="ext-api")

# The buyer-facing state of the order's current CoDi request.
VIEW = {
    # Not sent yet (being sent, a retryable Pey error, autoSend off): never ask the buyer to approve.
    State.CREATED: "pending",
    State.REQUESTED: "requested",
    State.PAID: "paid",
    State.SETTLED: "paid",
    State.EXPIRED: "expired",
    State.SUPERSEDED: "requested",  # unreachable for the head charge (always the newest); kept total
    State.FAILED: "failed",
    # Money may or may not have moved (uncertain push, amount mismatch): neutral, never "paid" or "failed".
    State.NEEDS_ATTENTION: "checking",
    State.REFUNDED_MANUAL: "refunded",
}
# The Thank-you page sends `OrderIdentity` GIDs (same number as the Admin `Order` id); others send `Order`.
_ORDER_ID = re.compile(r"^gid://shopify/(?:Order|OrderIdentity)/(\d{1,20})$")


@cache
def _app() -> ShopifyApp:
    return shop_tokens.shopify_app()


@cache
def _repo() -> ChargeRepository:
    return ChargeRepository()


def _json(status: int, body: dict[str, Any], headers: dict[str, str]) -> dict[str, Any]:
    out_headers = {**headers, "Content-Type": "application/json"}
    return {"statusCode": status, "headers": out_headers, "body": json.dumps(body)}


def view(charge: Any) -> dict[str, Any]:
    """What the block may show: state, amount and expiry. No phone, no Pey ids, no order data."""
    status = VIEW.get(charge.state, "requested")
    out: dict[str, Any] = {"status": status, "amountCentavos": charge.amount_centavos}
    if charge.expires_at is not None and out["status"] == "requested":
        out["expiresAt"] = charge.expires_at.isoformat()
    return out


@logger.inject_lambda_context(clear_state=True)
def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    query = event.get("rawQueryString", "")
    request: RequestInput = {
        "method": event["requestContext"]["http"]["method"],
        "headers": headers,
        "url": f"https://{event['requestContext']['domainName']}{event.get('rawPath', '')}"
        + (f"?{query}" if query else ""),
        "body": "",
    }
    result = _app().verify_checkout_ui_ext_req(request)
    # The library sets CORS headers only on the OPTIONS 204; the extension (another origin) needs them on
    # every answer or the browser hides it. `*` is safe: the bearer token, not cookies, authenticates.
    cors = {"Access-Control-Allow-Origin": "*", **(result.response.headers or {})}
    if request["method"] == "OPTIONS":  # CORS preflight: the library builds the 204
        return {"statusCode": result.response.status, "headers": cors, "body": ""}
    if not result.ok or result.shop is None:
        extra = {"event": "ext.unverified", "code": result.log.code}
        logger.warning("Extension request not verified", extra=extra)
        return {"statusCode": result.response.status, "headers": cors, "body": result.response.body or ""}

    shop = shop_tokens.domain(str(result.shop))
    logger.append_keys(shop=shop)
    order = _ORDER_ID.match((event.get("queryStringParameters") or {}).get("order_id", ""))
    if order is None:
        return _json(400, {"status": "bad_request"}, cors)
    charge = _repo().head(shop, order.group(1))
    if charge is None:  # not a CoDi order, or orders/create hasn't been processed yet: the block polls
        return _json(200, {"status": "none"}, cors)
    return _json(200, view(charge), cors)
