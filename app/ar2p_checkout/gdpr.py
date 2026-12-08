"""Shopify's mandatory compliance webhooks in the worker (readiness S6): shop/redact,
customers/redact, customers/data_request.

Payload fields per shopify.dev "Privacy law compliance" (searched for 2026-10 on Dec 8, 2026):
`shop_domain`, `customer.{id,email,phone}`, `orders_to_redact`, `orders_requested` (integer order ids),
`data_request.id`. The intake (`shopify_webhooks._gdpr_identifiers`) drops email and phone and queues only
`shop_id`, `shop_domain`, `customer_id`, `orders_to_redact`, `orders_requested`, `data_request_id`.
Nothing here logs PII, ids only.

`handle` returns True when a human must act (data request, unreadable payload, redact of a reinstalled
shop); the worker counts that as `GdprNeedsHuman`, which is alarmed. AWS errors propagate, so the job is
retried.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import boto3
from aws_lambda_powertools import Logger
from boto3.dynamodb.conditions import Attr, Key
from botocore.exceptions import ClientError

logger = Logger(service="worker")

TOPICS = frozenset({"customers/data_request", "customers/redact", "shop/redact"})
# Personal data we may hold per order (architecture §7). Ids, amounts and states stay: the accounting.
CHARGE_PII = ("phoneEnc", "phoneMasked")
# orderUrl is the order status page link: whoever holds it sees the buyer's order and address.
CHECKOUT_PII = ("phoneLast4", "orderUrl")


@dataclass(frozen=True)
class Tables:
    shops: Any
    charges: Any
    checkouts: Any

    @classmethod
    def from_env(cls, ddb: Any = None) -> Tables:
        ddb = ddb or boto3.resource("dynamodb")
        env = os.environ
        return cls(
            ddb.Table(env["SHOPS_TABLE"]), ddb.Table(env["CHARGES_TABLE"]), ddb.Table(env["CHECKOUTS_TABLE"])
        )


class Unreadable(ValueError):
    pass


def _pages(call: Any, **kw: Any) -> Iterator[dict[str, Any]]:
    while True:
        out = call(**kw)
        yield from out.get("Items", [])
        if "LastEvaluatedKey" not in out:
            return
        kw["ExclusiveStartKey"] = out["LastEvaluatedKey"]


def _order_ids(data: dict[str, Any], field: str) -> list[str]:
    ids = data.get(field)
    if not isinstance(ids, list):
        raise Unreadable(f"{field} is not a list")
    out = []
    for i in ids:
        if isinstance(i, bool) or not isinstance(i, int | str) or not (str(i).isascii() and str(i).isdigit()):
            raise Unreadable(f"{field} holds a non-numeric id")
        out.append(str(i))
    return out


def _remove(table: Any, key: dict[str, str], attrs: tuple[str, ...]) -> bool:
    """REMOVE `attrs` if the item has any. Never creates an item (UpdateItem would). True if changed."""
    try:
        table.update_item(
            Key=key,
            UpdateExpression="REMOVE " + ", ".join(attrs),
            ConditionExpression=" OR ".join(f"attribute_exists({a})" for a in attrs),
        )
    except ClientError as e:
        if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return False
        raise
    return True


def _checkouts_of(t: Tables, shop: str) -> Iterator[dict[str, Any]]:
    return _pages(t.checkouts.query, IndexName="byShop", KeyConditionExpression=Key("shop").eq(shop))


def redact_customer(t: Tables, shop: str, order_ids: list[str]) -> int:
    """Remove the buyer's personal data from our rows for these orders. Rows changed (0 on a rerun)."""
    changed = 0
    for oid in order_ids:
        for item in _pages(
            t.charges.query, IndexName="byOrder", KeyConditionExpression=Key("orderKey").eq(f"{shop}#{oid}")
        ):
            changed += _remove(t.charges, {"chargeId": item["chargeId"]}, CHARGE_PII)
    wanted = set(order_ids)
    for item in _checkouts_of(t, shop):
        if item.get("orderId") in wanted:
            changed += _remove(t.checkouts, {"checkoutId": item["checkoutId"]}, CHECKOUT_PII)
    return changed


