"""SQS `jobs` consumer: every side effect of the checkout path (architecture §2).

Message types: `SHOPIFY_WEBHOOK` (from the intake), `PEY_PAID` (from the Pey webhook Lambda), `EXPIRY_CHECK`
(one-time schedule) and `SWEEP` (5-min schedule). A failed record is reported in `batchItemFailures`, so only
it is retried; after 5 receives it goes to the DLQ (alarmed).
"""

from __future__ import annotations

import contextlib
import json
import os
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from functools import cache
from typing import Any

import boto3
from aws_lambda_powertools import Logger, Metrics
from aws_lambda_powertools.metrics import MetricUnit
from botocore.config import Config
from pydantic import SecretStr

from ar2p.pey import PeyClient
from ar2p.pey.client import LIVE_BASE_URL
from ar2p_checkout import gdpr, payment, pey_setup, shop_tokens
from ar2p_checkout.charges import Charge, ChargeRepository
from ar2p_checkout.charges.fsm import EXPIRY_GRACE
from ar2p_checkout.shopify_admin import ShopifyAdmin
from ar2p_checkout.shops import Shop, ShopStore
from ar2p_checkout.ucp import limits

logger = Logger(service="worker")
# Namespace from POWERTOOLS_METRICS_NAMESPACE = AR2PCheckout/{stage}. The `service` dimension is pinned:
# the UCP Lambda also sends pushes through `deps()`, and the ChargeNeedsAttention alarm wants service=worker.
metrics = Metrics(service="worker")
SIM_KEY = "sim-key-not-real"  # what a Pey double (ADR 011) gets instead of the shop's key
_AWS_CONFIG = Config(connect_timeout=2, read_timeout=5, retries={"max_attempts": 3, "mode": "standard"})


def pey_client(shop: Shop, payer: str | None = None) -> PeyClient:
    """The shop's own key (ADR 002). Live in prod, or outside prod only by explicit opt-in (`PEY_LIVE=1`,
    ADR 010, 0.01 MXN). A Pey double (ADR 011) gets a fake key. Outside prod, only `CODI_TEST_PHONE` pays,
    unless open payers is on (ADR 015): then only `payer`, the phone this client is built to charge."""
    stage = os.environ["STAGE"]
    test_phone = os.environ.get("CODI_TEST_PHONE")
    double = stage != "prod" and "PEY_BASE_URL" in os.environ
    allowed = {payer} if payer and payment.open_payers() else ({test_phone} if test_phone else None)
    return PeyClient(
        sim_key() if double else shop.secret("peyApiKey"),  # a Pey double never sees the real key
        base_url=os.environ.get("PEY_BASE_URL", LIVE_BASE_URL),
        live=pey_setup.pey_live(),
        stage=stage,
        max_live_amount=Decimal(os.environ.get("PEY_MAX_LIVE_AMOUNT", "0.01")),
        allowed_phones=allowed if stage != "prod" else None,
    )


def sim_key() -> SecretStr:
    """The bearer for a Pey double: the hosted double's stage token (`ar2p` ADR 010) when
    `PEY_SIM_TOKEN_SECRET_ARN` is set, else the fake key a local or tunnelled double accepts."""
    arn = os.environ.get("PEY_SIM_TOKEN_SECRET_ARN")
    return SecretStr(_secret_string(arn)) if arn else SecretStr(SIM_KEY)


@cache
def _secret_string(arn: str) -> str:  # once per container
    sm = boto3.client("secretsmanager", config=_AWS_CONFIG)
    return str(sm.get_secret_value(SecretId=arn)["SecretString"])


def shopify_token(shop: Shop) -> SecretStr:
    """The shop's Admin API token: the one place the worker reads it.

    Expiring offline tokens live 1 h (apps created on or after Dec 1, 2026), so this refreshes and stores the
    rotation when needed. Raises `ShopNotActiveError` when no retry helps (uninstalled, or a dead refresh
    token: the merchant must reopen the app); `payment.settle` hands such a paid charge to a human.
    `RefreshFailedError` (network, 5xx) is retried like any other job failure.
    """
    return SecretStr(shop_tokens.access_token(shop.shop, shop_tokens.shopify_app()))


