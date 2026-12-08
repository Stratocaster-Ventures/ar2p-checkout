"""Onboarding steps 1-2: store the shop's own Pey API key and Pey webhook secret (merchant-onboarding.md).

`POST /app/api/pey` (app home, ID token already verified) → validate → optional live key check → one
conditional write on the `Shops` row. Secrets are KMS-encrypted with context `{shop, attr}`
(`shop_tokens.encrypt`); the app-home role may Encrypt both but Decrypt only the key (the $0.01 self-test,
step 5), never the webhook secret. Saving a new key resets the self-test. Nothing secret is logged or
sent back: the page shows the key's last 4 characters and "Secreto guardado".
"""

from __future__ import annotations

import base64
import binascii
import os
import re
from datetime import UTC, datetime
from typing import Any

import httpx
from aws_lambda_powertools import Logger
from botocore.exceptions import ClientError
from pydantic import SecretStr

from ar2p_checkout import shop_tokens

logger = Logger(service="app-home", child=True)

# No documented Pey key format (spec/pey-openapi.json: an opaque bearer token), so only sanity bounds:
# printable ASCII, no whitespace (Q-PEY-KEY-FORMAT).
_KEY = re.compile(r"^[\x21-\x7e]{8,512}$")
_WHSEC = re.compile(r"^whsec_[\x21-\x7e]{1,500}$")

# Spanish copy: docs/features/merchant-onboarding.md, "Copy".
MSG_EMPTY = "Pega tu llave de API de pey o el secreto del webhook."
MSG_BAD_KEY = "La llave de API no es válida. Cópiala completa desde portal.pey.mx, sin espacios."
MSG_BAD_WHSEC = (
    "El secreto del webhook no es válido. Cópialo completo desde portal.pey.mx (empieza con whsec_)."
)
MSG_KEY_REJECTED = "pey rechazó la llave. Revisa que esté activa y cópiala de nuevo."
MSG_PEY_DOWN = "No pudimos verificar la llave con pey. Intenta de nuevo en unos minutos."
MSG_NOT_ACTIVE = "Abre la app de nuevo desde tu admin de Shopify."
KEY_NONE = "Aún no has guardado tu llave."
KEY_VERIFIED = "Llave guardada: ••••{last4}. Verificada con pey."
KEY_UNVERIFIED = "Llave guardada: ••••{last4}. Se verificará con la prueba de $0.01."
SECRET_NONE = "Aún no has guardado el secreto."  # noqa: S105 - UI copy
SECRET_SAVED = "Secreto guardado"  # noqa: S105 - UI copy


SELF_TEST_RESET = (
    "selfTestPassedAt",
    "selfTestStatus",
    "selfTestId",
    "selfTestTxnId",
    "selfTestError",
    "selfTestSecondsToPaid",
)


