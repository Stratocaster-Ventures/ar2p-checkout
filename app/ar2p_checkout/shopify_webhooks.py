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
from botocore.exceptions import ClientError
from shopify_app.verify.webhook import verify_webhook_req

logger = Logger(service="shopify-webhooks")

TOPICS = frozenset(
    {
        "orders/create",
        "orders/cancelled",
        "app/uninstalled",
        # Mandatory compliance (GDPR) topics: acknowledged and queued; the worker handles them later.
        "customers/data_request",
        "customers/redact",
        "shop/redact",
    }
)
DEDUPE_TTL_SECONDS = 7 * 24 * 3600
# SQS caps a message at 256 KiB; keep headroom for the envelope. The worker re-reads orders by GraphQL anyway.
MAX_PAYLOAD_BYTES = 200_000


@cache
def _dynamodb() -> Any:
    return boto3.client("dynamodb")


@cache
def _sqs() -> Any:
    return boto3.client("sqs")


@cache
def _client_secret() -> str:
    # shortcut: cached per container, so a rotated secret needs a redeploy; upgrade with old_client_secret.
    resp = boto3.client("secretsmanager").get_secret_value(SecretId=os.environ["SHOPIFY_CLIENT_SECRET_NAME"])
    return str(resp["SecretString"])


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
        _dynamodb().put_item(
            TableName=table,
            Item={
                **key,
                "receivedAt": {"S": datetime.now(UTC).isoformat()},
                "ttl": {"N": str(now + DEDUPE_TTL_SECONDS)},
            },
            ConditionExpression="attribute_not_exists(eventKey)",
        )
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
            raise
        logger.warning("Duplicate delivery", extra={"event": "webhook.duplicate"})
        return _response(200)

    payload: str | None = body if len(body.encode("utf-8")) <= MAX_PAYLOAD_BYTES else None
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
    try:
        _sqs().send_message(QueueUrl=os.environ["JOBS_QUEUE_URL"], MessageBody=json.dumps(message))
    except ClientError:
        # Release the dedupe key so Shopify's retry isn't swallowed as a duplicate.
        logger.exception("Enqueue failed; asking Shopify to retry", extra={"event": "webhook.enqueue_failed"})
        _dynamodb().delete_item(TableName=table, Key=key)
        return _response(500)

    logger.info(
        "Shopify webhook queued",
        extra={"event": "webhook.queued", "payloadOmitted": payload is None},
    )
    return _response(200)