def _schedule_expiry(charge: Charge) -> None:
    assert charge.expires_at is not None
    due = (charge.expires_at + EXPIRY_GRACE).astimezone(UTC)
    # Scheduler takes whole seconds: round up so the check never fires before the deadline (TooEarly).
    at = due.replace(microsecond=0) + timedelta(seconds=1 if due.microsecond else 0)
    client = boto3.client("scheduler", config=_AWS_CONFIG)
    with contextlib.suppress(client.exceptions.ConflictException):  # a redelivery already created it
        client.create_schedule(
            Name=f"exp-{charge.charge_id}",
            GroupName=os.environ["SCHEDULE_GROUP"],
            ScheduleExpression=f"at({at:%Y-%m-%dT%H:%M:%S})",
            ScheduleExpressionTimezone="UTC",
            FlexibleTimeWindow={"Mode": "OFF"},
            ActionAfterCompletion="DELETE",
            Target={
                "Arn": os.environ["JOBS_QUEUE_ARN"],
                "RoleArn": os.environ["SCHEDULER_ROLE_ARN"],
                "Input": json.dumps({"type": "EXPIRY_CHECK", "chargeId": charge.charge_id}),
                "RetryPolicy": {"MaximumRetryAttempts": 3},
            },
        )


def _needs_attention(charge: Charge) -> None:
    # Contract with the `ChargeNeedsAttention` alarm (architecture §9): Count 1 per transition.
    metrics.add_metric(name="ChargeNeedsAttention", unit=MetricUnit.Count, value=1)
    logger.error(
        "Charge needs attention",
        extra={"event": "charge.needs_attention", "chargeId": charge.charge_id, "shop": charge.shop,
               "reason": charge.error},
    )  # fmt: skip


def _open_payer_limiter() -> limits.Limiter | None:
    if not payment.open_payers():
        return None
    try:
        return limits.from_env()
    except Exception:
        # shortcut: a failed secret read leaves this container without counters (every open-payer push is
        # refused, fail closed) until Lambda recycles it; retry per job if the demo stack ever sees it.
        logger.exception("Open-payer limiter unavailable", extra={"event": "charge.limit_unavailable"})
        return None


@cache
def deps() -> payment.Deps:
    ddb = boto3.resource("dynamodb", config=_AWS_CONFIG)
    return payment.Deps(
        repo=ChargeRepository(dynamodb=ddb),
        shops=ShopStore(ddb.Table(os.environ["SHOPS_TABLE"])),
        pey_for=pey_client,
        admin_for=lambda shop: ShopifyAdmin(shop.shop, shopify_token(shop)),
        schedule_expiry=_schedule_expiry,
        needs_attention=_needs_attention,
        now=lambda: datetime.now(UTC),
        limiter=_open_payer_limiter(),
    )


@cache
def gdpr_tables() -> gdpr.Tables:
    return gdpr.Tables.from_env(boto3.resource("dynamodb", config=_AWS_CONFIG))


def dispatch(deps: payment.Deps, msg: dict[str, Any]) -> None:
    kind = msg.get("type")
    if kind == "SHOPIFY_WEBHOOK":
        if msg.get("topic") in gdpr.TOPICS:
            if gdpr.handle(gdpr_tables(), msg):
                # Alarmed (GdprNeedsHuman): a data request to compile, or a request we couldn't apply.
                metrics.add_metric(name="GdprNeedsHuman", unit=MetricUnit.Count, value=1)
            return
        if msg.get("topic") != "orders/create":
            return  # orders/cancelled and app/uninstalled land with their own features
        order = json.loads(msg["payload"]) if msg.get("payload") else None
        if not isinstance(order, dict) or "id" not in order:
            logger.error("orders/create without an order id", extra={"event": "order.unreadable"})
            return
        gateways = order.get("payment_gateway_names")
        payment.start_charge(
            deps, msg["shop"], str(order["id"]), gateways if isinstance(gateways, list) else None
        )
    elif kind == "PEY_PAID":
        payment.record_payment(
            deps, msg["shop"], msg["transactionId"], msg.get("amountCentavos"), msg.get("chargeId"), "webhook"
        )
    elif kind == "EXPIRY_CHECK":
        payment.expiry_check(deps, msg["chargeId"])
    elif kind == "SWEEP":
        failures = payment.sweep(deps)
        if failures:
            # No retry: the next 5-min tick is the retry. Counted for alarms instead of going to the DLQ.
            metrics.add_metric(name="SweepFailures", unit=MetricUnit.Count, value=failures)
    else:
        logger.error("Unknown job type", extra={"event": "job.unknown", "jobType": kind})


@metrics.log_metrics
@logger.inject_lambda_context(clear_state=True)
def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    failures = []
    for record in event.get("Records", []):
        try:
            dispatch(deps(), json.loads(record["body"]))
        except payment.RetryLater as e:
            logger.warning("Retry later", extra={"event": "job.retry", "reason": str(e)})
            failures.append({"itemIdentifier": record["messageId"]})
        except Exception:
            logger.exception("Job failed", extra={"event": "job.failed"})
            failures.append({"itemIdentifier": record["messageId"]})
    return {"batchItemFailures": failures}
