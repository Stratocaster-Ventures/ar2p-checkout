"""Onboarding step 5: the $0.01 self-test (merchant-onboarding.md, "Prueba de $0.01"; US-05).

`POST /app/api/self-test` sends 0.01 MXN with the shop's **own** client (`worker.pey_client`, so every stage
guard applies unchanged) to the phone the merchant types; `GET` polls Pey with `GET /transaction/{id}` until
it's paid. State lives on the `Shops` row (`selfTest*`); every write is conditional, so a double click sends
one push and two polls write one pass. The phone is never stored. In prod, `payment.self_test_blocks` keeps
real amounts off a shop until `selfTestPassedAt` exists.
"""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from functools import cache
from typing import Any

import boto3
import httpx
from aws_lambda_powertools import Logger
from boto3.dynamodb.types import TypeDeserializer
from botocore.config import Config
from botocore.exceptions import ClientError

from ar2p_checkout import shops

logger = Logger(service="app-home", child=True)

PREFIX = "selftest_"  # the `chargeId` in Pey metadata; pey_webhooks answers these without queueing
AMOUNT = Decimal("0.01")
EXPIRATION = shops.MIN_EXPIRATION_SEC
GRACE = 30
DAILY_CAP = 5
CONCEPT = "Prueba AR2P"
_MX = timezone(timedelta(hours=-6))  # Mexico City: UTC-6, no DST since 2022 (CLAUDE.md)
_AWS_CONFIG = Config(connect_timeout=1, read_timeout=2, retries={"max_attempts": 2, "mode": "standard"})

# Spanish copy: docs/features/merchant-onboarding.md, "Copy (self-test)".
MSG_PENDING = "Revisa tu celular → Aprueba en tu banco → Listo"
MSG_PASSED = "Cobro de $0.01 MXN recibido en {n} s."
MSG_EXPIRED = "La prueba venció sin aprobarse. Envía otra."
MSG_INVALID_STATE = "Tu cuenta CoDi aún no está activa en pey. Actívala en portal.pey.mx y vuelve a intentar."
MSG_KEY_REJECTED = "pey rechazó la llave. Revisa que esté activa y cópiala de nuevo."
MSG_PEY_DOWN = "No pudimos enviar la prueba: pey no respondió. Intenta de nuevo en unos minutos."
MSG_GUARD = "Ese número no puede recibir la prueba en este entorno."
MSG_REFUSED = "pey no aceptó la prueba. Revisa tu número e intenta de nuevo."
MSG_BAD_PHONE = "Escribe tu celular de 10 dígitos."
MSG_NO_KEY = "Primero guarda tu llave de API de pey (paso 1)."
MSG_NOT_ACTIVE = "Abre la app de nuevo desde tu admin de Shopify."
MSG_CAP = "Ya enviaste 5 pruebas hoy. Intenta de nuevo mañana."
MSG_UNAVAILABLE = "La prueba no está disponible en este entorno."
_FAILED = {
    "INVALID_STATE": MSG_INVALID_STATE,
    "key_rejected": MSG_KEY_REJECTED,
    "pey_unavailable": MSG_PEY_DOWN,
    "guard_refused": MSG_GUARD,
}


@cache
def _table() -> Any:
    return boto3.resource("dynamodb", config=_AWS_CONFIG).Table(os.environ["SHOPS_TABLE_NAME"])


def _now() -> int:
    return int(datetime.now(UTC).timestamp())


def _day(now: int) -> str:
    return datetime.fromtimestamp(now, _MX).date().isoformat()


def _get(shop: str) -> dict[str, Any] | None:
    item: dict[str, Any] | None = _table().get_item(Key={"shop": shop}, ConsistentRead=True).get("Item")
    return item


def view(item: dict[str, Any] | None) -> dict[str, str]:
    """`{status, message}` for the page: our copy only, never Pey's message, never the phone."""
    item = item or {}
    state = str(item.get("selfTestStatus", ""))
    if state == "PENDING":
        return {"status": "pending", "message": MSG_PENDING}
    if state == "PASSED":
        n = int(item.get("selfTestSecondsToPaid", 0))
        return {"status": "passed", "message": MSG_PASSED.format(n=n)}
    if state == "EXPIRED":
        return {"status": "expired", "message": MSG_EXPIRED}
    if state == "FAILED":
        return {"status": "failed", "message": _FAILED.get(str(item.get("selfTestError")), MSG_REFUSED)}
    return {"status": "none", "message": ""}


def view_raw(raw: dict[str, Any] | None) -> dict[str, str]:
    """`view` for a low-level (`{"S": …}`) item, as app home's page load reads it. No Pey call."""
    des = TypeDeserializer()
    return view({k: des.deserialize(v) for k, v in (raw or {}).items() if k.startswith("selfTest")})


