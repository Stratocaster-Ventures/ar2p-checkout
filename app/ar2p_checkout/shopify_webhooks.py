"""Shopify webhook intake: verify HMAC, dedupe by X-Shopify-Webhook-Id, enqueue, return 200 fast.

API Gateway HTTP API (payload v2.0) → this Lambda → SQS `jobs`. All real work happens in the worker.
Header names and semantics: shopify.dev "Webhook delivery structure" and "Subscribe over HTTPS"
(checked Nov 30, 2026).
"""

from __future__ import annotations

import base64
import binascii
import json
import os
import time
from datetime import UTC, datetime
from functools import cache
from typing import Any

import boto3
from aws_lambda_powertools import Logger
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from shopify_app.verify.webhook import verify_webhook_req

from ar2p_checkout import shop_tokens

logger = Logger(service="shopify-webhooks")

TOPICS = frozenset(
    {
        "orders/create",
        "orders/cancelled",
        "app/uninstalled",
        # Mandatory compliance (GDPR) topics: acknowledged and queued; the worker applies them (gdpr.py).
        "customers/data_request",
        "customers/redact",
        "shop/redact",
    }
)
DEDUPE_TTL_SECONDS = 7 * 24 * 3600
# A delivery owns its dedupe record for this long. If it dies between the put and the send, Shopify's
# next retry reclaims the record once the lease is over, so a crash can't turn into a lost webhook.
LEASE_SECONDS = 30
GDPR_TOPICS = frozenset({"customers/data_request", "customers/redact", "shop/redact"})
# Each call fails fast so the handler can still release its lease and answer inside Shopify's 5 s window.
_AWS_CONFIG = Config(connect_timeout=1, read_timeout=2, retries={"max_attempts": 2, "mode": "standard"})
# SQS caps a message at 256 KiB; keep headroom for the envelope. The worker re-reads orders by GraphQL anyway.
MAX_PAYLOAD_BYTES = 200_000


@cache
def _dynamodb() -> Any:
    return boto3.client("dynamodb", config=_AWS_CONFIG)


@cache
def _sqs() -> Any:
    return boto3.client("sqs", config=_AWS_CONFIG)


@cache
def _client_secret() -> str:
    # shortcut: cached per container, so a rotated secret needs a redeploy; upgrade with old_client_secret.
    resp = boto3.client("secretsmanager", config=_AWS_CONFIG).get_secret_value(
        SecretId=os.environ["SHOPIFY_CLIENT_SECRET_NAME"]
    )
    return str(resp["SecretString"])


def _gdpr_identifiers(body: str) -> str | None:
    """Only the ids the worker needs to find our rows. Never forward the customer's email or phone.

    We key everything by shop and order, so `orders_to_redact` / `orders_requested` (plus the customer and
    request ids for the audit trail) are enough. Fields per shopify.dev "Privacy law compliance".
    """
    try:
        data = json.loads(body)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    customer = data.get("customer")
    request = data.get("data_request")
    kept = {
        "shop_id": data.get("shop_id"),
        "shop_domain": data.get("shop_domain"),
        "customer_id": customer.get("id") if isinstance(customer, dict) else None,
        "orders_to_redact": data.get("orders_to_redact"),
        "orders_requested": data.get("orders_requested"),
        "data_request_id": request.get("id") if isinstance(request, dict) else None,
    }
    return json.dumps({k: v for k, v in kept.items() if v is not None})


def _response(status: int) -> dict[str, Any]:
    return {"statusCode": status, "body": ""}


def _raw_body(event: dict[str, Any]) -> str | None:
    """The exact bytes Shopify signed, as text. None if it can't be the body Shopify sent."""
    body = event.get("body") or ""
    if not event.get("isBase64Encoded"):
        return str(body)
    try:
        # Valid UTF-8 round-trips byte for byte, so the HMAC over body.encode() matches the raw bytes.
        return base64.b64decode(body, validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError):
        return None


def _triggered_at(headers: dict[str, str]) -> datetime:
    """When Shopify says the event happened; now if the header is missing or unparseable."""
    try:
        at = datetime.fromisoformat(headers.get("x-shopify-triggered-at", ""))
    except ValueError:
        return datetime.now(UTC)
    return at if at.tzinfo else at.replace(tzinfo=UTC)


def _release(table: str, key: dict[str, Any]) -> None:
    """Drop our PENDING claim so a retry needn't wait out the lease. If this fails, the lease expires."""
    try:
        _dynamodb().delete_item(
            TableName=table,
            Key=key,
            ConditionExpression="#s = :pending",
            ExpressionAttributeNames={"#s": "state"},
            ExpressionAttributeValues={":pending": {"S": "PENDING"}},
        )
    except (ClientError, BotoCoreError):
        logger.exception("Lease release failed", extra={"event": "webhook.release_failed"})


