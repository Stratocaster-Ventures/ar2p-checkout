"""The `Checkouts` table (PR #4): one item per UCP checkout session, keyed `checkoutId`.

Attributes: `shop`, `draftOrderId`, `snapshot` (JSON: the line items and totals Shopify last
calculated), `ready` (a shipping address is on the draft), `ships` (a line needs shipping; absent on older
items, read as true), `createdAt`, `expiresAt` (ISO UTC), `ttl` (epoch seconds = expiresAt + 7 d),
`updateLeaseUntil`, and once completing: `jti` (the authorization behind the current CoDi request),
`completeLeaseUntil`, `orderId`, `orderName`, `orderUrl`, `phoneLast4` ("XX78"); `tier` (`platform`/`open`,
the tier that created it; absent = platform, S21).
No address, email or full phone is stored: Shopify holds those on the draft and order (data minimization).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from botocore.exceptions import ClientError

TTL_AFTER_EXPIRY = timedelta(days=7)
COMPLETE_LEASE = timedelta(seconds=60)


def _epoch(t: datetime) -> int:
    return int(t.astimezone(UTC).timestamp())


def _conditional_failed(e: ClientError) -> bool:
    return bool(e.response["Error"]["Code"] == "ConditionalCheckFailedException")


class CheckoutStore:
    def __init__(self, table: Any) -> None:
        self._table = table

    def get(self, checkout_id: str) -> dict[str, Any] | None:
        item: dict[str, Any] | None = self._table.get_item(
            Key={"checkoutId": checkout_id}, ConsistentRead=True
        ).get("Item")
        return item

    def create(self, item: dict[str, Any], expires_at: datetime) -> None:
        self._table.put_item(
            Item=item
            | {
                "expiresAt": expires_at.astimezone(UTC).isoformat(),
                "ttl": _epoch(expires_at + TTL_AFTER_EXPIRY),
            },
            ConditionExpression="attribute_not_exists(checkoutId)",
        )

    def lock_update(self, checkout_id: str, now: datetime) -> bool:
        """Take the short update lease, so `complete` can't start while Shopify is changing the draft
        (and `update` can't start once `complete` has). False: payment started or another update runs."""
        try:
            self._table.update_item(
                Key={"checkoutId": checkout_id},
                UpdateExpression="SET updateLeaseUntil = :until",
                ConditionExpression=(
                    "attribute_exists(checkoutId) AND attribute_not_exists(jti) AND "
                    "(attribute_not_exists(updateLeaseUntil) OR updateLeaseUntil < :now)"
                ),
                ExpressionAttributeValues={":now": _epoch(now), ":until": _epoch(now + COMPLETE_LEASE)},
            )
        except ClientError as e:
            if _conditional_failed(e):
                return False
            raise
        return True

    def save_snapshot(self, checkout_id: str, snapshot: str, ready: bool, ships: bool) -> bool:
        """Store Shopify's new totals. False if the checkout started completing meanwhile (no write)."""
        try:
            self._table.update_item(
                Key={"checkoutId": checkout_id},
                # SNAPSHOT is a DynamoDB reserved word
                UpdateExpression="SET #snap = :s, #ready = :r, ships = :sh REMOVE updateLeaseUntil",
                ExpressionAttributeNames={"#snap": "snapshot", "#ready": "ready"},
                ConditionExpression="attribute_exists(checkoutId) AND attribute_not_exists(jti)",
                ExpressionAttributeValues={":s": snapshot, ":r": ready, ":sh": ships},
            )
        except ClientError as e:
            if _conditional_failed(e):
                return False
            raise
        return True

    def claim_complete(self, checkout_id: str, jti: str, now: datetime) -> bool:
        """Take the right to turn the draft into an order (one worker at a time, leased)."""
        try:
            self._table.update_item(
                Key={"checkoutId": checkout_id},
                UpdateExpression="SET jti = :j, completeLeaseUntil = :until",
                ConditionExpression=(
                    "attribute_not_exists(orderId) AND "
                    "(attribute_not_exists(completeLeaseUntil) OR completeLeaseUntil < :now) AND "
                    "(attribute_not_exists(updateLeaseUntil) OR updateLeaseUntil < :now)"
                ),
                ExpressionAttributeValues={
                    ":j": jti,
                    ":now": _epoch(now),
                    ":until": _epoch(now + COMPLETE_LEASE),
                },
            )
        except ClientError as e:
            if _conditional_failed(e):
                return False
            raise
        return True

    def set_order(self, checkout_id: str, order_id: str, name: str, url: str) -> None:
        self._table.update_item(
            Key={"checkoutId": checkout_id},
            UpdateExpression="SET orderId = :o, orderName = :n, orderUrl = :u REMOVE completeLeaseUntil",
            ConditionExpression="attribute_not_exists(orderId) OR orderId = :o",
            ExpressionAttributeValues={":o": order_id, ":n": name, ":u": url},
        )

    def set_request(self, checkout_id: str, jti: str, phone_last4: str, replacing: str | None) -> bool:
        """Record the authorization behind the CoDi request. With `replacing` (a resend), only if the stored
        jti is still that one, so two racing resends can't both win. False if the condition failed."""
        kw: dict[str, Any] = {"ExpressionAttributeValues": {":j": jti, ":p": phone_last4}}
        if replacing is not None:
            kw["ConditionExpression"] = "jti = :prev"
            kw["ExpressionAttributeValues"][":prev"] = replacing
        try:
            self._table.update_item(
                Key={"checkoutId": checkout_id}, UpdateExpression="SET jti = :j, phoneLast4 = :p", **kw
            )
        except ClientError as e:
            if _conditional_failed(e):
                return False
            raise
        return True