class Problem(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(code)
        self.status, self.code, self.message = status, code, message


def statuses(item: dict[str, Any] | None) -> tuple[str, str]:
    """(key status, secret status) for a raw `Shops` item: last 4 and flags only, never a secret."""
    item = item or {}
    last4 = item.get("peyKeyLast4", {}).get("S")
    if "peyApiKey" not in item or not last4:
        key = KEY_NONE
    else:
        verified = item.get("peyKeyVerified", {}).get("BOOL") is True
        key = (KEY_VERIFIED if verified else KEY_UNVERIFIED).format(last4=last4)
    return key, (SECRET_SAVED if "peyWebhookSecret" in item else SECRET_NONE)


def _decodes(secret: str) -> bool:
    """Standard Webhooks secrets are `whsec_` + base64. A paste with one stray character still matches the
    prefix but can never verify a webhook (dev, Dec 7), so refuse it here instead of failing every webhook."""
    body = secret.removeprefix("whsec_")
    try:  # padding optional, as in the standardwebhooks verifier
        return len(base64.b64decode(body + "=" * (-len(body) % 4), validate=True)) >= 16
    except binascii.Error:
        return False


def parse(body: dict[str, Any]) -> tuple[str | None, str | None]:
    """(api key, webhook secret), trimmed; None = not sent. Raises Problem(400) on anything invalid."""
    raw_key, raw_secret = body.get("apiKey", ""), body.get("webhookSecret", "")
    if not isinstance(raw_key, str) or not isinstance(raw_secret, str):
        raise Problem(400, "bad_body", MSG_EMPTY)
    key, secret = raw_key.strip() or None, raw_secret.strip() or None
    if key is None and secret is None:
        raise Problem(400, "empty", MSG_EMPTY)
    if key is not None and not _KEY.match(key):
        raise Problem(400, "bad_key", MSG_BAD_KEY)
    if secret is not None and not (_WHSEC.match(secret) and _decodes(secret)):
        raise Problem(400, "bad_webhook_secret", MSG_BAD_WHSEC)
    return key, secret


def pey_live() -> bool:
    """May this Lambda talk to the live Pey API? Prod, or a non-prod stage deployed with
    `-c peyLive=true` (`PEY_LIVE=1`, ADR 010). Shared with `worker.pey_client`; the client's non-prod
    guards apply either way."""
    return os.environ.get("STAGE") == "prod" or os.environ.get("PEY_LIVE") == "1"


def verify_key(key: str) -> None:
    """`GET /transaction/api-key` (moves no money). Raises Problem if Pey refuses the key or fails."""
    # Imported here: the private `ar2p` library isn't installable in CI (ADR 007); only live stages get here.
    from ar2p.pey import PeyClient, PeyError
    from ar2p.pey.client import LIVE_BASE_URL

    try:
        with PeyClient(
            SecretStr(key),
            base_url=os.environ.get("PEY_BASE_URL", LIVE_BASE_URL),
            live=True,
            stage=os.environ["STAGE"],
        ) as pey:
            pey.list_transactions()
    except PeyError as e:
        if e.status in (401, 403):
            raise Problem(400, "key_rejected", MSG_KEY_REJECTED) from None
        raise Problem(503, "pey_unavailable", MSG_PEY_DOWN) from None
    except httpx.HTTPError:
        raise Problem(503, "pey_unavailable", MSG_PEY_DOWN) from None


def save(shop: str, key: str | None, secret: str | None, verified: bool) -> dict[str, Any]:
    """One conditional write, only while the shop is ACTIVE. Last write wins. Returns the new item."""
    sets = ["peyConfiguredAt = :at"]
    values: dict[str, Any] = {":at": {"S": datetime.now(UTC).isoformat()}, ":active": {"S": "ACTIVE"}}
    if key is not None:
        sets += ["peyApiKey = :k", "peyKeyLast4 = :l4", "peyKeyVerified = :v"]
        values |= {
            ":k": {"B": shop_tokens.encrypt(shop, "peyApiKey", key)},
            ":l4": {"S": key[-4:]},
            ":v": {"BOOL": verified},
        }
    if secret is not None:
        sets.append("peyWebhookSecret = :w")
        values[":w"] = {"B": shop_tokens.encrypt(shop, "peyWebhookSecret", secret)}
    # A self-test proves the key it ran with: a new key resets it (and closes the prod gate) until it passes
    # again. An in-flight test loses its id, so a payment to the old key can't pass it. The daily count stays.
    removes = " REMOVE " + ", ".join(SELF_TEST_RESET) if key is not None else ""
    try:
        out = shop_tokens._ddb().update_item(
            TableName=os.environ["SHOPS_TABLE_NAME"],
            Key={"shop": {"S": shop}},
            UpdateExpression="SET " + ", ".join(sets) + removes,
            ConditionExpression="#s = :active",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues=values,
            ReturnValues="ALL_NEW",
        )
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
            raise Problem(409, "shop_not_active", MSG_NOT_ACTIVE) from None
        raise
    return dict(out["Attributes"])


def handle(shop: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """(status, JSON body) for `POST /app/api/pey`."""
    try:
        key, secret = parse(body)
        verified = False
        if key is not None and pey_live():
            verify_key(key)
            verified = True
        item = save(shop, key, secret, verified)
    except Problem as p:
        logger.warning("Pey setup refused", extra={"event": "shop.pey_setup_refused", "code": p.code})
        return p.status, {"code": p.code, "message": p.message}
    logger.info(
        "Pey setup saved",
        extra={"event": "shop.pey_configured", "keySaved": key is not None, "secretSaved": secret is not None,
               "keyVerified": verified},
    )  # fmt: skip
    key_status, secret_status = statuses(item)
    return 200, {"keyStatus": key_status, "secretStatus": secret_status}