@logger.inject_lambda_context(clear_state=True)
def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    body = _raw_body(event)
    if body is None:
        logger.error("Undecodable webhook body", extra={"event": "webhook.signature_invalid"})
        return _response(401)

    result = verify_webhook_req(
        {
            "method": event["requestContext"]["http"]["method"],
            "headers": headers,
            "url": "",
            "body": body,
        },
        {"client_id": "", "client_secret": _client_secret(), "old_client_secret": None},
    )
    if not result.ok:
        # Shopify's compliance review expects 401 on a bad HMAC; same for a missing header. No body echo.
        logger.error(
            "Shopify webhook failed verification",
            extra={"event": "webhook.signature_invalid", "code": result.log.code},
        )
        return _response(401)

    webhook_id = headers.get("x-shopify-webhook-id", "")
    topic = headers.get("x-shopify-topic", "")
    shop = headers.get("x-shopify-shop-domain", "")
    logger.append_keys(shop=shop, topic=topic, webhookId=webhook_id)
    if not (webhook_id and topic and shop):
        logger.error("Signed webhook without id, topic or shop header", extra={"event": "webhook.malformed"})
        return _response(400)

    if topic not in TOPICS:
        logger.warning("Ignoring unsubscribed topic", extra={"event": "webhook.topic_unknown"})
        return _response(200)

    table = os.environ["EVENTS_TABLE_NAME"]
    key = {"eventKey": {"S": f"shopify#{webhook_id}"}}
    now = int(time.time())
    try:
        # Claim the delivery: a new id, or a PENDING one whose owner's lease ran out (crashed or timed out).
        _dynamodb().put_item(
            TableName=table,
            Item={
                **key,
                "state": {"S": "PENDING"},
                "leaseUntil": {"N": str(now + LEASE_SECONDS)},
                "receivedAt": {"S": datetime.now(UTC).isoformat()},
                "ttl": {"N": str(now + DEDUPE_TTL_SECONDS)},
            },
            ConditionExpression="attribute_not_exists(eventKey) OR (#s = :pending AND leaseUntil < :now)",
            ExpressionAttributeNames={"#s": "state"},
            ExpressionAttributeValues={":pending": {"S": "PENDING"}, ":now": {"N": str(now)}},
            ReturnValuesOnConditionCheckFailure="ALL_OLD",
        )
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
            raise
        if exc.response.get("Item", {}).get("state", {}).get("S") == "DONE":
            logger.warning("Duplicate delivery", extra={"event": "webhook.duplicate"})
            return _response(200)
        # Another invocation holds the lease and may still enqueue; let Shopify retry rather than risk a loss.
        logger.warning(
            "Delivery in flight elsewhere; asking Shopify to retry", extra={"event": "webhook.in_flight"}
        )
        return _response(503)

    payload = _gdpr_identifiers(body) if topic in GDPR_TOPICS else body
    if payload is not None and len(payload.encode("utf-8")) > MAX_PAYLOAD_BYTES:
        payload = None
    message = {
        "type": "SHOPIFY_WEBHOOK",
        "webhookId": webhook_id,
        "eventId": headers.get("x-shopify-event-id"),
        "topic": topic,
        "shop": shop,
        "apiVersion": headers.get("x-shopify-api-version"),
        "triggeredAt": headers.get("x-shopify-triggered-at"),
        "payload": payload,
    }
    if topic == "app/uninstalled":
        # Here, not in the worker: one conditional write, and the tokens must go even if the queue backs up.
        try:
            applied = shop_tokens.mark_uninstalled(shop, _triggered_at(headers))
        except (ClientError, BotoCoreError):
            logger.exception(
                "Uninstall failed; asking Shopify to retry", extra={"event": "shop.uninstall_failed"}
            )
            _release(table, key)
            return _response(500)
        logger.info("Shop uninstalled", extra={"event": "shop.uninstalled", "applied": applied})
        # False = a late uninstall from a previous install: the worker leaves the reinstall's charges alone.
        message["uninstallApplied"] = applied

    try:
        _sqs().send_message(QueueUrl=os.environ["JOBS_QUEUE_URL"], MessageBody=json.dumps(message))
    except (ClientError, BotoCoreError):
        logger.exception("Enqueue failed; asking Shopify to retry", extra={"event": "webhook.enqueue_failed"})
        _release(table, key)
        return _response(500)

    try:
        _dynamodb().update_item(
            TableName=table,
            Key=key,
            UpdateExpression="SET #s = :done REMOVE leaseUntil",
            ExpressionAttributeNames={"#s": "state"},
            ExpressionAttributeValues={":done": {"S": "DONE"}},
        )
    except (ClientError, BotoCoreError):
        # Already queued, so 200. Worst case a retry after the lease enqueues again; the worker is idempotent.
        logger.exception("Could not mark delivery done", extra={"event": "webhook.mark_done_failed"})

    logger.info(
        "Shopify webhook queued",
        extra={"event": "webhook.queued", "payloadOmitted": payload is None},
    )
    return _response(200)
