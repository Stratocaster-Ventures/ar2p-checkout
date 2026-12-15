"""Tier-0 rate limits (S21, ADR 014): fixed-window counters in the `RateLimits` table, one atomic update each.

Item: `key` = `{name}#{hmac(subject)}#{window index}`, `n` (count), `expiresAt` (epoch s, the table's TTL).
Subjects (phone, IP, profile URL, shop, checkout) are keyed by an HMAC with a secret pepper, so a phone or an
IP is never stored raw and a leaked table can't be brute-forced back to numbers. A counter counts attempts,
refused ones included. Any store error raises `LimitUnavailable`: the caller refuses (fail closed).
"""

from __future__ import annotations

import hashlib
import hmac
import os
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError


@dataclass(frozen=True)
class Limit:
    name: str
    limit: int
    # seconds; 0 = one counter for the subject's life (kept 7 days). shortcut: fixed windows let up to 2x the
    # limit through across a boundary; fine for abuse caps.
    window: int


PHONE_10M = Limit("phone10m", 3, 600)
PHONE_DAY = Limit("phoneday", 10, 86_400)
SHOP_HOUR = Limit("shophour", 30, 3_600)
CHECKOUT_TOTAL = Limit("checkout", 3, 0)  # 3 pushes per checkout, ever (the session lives 6 h)
LIFETIME = 7 * 86_400
IP_CREATES = Limit("ipcreate", 20, 600)
PROFILE_HOUR = Limit("profile", 60, 3_600)
# Open payers (ADR 015, demo stack only): storefront pushes to any phone, on top of PHONE_10M.
OPEN_PHONE_DAY = Limit("openphoneday", 5, 86_400)
OPEN_SHOP_DAY = Limit("openshopday", 200, 86_400)


class LimitUnavailable(Exception):
    """The counter store failed: refuse the request rather than send an unmetered push."""


class Limiter:
    def __init__(self, table: Any, pepper: bytes) -> None:
        self._table, self._pepper = table, pepper

    def subject_key(self, subject: str) -> str:
        return hmac.new(self._pepper, subject.encode(), hashlib.sha256).hexdigest()[:32]

    def hit(self, lim: Limit, subject: str, now: datetime) -> bool:
        """Count one attempt. False if the window already holds `limit` attempts (nothing written)."""
        t = int(now.timestamp())
        window = t // lim.window if lim.window else "all"
        expires = (t // lim.window + 2) * lim.window if lim.window else t + LIFETIME
        try:
            self._table.update_item(
                Key={"key": f"{lim.name}#{self.subject_key(subject)}#{window}"},
                UpdateExpression="ADD n :one SET expiresAt = if_not_exists(expiresAt, :exp)",
                ConditionExpression="attribute_not_exists(n) OR n < :limit",
                ExpressionAttributeValues={":one": 1, ":limit": lim.limit, ":exp": expires},
            )
        except ClientError as e:
            if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
                return False
            raise LimitUnavailable(e.response["Error"]["Code"]) from e
        except BotoCoreError as e:
            raise LimitUnavailable(type(e).__name__) from e
        return True


def from_env() -> Limiter | None:
    """The counters from `RATE_LIMITS_TABLE`. The pepper is derived from the app's client secret
    (domain-separated), so counter keys can't be reversed to phones without it. None when unconfigured: the
    caller refuses (fail closed). A Secrets Manager error raises."""
    table = os.environ.get("RATE_LIMITS_TABLE")
    if not table:
        return None
    config = Config(connect_timeout=2, read_timeout=5, retries={"max_attempts": 3, "mode": "standard"})
    secret = boto3.client("secretsmanager", config=config).get_secret_value(
        SecretId=os.environ["SHOPIFY_CLIENT_SECRET_NAME"]
    )["SecretString"]
    pepper = hmac.new(str(secret).encode(), b"ar2p-checkout/rate-limits/v1", hashlib.sha256).digest()
    return Limiter(boto3.resource("dynamodb", config=config).Table(table), pepper)
