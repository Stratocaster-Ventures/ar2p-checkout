"""`POST /pey/webhooks/{shopKey}`: verify Pey's Standard Webhooks signature with that shop's secret, dedupe on
`webhook-id`, enqueue a `PEY_PAID` job, answer fast. The worker matches, checks the amount and settles.

Verification and dedupe are the `ar2p` library's (`ar2p.webhooks`), not copies.
"""

from __future__ import annotations

import base64
import binascii
import json
import os
from functools import cache
from typing import Any

import boto3
from aws_lambda_powertools import Logger
from botocore.config import Config

from ar2p.webhooks import DynamoDedupeStore, Outcome, WebhookError, process_once, verify_and_parse
from ar2p_checkout.payment import centavos_or_none
from ar2p_checkout.self_test import PREFIX as SELF_TEST_PREFIX
from ar2p_checkout.shops import ShopNotFound, ShopStore

logger = Logger(service="pey-webhooks")
_AWS_CONFIG = Config(connect_timeout=1, read_timeout=3, retries={"max_attempts": 2, "mode": "standard"})


@cache
def _shops() -> ShopStore:
    return ShopStore(boto3.resource("dynamodb", config=_AWS_CONFIG).Table(os.environ["SHOPS_TABLE"]))


@cache
def _dedupe() -> DynamoDedupeStore:
    return DynamoDedupeStore(boto3.client("dynamodb", config=_AWS_CONFIG), os.environ["EVENTS_TABLE_NAME"])


@cache
def _sqs() -> Any:
    return boto3.client("sqs", config=_AWS_CONFIG)


def _response(status: int) -> dict[str, Any]:
    return {"statusCode": status, "body": ""}


def _body(event: dict[str, Any]) -> bytes | None:
    body = event.get("body") or ""
    if not event.get("isBase64Encoded"):
        return str(body).encode("utf-8")
    try:
        return base64.b64decode(body, validate=True)
    except binascii.Error:
        return None


@logger.inject_lambda_context(clear_state=True)
def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    shop_key = (event.get("pathParameters") or {}).get("shopKey", "")
    headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    body = _body(event)
    try:
        shop = _shops().by_key(shop_key)
        if body is None:
            raise WebhookError("undecodable body")
        verified = verify_and_parse(shop.secret("peyWebhookSecret").get_secret_value(), body, headers)
    except (ShopNotFound, WebhookError):
        # Same answer for an unknown shopKey and a bad signature: don't confirm which keys exist.
        logger.warning("Pey webhook rejected", extra={"event": "webhook.signature_invalid"})
        return _response(401)
    logger.append_keys(shop=shop.shop, webhookId=verified.webhook_id)
    ev = verified.event
    if ev is None or ev.type != "codi.pn.payment_received":
        logger.info("Pey webhook type not handled here", extra={"event": "webhook.ignored"})
        return _response(200)  # QR payments land with the Thank-you QR feature

    charge_id = ev.metadata.externalMetadata.get("chargeId")
    if isinstance(charge_id, str) and charge_id.startswith(SELF_TEST_PREFIX):
        # The $0.01 self-test: app home polls Pey for it; it matches no charge, so queueing would only retry.
        logger.info("Self-test payment; not queued", extra={"event": "webhook.self_test"})
        return _response(200)
    message = {
        "type": "PEY_PAID",
        "shop": shop.shop,
        "webhookId": verified.webhook_id,
        "transactionId": ev.transactionId,
        "amountCentavos": centavos_or_none(ev.amount),  # None → the worker flags a mismatch
        "chargeId": charge_id,
    }

    def enqueue() -> None:
        _sqs().send_message(QueueUrl=os.environ["JOBS_QUEUE_URL"], MessageBody=json.dumps(message))

    try:
        outcome = process_once(_dedupe(), verified.webhook_id, enqueue)
    except Exception:
        logger.exception("Enqueue failed; asking Pey to retry", extra={"event": "webhook.enqueue_failed"})
        return _response(500)
    if outcome is Outcome.IN_FLIGHT:
        return _response(503)
    logger.info("Pey webhook queued", extra={"event": "webhook.queued", "outcome": outcome.value})
    return _response(200)