def redact_shop(t: Tables, shop: str) -> int | None:
    """Delete every row we hold for `shop`. None if the shop is installed again (nothing deleted).

    Events (dedupe) rows hold no shop and no PII and expire in 7 days, so they are left to their TTL.
    """
    row = t.shops.get_item(Key={"shop": shop}, ConsistentRead=True).get("Item")
    if row and row.get("status") == "ACTIVE":
        return None
    # shortcut: Charges has no by-shop index, so this is a full-table Scan (cost grows with every shop's
    # charges); fine for one redact per uninstall at pilot scale. Upgrade: a `byShop` GSI on Charges.
    charge_keys = [
        i["chargeId"]
        for i in _pages(
            t.charges.scan,
            FilterExpression=Attr("shop").eq(shop) | Attr("chargeId").begins_with(f"order#{shop}#"),
            ProjectionExpression="chargeId",
            ConsistentRead=True,
        )
    ]
    for cid in charge_keys:
        t.charges.delete_item(Key={"chargeId": cid})
    checkout_keys = [i["checkoutId"] for i in _checkouts_of(t, shop)]
    for co in checkout_keys:
        t.checkouts.delete_item(Key={"checkoutId": co})
    try:
        # Last, so a crash midway leaves a row that a retry still recognizes as not reinstalled.
        t.shops.delete_item(
            Key={"shop": shop},
            ConditionExpression="attribute_not_exists(shop) OR #s <> :active",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={":active": "ACTIVE"},
        )
    except ClientError as e:
        if e.response["Error"]["Code"] != "ConditionalCheckFailedException":
            raise
        return None  # reinstalled while we deleted: the old install's rows are gone, the new row stays
    return len(charge_keys) + len(checkout_keys) + (1 if row else 0)


def handle(t: Tables, msg: dict[str, Any]) -> bool:
    """Run one compliance job. True when a human must act. Unreadable input is logged and dropped: a retry
    can't fix a body Shopify already got a 200 for, and the alarm reaches a human sooner than the DLQ."""
    topic = msg.get("topic")
    ctx: dict[str, Any] = {"topic": topic, "webhookId": msg.get("webhookId"), "shop": msg.get("shop")}
    try:
        data = json.loads(msg["payload"]) if isinstance(msg.get("payload"), str) else None
    except ValueError:
        data = None
    try:
        if not isinstance(data, dict):
            raise Unreadable("payload is not a JSON object")
        # The HMAC signs the body, not the X-Shopify-Shop-Domain header: both must name the same shop.
        if not data.get("shop_domain") or data["shop_domain"] != msg.get("shop"):
            raise Unreadable("shop_domain missing or differs from the header")
        shop = str(data["shop_domain"])
        if topic == "shop/redact":
            deleted = redact_shop(t, shop)
            if deleted is None:
                logger.error("shop/redact for an installed shop; nothing deleted",
                             extra={"event": "gdpr.shop_redact_skipped", **ctx})  # fmt: skip
                return True
            logger.info("Shop data deleted", extra={"event": "gdpr.shop_redacted", "rows": deleted, **ctx})
            return False
        if topic == "customers/redact":
            orders = _order_ids(data, "orders_to_redact")
            changed = redact_customer(t, shop, orders)
            logger.info("Customer data redacted", extra={"event": "gdpr.customer_redacted",
                        "orderIds": orders, "rows": changed, **ctx})  # fmt: skip
            return False
        orders = _order_ids(data, "orders_requested")
        logger.error(
            "Customer data request: compile it by hand (runbook §8)",
            extra={"event": "gdpr.data_request", "orderIds": orders,
                   "dataRequestId": data.get("data_request_id"), **ctx},
        )  # fmt: skip
        return True
    except Unreadable as e:
        extra = {"event": "gdpr.unreadable", "reason": str(e), **ctx}
        logger.error("Unreadable compliance webhook", extra=extra)
        return True