def _log(event: str, item: dict[str, Any], level: str = "info", **extra: Any) -> None:
    getattr(logger, level)(
        "Self-test " + event.rsplit("_", 1)[-1],
        extra={"event": f"shop.self_test_{event}", "selfTestId": item.get("selfTestId")} | extra,
    )


def _finish(item: dict[str, Any], state: str, now: int, error: str | None = None) -> bool:
    """PENDING → `state` for this test only. False if another call already finished it (it writes nothing)."""
    sets = ["selfTestStatus = :state"]
    values: dict[str, Any] = {":state": state, ":id": item["selfTestId"], ":pending": "PENDING"}
    if state == "PASSED":
        sets += ["selfTestPassedAt = :now", "selfTestSecondsToPaid = :secs"]
        values |= {":now": now, ":secs": max(0, now - int(item["selfTestStartedAt"]))}
    if error:
        sets.append("selfTestError = :err")
        values[":err"] = error
    try:
        _table().update_item(
            Key={"shop": item["shop"]},
            UpdateExpression="SET " + ", ".join(sets),
            ConditionExpression="selfTestId = :id AND selfTestStatus = :pending",
            ExpressionAttributeValues=values,
        )
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return False
        raise
    return True


def _client(item: dict[str, Any]) -> Any:
    from ar2p_checkout import worker  # imports the `ar2p` library (not on PyPI yet) (ADR 007): only when used

    return worker.pey_client(shops.shop_from_item(item, shops.kms_decrypt))


def refresh(item: dict[str, Any]) -> dict[str, Any]:
    """Resolve a PENDING test: poll Pey (a read) if we have its transaction; expire it past the deadline."""
    if item.get("selfTestStatus") != "PENDING":
        return item
    from ar2p.pey import PeyError, PeyGuardError, PeyRetryable

    now, txn_id = _now(), item.get("selfTestTxnId")
    past_deadline = now > int(item.get("selfTestDeadline", 0))
    error = None if txn_id else "outcome_unknown"
    if txn_id:
        try:
            with _client(item) as pey:
                txn = pey.get_transaction(str(txn_id))
        except (PeyError, PeyGuardError, shops.ShopNotFound, httpx.HTTPError) as e:
            retryable = isinstance(e, (PeyRetryable, httpx.TransportError))
            logger.warning("Self-test poll failed", extra={"event": "shop.self_test_poll_failed",
                           "selfTestId": item.get("selfTestId"), "retryable": retryable,
                           "peyType": getattr(e, "type", type(e).__name__)})  # fmt: skip
            # Pey down: stay PENDING, even past the deadline (a PAID may still come back). A permanent error
            # (key revoked or rotated, unknown id) never answers again: past the deadline it ends the test.
            if retryable or not past_deadline:
                return item
            error = "poll_failed"
        else:
            if txn.status == "PAID":
                ok = txn.amount is not None and txn.amount == AMOUNT
                if _finish(item, "PASSED" if ok else "FAILED", now, None if ok else "amount_mismatch"):
                    _log("passed" if ok else "failed", item, "info" if ok else "error", transactionId=txn_id)
                return _get(item["shop"]) or item
    if past_deadline and _finish(item, "EXPIRED", now, error):
        _log("expired", item, reason=error)
    return (_get(item["shop"]) or item) if past_deadline else item


def _claim(shop: str, now: int) -> dict[str, Any] | None:
    """Take the shop's one self-test slot (no test in flight, ≤ DAILY_CAP starts today) and a numRef.

    One conditional UpdateItem per variant (same day: +1; new day: reset to 1). None if neither applies."""
    day = _day(now)
    base = (
        "#s = :active AND attribute_exists(peyApiKey) AND (attribute_not_exists(selfTestStatus)"
        " OR selfTestStatus <> :pending OR selfTestDeadline < :now)"
    )
    common = (
        "SET selfTestId = :id, selfTestStatus = :pending, selfTestStartedAt = :now,"
        " selfTestDeadline = :deadline, selfTestDay = :day, {starts}"
        " REMOVE selfTestTxnId, selfTestError, selfTestSecondsToPaid ADD numRefSeq :one"
    )
    values = {
        ":active": "ACTIVE",
        ":pending": "PENDING",
        ":now": now,
        ":id": PREFIX + uuid.uuid4().hex,
        ":deadline": now + EXPIRATION + GRACE,
        ":day": day,
        ":one": 1,
    }
    same_day = " AND selfTestDay = :day AND selfTestStarts < :cap"
    new_day = " AND (attribute_not_exists(selfTestDay) OR selfTestDay <> :day)"
    variants: tuple[tuple[str, str, dict[str, Any]], ...] = (
        ("selfTestStarts = selfTestStarts + :one", same_day, {":cap": DAILY_CAP}),
        ("selfTestStarts = :one", new_day, {}),
    )
    for starts, cond, extra in variants:
        try:
            out = _table().update_item(
                Key={"shop": shop},
                UpdateExpression=common.format(starts=starts),
                ConditionExpression=base + cond,
                ExpressionAttributeNames={"#s": "status"},
                ExpressionAttributeValues=values | extra,
                ReturnValues="ALL_NEW",
            )
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
                raise
            continue
        return dict(out["Attributes"])
    return None


