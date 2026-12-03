"""Shops table: install state and per-shop secrets, encrypted with the stage's KMS CMK.

Secrets (`accessToken`, `refreshToken`, later `peyApiKey`, `peyWebhookSecret`) are binary attributes from KMS
`Encrypt` with the encryption context `{shop, attr}` (the attribute name), so a blob copied to another
shop or attribute won't decrypt. Same contract as `shops.py` on the payment branch.
Direct `Encrypt` (≤ 4 KB plaintext) rather than a local data key: every secret here is far smaller, and it
needs no crypto library in the Lambda.

Shopify facts (shopify.dev "Access tokens", checked Dec 1, 2026): apps created on or after Dec 1, 2026 must
use expiring offline tokens (1 h, `expires_in` 3600) with a 90-day refresh token. A new token exchange retires
the previous token, which stays valid until its own expiry, so two concurrent exchanges both leave a working
token.
"""

from __future__ import annotations

import os
import secrets
import time
from datetime import UTC, datetime, timedelta
from functools import cache
from typing import Any

import boto3
import httpx
from botocore.config import Config
from botocore.exceptions import ClientError
from shopify_app import ShopifyApp, TokenExchangeAccessToken

_AWS_CONFIG = Config(connect_timeout=1, read_timeout=2, retries={"max_attempts": 2, "mode": "standard"})
# Fields wiped on uninstall (Pey ones are written by `pey_setup`); removing a missing attribute is a no-op.
SECRET_FIELDS = ("accessToken", "refreshToken", "peyApiKey", "peyWebhookSecret")
# Our clock vs Shopify's X-Shopify-Triggered-At: an install this close to the event still counts as older.
CLOCK_SKEW_SECONDS = 60
# Refresh or re-exchange this long before expiry so a token never dies mid-request.
EXPIRY_MARGIN = timedelta(minutes=5)


class ShopNotActiveError(Exception):
    """No usable token: the shop never installed, uninstalled, or its refresh token is dead."""


class RefreshFailedError(Exception):
    """The refresh call failed for a reason that may pass (network, 5xx, 429): retry later."""


# Refresh outcomes that no retry fixes: the merchant must open the app again (shopifyapp result codes).
_DEAD_REFRESH = frozenset({"invalid_grant", "refresh_token_expired", "invalid_client"})


@cache
def _ddb() -> Any:
    return boto3.client("dynamodb", config=_AWS_CONFIG)


@cache
def _kms() -> Any:
    return boto3.client("kms", config=_AWS_CONFIG)


@cache
def shopify_app() -> ShopifyApp:
    """The app's `shopifyapp` client (token exchange and refresh), shared by app home and the worker."""
    # shortcut: cached per container, so a rotated secret needs a redeploy; upgrade with old_client_secret.
    secret = boto3.client("secretsmanager", config=_AWS_CONFIG).get_secret_value(
        SecretId=os.environ["SHOPIFY_CLIENT_SECRET_NAME"]
    )["SecretString"]
    return ShopifyApp(client_id=os.environ["SHOPIFY_CLIENT_ID"], client_secret=str(secret))


def _table() -> str:
    return os.environ["SHOPS_TABLE_NAME"]


def encrypt(shop: str, attr: str, plaintext: str) -> bytes:
    resp = _kms().encrypt(
        KeyId=os.environ["SECRETS_KEY_ID"],
        Plaintext=plaintext.encode(),
        EncryptionContext={"shop": shop, "attr": attr},
    )
    return bytes(resp["CiphertextBlob"])


def decrypt(shop: str, attr: str, blob: bytes) -> str:
    resp = _kms().decrypt(CiphertextBlob=blob, EncryptionContext={"shop": shop, "attr": attr})
    return bytes(resp["Plaintext"]).decode()


def domain(shop_name: str) -> str:
    """`shopifyapp` names a shop without the suffix; our key is the full myshopify domain."""
    return shop_name if shop_name.endswith(".myshopify.com") else f"{shop_name}.myshopify.com"


def get(shop: str) -> dict[str, Any] | None:
    item = _ddb().get_item(TableName=_table(), Key={"shop": {"S": shop}}, ConsistentRead=True).get("Item")
    return dict(item) if item else None


def _expires_at(item: dict[str, Any]) -> datetime | None:
    raw = item.get("tokenExpiresAt", {}).get("S")
    return datetime.fromisoformat(raw.replace("Z", "+00:00")) if raw else None


def has_fresh_token(item: dict[str, Any] | None) -> bool:
    """ACTIVE with a token that outlives the margin. A token with no expiry (non-expiring) counts as fresh."""
    if not item or item.get("status", {}).get("S") != "ACTIVE" or "accessToken" not in item:
        return False
    expires = _expires_at(item)
    return expires is None or expires > datetime.now(UTC) + EXPIRY_MARGIN


def _token_updates(shop: str, token: TokenExchangeAccessToken) -> tuple[list[str], list[str], dict[str, Any]]:
    sets = ["accessToken = :at", "scopes = :sc"]
    removes: list[str] = []
    values: dict[str, Any] = {
        ":at": {"B": encrypt(shop, "accessToken", token.token)},
        ":sc": {"S": token.scope},
    }
    optional = {
        "refreshToken": (
            {"B": encrypt(shop, "refreshToken", token.refresh_token)} if token.refresh_token else None
        ),
        "tokenExpiresAt": {"S": token.expires} if token.expires else None,
        "refreshTokenExpiresAt": {"S": token.refresh_token_expires} if token.refresh_token_expires else None,
    }
    for name, value in optional.items():
        if value is None:
            removes.append(name)
        else:
            sets.append(f"{name} = :{name}")
            values[f":{name}"] = value
    return sets, removes, values


