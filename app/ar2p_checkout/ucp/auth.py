"""Verify the `dev.ar2p.spending_mandate` purchase authorization (compact JWS, ES256) at UCP complete.

Protocol: `ar2p` docs/features/protocol.md §3.5 and `spec/vendor/ar2p/mandate/purchase_authorization.json`.
The business checks only what it can see: signature (the platform's key, pre-registered in config), issuer,
`aud` = this shop's handler id, the checkout binding, the amount against Shopify's total, MXN, a short life
(`exp - iat <= 600`), the phone binding against the instrument phone, and `amount <= per_purchase`. The jti
is checked per checkout by the caller (a new CoDi request needs a new authorization). Period caps are the
platform's job. Every failure is an `AuthError` with a reason code the platform can show.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import jwt

ALG = "ES256"
MAX_LIFETIME = 600
CLOCK_SKEW = 60
CHECKOUT_BINDING_TYPE = "dev.ucp.shopping.checkout"
_MANDATE_ID = re.compile(r"mdt_[0-9A-Za-z]+")


class AuthError(Exception):
    """The authorization is missing or invalid. `reason` is a stable code (protocol §1.8 `content`)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class Platform:
    """The one AR2P platform this app accepts (P0 allowlist), from config. Public keys only."""

    profile: str  # its UCP profile URL, as sent in `UCP-Agent: profile="…"`
    issuer: str  # `iss` of its purchase authorizations
    keys: dict[str, jwt.PyJWK]  # kid -> ES256 public key

    @classmethod
    def from_config(cls, profile: str, issuer: str, jwks_json: str) -> Platform:
        """Build from env values; raise ValueError on anything but EC P-256 public keys with a kid."""
        keys: dict[str, jwt.PyJWK] = {}
        for jwk in json.loads(jwks_json).get("keys", []):
            if jwk.get("kty") != "EC" or jwk.get("crv") != "P-256" or jwk.get("alg", ALG) != ALG:
                raise ValueError("platform keys must be EC P-256 / ES256")
            if "d" in jwk or not jwk.get("kid"):
                raise ValueError("platform keys must be public and carry a kid")
            keys[jwk["kid"]] = jwt.PyJWK(jwk, algorithm=ALG)
        if not (profile and issuer and keys):
            raise ValueError("platform profile, issuer and at least one key are required")
        return cls(profile=profile, issuer=issuer, keys=keys)


@dataclass(frozen=True)
class Authorization:
    mandate_id: str
    jti: str
    amount: int  # centavos


def phone_binding(mandate_id: str, phone10: str) -> str:
    """protocol §3.2: "sha256:" + hex(SHA-256(mandate.id + ":" + phone10))."""
    return "sha256:" + hashlib.sha256(f"{mandate_id}:{phone10}".encode()).hexdigest()


def _int(claims: dict[str, Any], name: str) -> int:
    v = claims.get(name)
    if type(v) is not int:  # bool is an int subclass; floats never count as money or time here
        raise AuthError("AUTH_CLAIMS_INVALID")
    return v


def verify(
    token: Any,
    platform: Platform,
    *,
    handler_id: str,
    checkout_id: str,
    amount: int,
    phone10: str,
    now: datetime,
) -> Authorization:
    """The verified authorization, or AuthError. `amount` is Shopify's total, never the agent's."""
    if not isinstance(token, str) or not token:
        raise AuthError("AUTH_MISSING")
    try:
        header = jwt.get_unverified_header(token)
    except jwt.InvalidTokenError:
        raise AuthError("AUTH_MALFORMED") from None
    if header.get("alg") != ALG:  # "none", HS256 with the public key as secret, anything else
        raise AuthError("AUTH_BAD_ALGORITHM")
    key = platform.keys.get(str(header.get("kid")))
    if key is None:
        raise AuthError("AUTH_UNKNOWN_KEY")
    try:
        claims: dict[str, Any] = jwt.decode(
            token,
            key=key,
            algorithms=[ALG],
            audience=handler_id,
            issuer=platform.issuer,
            # Time is checked below against the injected clock, with our own skew rule.
            options={
                "verify_exp": False,
                "verify_iat": False,
                "verify_nbf": False,
                "require": ["aud", "iss"],
            },
        )
    except jwt.InvalidAudienceError:
        raise AuthError("AUTH_WRONG_MERCHANT") from None
    except jwt.InvalidIssuerError:
        raise AuthError("AUTH_WRONG_ISSUER") from None
    except jwt.InvalidSignatureError:
        raise AuthError("AUTH_BAD_SIGNATURE") from None
    except jwt.InvalidTokenError:
        raise AuthError("AUTH_MALFORMED") from None

    iat, exp, ts = _int(claims, "iat"), _int(claims, "exp"), int(now.timestamp())
    if exp - iat > MAX_LIFETIME or exp <= iat:
        raise AuthError("AUTH_LIFETIME_TOO_LONG")
    if exp <= ts:
        raise AuthError("AUTH_EXPIRED")
    if iat > ts + CLOCK_SKEW:
        raise AuthError("AUTH_NOT_YET_VALID")
    sub, jti = claims.get("sub"), claims.get("jti")
    if not isinstance(sub, str) or not _MANDATE_ID.fullmatch(sub) or not isinstance(jti, str) or not jti:
        raise AuthError("AUTH_CLAIMS_INVALID")
    if claims.get("checkout") != {"type": CHECKOUT_BINDING_TYPE, "id": checkout_id}:
        raise AuthError("AUTH_WRONG_CHECKOUT")
    if claims.get("currency") != "MXN":
        raise AuthError("AUTH_WRONG_CURRENCY")
    if _int(claims, "amount") != amount:
        raise AuthError("AUTH_WRONG_AMOUNT")
    limits = claims.get("mandate_limits")
    if not isinstance(limits, dict) or amount > _int(limits, "per_purchase"):
        raise AuthError("AUTH_OVER_PER_PURCHASE")
    binding = claims.get("phone_binding")
    if not isinstance(binding, str) or not hmac.compare_digest(
        binding.encode(), phone_binding(sub, phone10).encode()
    ):
        raise AuthError("AUTH_PHONE_MISMATCH")
    return Authorization(mandate_id=sub, jti=jti, amount=amount)