def _push(item: dict[str, Any], pey: Any, phone: str) -> None:
    """POST /codi/pn for 0.01 MXN. Records the transaction, a failure, or nothing (outcome unknown)."""
    from ar2p.pey import PeyError, PeyGuardError, PeyInvalidState, PeyOutcomeUnknown, PeyRetryable
    from ar2p.phone import mask_phone

    test_id, now = str(item["selfTestId"]), _now()
    num_ref = str(int(item["numRefSeq"]) % 10**7 or 1)
    error: str | None = None
    try:
        push = pey.create_push(
            amount=AMOUNT,
            phone=phone,
            concept=CONCEPT,
            num_ref=num_ref,
            expiration=EXPIRATION,
            metadata={"chargeId": test_id, "shop": str(item["shop"]), "ref": "selftest"},
        )
    except PeyOutcomeUnknown as e:
        # ADR 005: Pey may have sent it. Never resent; it stays PENDING until the deadline expires it.
        _log("uncertain", item, "error", peyType=e.type, phone=mask_phone(phone))
        return
    except PeyInvalidState:
        error = "INVALID_STATE"
    except PeyRetryable:
        error = "pey_unavailable"
    except PeyGuardError:
        error = "guard_refused"
    except PeyError as e:
        error = "key_rejected" if e.status in (401, 403) else "push_refused"
    finally:
        pey.close()
    if error is not None:
        _finish(item, "FAILED", now, error)
        _log("failed", item, "warning", reason=error, phone=mask_phone(phone))
        return
    try:
        _table().update_item(
            Key={"shop": item["shop"]},
            UpdateExpression="SET selfTestTxnId = :txn",
            ConditionExpression="selfTestId = :id",
            ExpressionAttributeValues={":txn": push.transactionId, ":id": test_id},
        )
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
            raise
        # A new key was saved mid-push (pey_setup resets the test): this push proves the old key, so drop it.
        _log("superseded", item, "warning", transactionId=push.transactionId, phone=mask_phone(phone))
        return
    _log("started", item, transactionId=push.transactionId, phone=mask_phone(phone))


def start(shop: str, body: dict[str, Any]) -> tuple[int, dict[str, str]]:
    """(status, JSON body) for `POST /app/api/self-test`."""
    from ar2p.pey import PeyGuardError
    from ar2p.phone import normalize_phone

    raw = body.get("phone")
    try:
        if not isinstance(raw, str):
            raise TypeError("phone must be a string")
        phone = normalize_phone(raw)
    except (TypeError, ValueError):
        return 400, {"code": "bad_phone", "message": MSG_BAD_PHONE}
    item = _get(shop)
    if item is None or item.get("status") != "ACTIVE":
        return 409, {"code": "shop_not_active", "message": MSG_NOT_ACTIVE}
    if "peyApiKey" not in item:
        return 409, {"code": "pey_not_configured", "message": MSG_NO_KEY}
    if item.get("selfTestStatus") == "PENDING" and _now() <= int(item.get("selfTestDeadline", 0)):
        return 200, view(item)  # a double click: the test in flight, no second push
    # No Pey poll here (readiness N1): its retries could eat the Lambda's 25 s before the push even starts.
    # A stale PENDING past its deadline is simply claimed over by `_claim`; the page's GET polls a live one.
    try:
        pey = _client(item)  # before the claim: a config refusal leaves no PENDING behind
    except (PeyGuardError, shops.ShopNotFound):
        logger.warning("Self-test refused by the stage guard", extra={"event": "shop.self_test_unavailable"})
        return 409, {"code": "unavailable", "message": MSG_UNAVAILABLE}
    claimed = _claim(shop, _now())
    if claimed is None:
        pey.close()
        current = _get(shop) or {}
        if current.get("selfTestStatus") == "PENDING":
            return 200, view(current)  # a racing click won
        if current.get("status") != "ACTIVE" or "peyApiKey" not in current:
            return 409, {"code": "shop_not_active", "message": MSG_NOT_ACTIVE}
        return 429, {"code": "daily_cap", "message": MSG_CAP}
    _push(claimed, pey, phone)
    return 200, view(_get(shop))


def status(shop: str) -> tuple[int, dict[str, str]]:
    """(status, JSON body) for `GET /app/api/self-test`: polls Pey while a test is pending."""
    item = _get(shop)
    if item is None or item.get("status") != "ACTIVE":
        return 409, {"code": "shop_not_active", "message": MSG_NOT_ACTIVE}
    return 200, view(refresh(item))