def save_install(shop: str, token: TokenExchangeAccessToken, client_id: str, started_at: datetime) -> bool:
    """Upsert after a token exchange. Safe to run twice: `shopKey` and `createdAt` are set once, the token
    fields are overwritten (last writer wins, and every exchanged token is valid until its own expiry).

    Refused (returns False) if an uninstall newer than `started_at` (when this exchange began) has landed:
    that token was revoked with the uninstall, and writing it would bring the shop back to ACTIVE."""
    sets, removes, values = _token_updates(shop, token)
    sets += [
        "#s = :active",
        "installedAt = :now",
        "clientId = :cid",
        "shopKey = if_not_exists(shopKey, :key)",
        "createdAt = if_not_exists(createdAt, :iso)",
    ]
    values.update(
        {
            ":active": {"S": "ACTIVE"},
            ":now": {"N": str(int(time.time()))},
            ":cid": {"S": client_id},
            # Random, unguessable path segment for the Pey webhook URL (architecture §7.1: 22 chars).
            ":key": {"S": secrets.token_urlsafe(16)[:22]},
            ":iso": {"S": datetime.now(UTC).isoformat()},
        }
    )
    values[":started"] = {"N": str(int(started_at.timestamp()))}
    try:
        _ddb().update_item(
            TableName=_table(),
            Key={"shop": {"S": shop}},
            UpdateExpression="SET " + ", ".join(sets) + (" REMOVE " + ", ".join(removes) if removes else ""),
            ConditionExpression="attribute_not_exists(uninstalledAt) OR uninstalledAt < :started",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues=values,
        )
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return False
        raise
    return True


def mark_uninstalled(shop: str, triggered_at: datetime) -> bool:
    """`app/uninstalled`: status UNINSTALLED and every per-shop secret removed. Idempotent.

    Applies only if the current install is older than the event (give or take CLOCK_SKEW_SECONDS), so a
    late or retried webhook from a previous install can't wipe the tokens of a reinstall. Returns False when
    there was nothing to apply. Keeps `shopKey`, `createdAt` and settings, so a reinstall keeps its webhook
    URL.
    """
    try:
        _ddb().update_item(
            TableName=_table(),
            Key={"shop": {"S": shop}},
            UpdateExpression="SET #s = :un, uninstalledAt = :t REMOVE " + ", ".join(SECRET_FIELDS),
            ConditionExpression=(
                "attribute_exists(shop) AND (attribute_not_exists(installedAt) OR installedAt <= :cutoff)"
            ),
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={
                ":un": {"S": "UNINSTALLED"},
                ":t": {"N": str(int(triggered_at.timestamp()))},
                ":cutoff": {"N": str(int(triggered_at.timestamp()) + CLOCK_SKEW_SECONDS)},
            },
        )
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return False
        raise
    return True


def access_token(shop: str, app: ShopifyApp, http_client: httpx.Client | None = None) -> str:
    """A usable Admin API token for background work (no merchant session): refresh it if it's about to expire.

    Raises ShopNotActiveError if the shop has no usable token; the merchant must open the app again.
    """
    item = get(shop)
    if has_fresh_token(item):
        assert item is not None
        return decrypt(shop, "accessToken", bytes(item["accessToken"]["B"]))
    if not item or item.get("status", {}).get("S") != "ACTIVE" or "refreshToken" not in item:
        raise ShopNotActiveError(shop)
    result = app.refresh_token_exchanged_access_token(
        {
            "shop": shop.removesuffix(".myshopify.com"),
            "access_mode": "offline",
            "refresh_token": decrypt(shop, "refreshToken", bytes(item["refreshToken"]["B"])),
            # Empty forces the refresh: we already decided the token is inside the margin.
            "expires": "",
            "refresh_token_expires": item.get("refreshTokenExpiresAt", {}).get("S", ""),
        },
        http_client=http_client,
    )
    if not result.ok or result.access_token is None:
        if result.log.code in _DEAD_REFRESH:
            raise ShopNotActiveError(f"{shop}: refresh refused ({result.log.code})")
        raise RefreshFailedError(f"{shop}: refresh failed ({result.log.code})")
    sets, removes, values = _token_updates(shop, result.access_token)
    values[":active"] = {"S": "ACTIVE"}
    values[":old"] = item["tokenExpiresAt"]  # present: a token without expiry never gets here
    try:
        # Only while still installed (a refresh racing an uninstall must not bring the tokens back) and only
        # over the pair we refreshed: a concurrent refresh that stored first keeps its (newer) pair.
        _ddb().update_item(
            TableName=_table(),
            Key={"shop": {"S": shop}},
            UpdateExpression="SET " + ", ".join(sets) + (" REMOVE " + ", ".join(removes) if removes else ""),
            ConditionExpression="#s = :active AND tokenExpiresAt = :old",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues=values,
        )
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
            raise
        stored = get(shop)
        if not has_fresh_token(stored):
            raise ShopNotActiveError(shop) from exc
        assert stored is not None
        return decrypt(shop, "accessToken", bytes(stored["accessToken"]["B"]))
    return result.access_token.token
