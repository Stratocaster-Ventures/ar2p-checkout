"""The `Shops` table (architecture §7.1): per-shop settings and KMS-encrypted secrets.

Secret attributes (`peyApiKey`, `peyWebhookSecret`, `accessToken`) are DynamoDB Binary values holding a KMS
ciphertext made with `kms.encrypt(KeyId=<the stage CMK>, Plaintext=..., EncryptionContext={"shop": <domain>,
"attr": <attribute name>})`. The encryption context binds a ciphertext to its shop and attribute, so a value
copied onto another shop's row won't decrypt. Onboarding (`pey_setup.save`) writes the Pey ones the same way.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from functools import cache
from typing import Any

import boto3
from botocore.config import Config
from pydantic import SecretStr

DEFAULT_METHOD_NAME = "Pagar con CoDi (pey)"
MIN_EXPIRATION_SEC = 360  # Pey's /codi/pn minimum

# (ciphertext, encryption context) -> plaintext. Production: KMS. Local runs and tests inject a fake.
Decrypt = Callable[[bytes, dict[str, str]], str]

_AWS_CONFIG = Config(connect_timeout=2, read_timeout=5, retries={"max_attempts": 3, "mode": "standard"})


class ShopNotFound(Exception):
    pass


@cache
def _kms() -> Any:
    return boto3.client("kms", config=_AWS_CONFIG)


def kms_decrypt(blob: bytes, context: dict[str, str]) -> str:
    out = _kms().decrypt(CiphertextBlob=blob, EncryptionContext=context)
    return bytes(out["Plaintext"]).decode("utf-8")


@dataclass(frozen=True)
class Shop:
    shop: str
    shop_key: str
    status: str
    manual_method_name: str
    auto_send: bool
    expiration_sec: int
    display_name: str
    # Secrets stay ciphertext until a caller asks; repr never shows them.
    _blobs: dict[str, bytes] = field(repr=False)
    _decrypt: Decrypt = field(repr=False)
    agent_sales: bool = False  # `agentSalesEnabled`: the shop's UCP endpoint answers only when on
    agent_shipping: str = "0.00"  # `agentShippingFlat`: flat MXN shipping on agent orders (decimal string)
    self_test_passed: bool = False  # `selfTestPassedAt` exists: the $0.01 self-test passed with this key
    agent_open: bool = False  # `agentOpenEnabled`: any agent may complete (tier 0; S21)

    def secret(self, attr: str) -> SecretStr:
        blob = self._blobs.get(attr)
        if blob is None:
            raise ShopNotFound(f"{self.shop} has no {attr}")
        return SecretStr(self._decrypt(blob, {"shop": self.shop, "attr": attr}))


def _bytes(value: Any) -> bytes:
    return bytes(getattr(value, "value", value))  # boto3 `Binary` or plain bytes


def shop_from_item(item: dict[str, Any], decrypt: Decrypt) -> Shop:
    domain = str(item["shop"])
    return Shop(
        shop=domain,
        shop_key=str(item.get("shopKey", "")),
        status=str(item.get("status", "ACTIVE")),
        manual_method_name=str(item.get("manualMethodName") or DEFAULT_METHOD_NAME),
        auto_send=bool(item.get("autoSend", True)),
        expiration_sec=max(MIN_EXPIRATION_SEC, int(item.get("expirationSec", MIN_EXPIRATION_SEC))),
        display_name=str(item.get("name") or domain.split(".", 1)[0]),
        _blobs={k: _bytes(item[k]) for k in ("peyApiKey", "peyWebhookSecret", "accessToken") if k in item},
        _decrypt=decrypt,
        agent_sales=item.get("agentSalesEnabled") is True,
        agent_shipping=str(item.get("agentShippingFlat") or "0.00"),
        self_test_passed="selfTestPassedAt" in item,
        agent_open=item.get("agentOpenEnabled") is True,
    )


class ShopStore:
    def __init__(self, table: Any, decrypt: Decrypt = kms_decrypt) -> None:
        self._table, self._decrypt = table, decrypt

    def get(self, shop: str) -> Shop:
        item = self._table.get_item(Key={"shop": shop}).get("Item")
        if not item:
            raise ShopNotFound(shop)
        return shop_from_item(item, self._decrypt)

    def by_key(self, shop_key: str) -> Shop:
        """Look up by the random `shopKey` in the Pey webhook path (GSI `byShopKey`)."""
        out = self._table.query(
            IndexName="byShopKey",
            KeyConditionExpression="shopKey = :k",
            ExpressionAttributeValues={":k": shop_key},
            Limit=2,
        )
        items = out.get("Items", [])
        if len(items) != 1:
            raise ShopNotFound("unknown shopKey")
        # The GSI projects keys only in some setups; re-read the base row for the secrets.
        return self.get(str(items[0]["shop"]))
