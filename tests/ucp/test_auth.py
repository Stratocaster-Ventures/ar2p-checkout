"""Purchase-authorization verification (protocol §3.5): every way a token can be wrong is refused by name."""

from __future__ import annotations

import base64
import json
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from ar2p_checkout.ucp.auth import AuthError, Platform, phone_binding, verify
from tests.payment.conftest import T0
from tests.ucp.conftest import HANDLER_ID, MANDATE, PHONE, PLATFORM_ISSUER, PLATFORM_PROFILE, Signer

CHK = "chk_1"
AMOUNT = 74800


@pytest.fixture
def signer() -> Signer:
    return Signer()


@pytest.fixture
def platform(signer: Signer) -> Platform:
    return Platform.from_config(PLATFORM_PROFILE, PLATFORM_ISSUER, signer.public_jwks())


def check(platform: Platform, token: Any, **over: Any) -> Any:
    kw: dict[str, Any] = {
        "handler_id": HANDLER_ID,
        "checkout_id": CHK,
        "amount": AMOUNT,
        "phone10": PHONE,
        "now": T0,
    } | over
    return verify(token, platform, **kw)


def reason(platform: Platform, token: Any, **over: Any) -> str:
    with pytest.raises(AuthError) as e:
        check(platform, token, **over)
    return e.value.reason


def b64(obj: dict[str, Any]) -> str:
    return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()


def test_valid_authorization_is_accepted(signer: Signer, platform: Platform) -> None:
    auth = check(platform, signer.sign(signer.claims(CHK, AMOUNT)))
    assert (auth.mandate_id, auth.amount) == (MANDATE, AMOUNT)


@pytest.mark.parametrize(
    ("over", "expected"),
    [
        ({"aud": "codi_push_other_shop"}, "AUTH_WRONG_MERCHANT"),
        ({"amount": AMOUNT - 1}, "AUTH_WRONG_AMOUNT"),
        ({"amount": True}, "AUTH_CLAIMS_INVALID"),
        ({"amount": 748.0}, "AUTH_CLAIMS_INVALID"),
        ({"checkout": {"type": "dev.ucp.shopping.checkout", "id": "chk_other"}}, "AUTH_WRONG_CHECKOUT"),
        ({"currency": "USD"}, "AUTH_WRONG_CURRENCY"),
        ({"iss": "https://evil.test"}, "AUTH_WRONG_ISSUER"),
        ({"iat": int(T0.timestamp()) - 100, "exp": int(T0.timestamp())}, "AUTH_EXPIRED"),
        ({"iat": int(T0.timestamp()) - 1000, "exp": int(T0.timestamp()) + 100}, "AUTH_LIFETIME_TOO_LONG"),
        ({"iat": int(T0.timestamp()) + 120, "exp": int(T0.timestamp()) + 600}, "AUTH_NOT_YET_VALID"),
        ({"phone_binding": phone_binding(MANDATE, "0000000009")}, "AUTH_PHONE_MISMATCH"),
        ({"phone_binding": "sha256:ñ"}, "AUTH_PHONE_MISMATCH"),
        ({"mandate_limits": {"per_purchase": AMOUNT - 1}}, "AUTH_OVER_PER_PURCHASE"),
        ({"sub": "not-a-mandate"}, "AUTH_CLAIMS_INVALID"),
        ({"jti": ""}, "AUTH_CLAIMS_INVALID"),
    ],
)
def test_wrong_claims_are_refused(
    signer: Signer, platform: Platform, over: dict[str, Any], expected: str
) -> None:
    assert reason(platform, signer.sign(signer.claims(CHK, AMOUNT) | over)) == expected


def test_expired_at_the_injected_clock(signer: Signer, platform: Platform) -> None:
    token = signer.sign(signer.claims(CHK, AMOUNT))
    from datetime import timedelta

    assert reason(platform, token, now=T0 + timedelta(seconds=600)) == "AUTH_EXPIRED"


def test_signature_by_another_key_is_refused(signer: Signer, platform: Platform) -> None:
    other = ec.generate_private_key(ec.SECP256R1())
    assert reason(platform, signer.sign(signer.claims(CHK, AMOUNT), key=other)) == "AUTH_BAD_SIGNATURE"


def test_tampered_payload_is_refused(signer: Signer, platform: Platform) -> None:
    head, _, sig = signer.sign(signer.claims(CHK, AMOUNT)).split(".")
    forged = b64(signer.claims(CHK, 1))  # same key id, cheaper amount, old signature
    assert reason(platform, f"{head}.{forged}.{sig}") == "AUTH_BAD_SIGNATURE"


def test_alg_none_is_refused(signer: Signer, platform: Platform) -> None:
    token = f"{b64({'alg': 'none', 'kid': 'ar2p-platform-1'})}.{b64(signer.claims(CHK, AMOUNT))}."
    assert reason(platform, token) in ("AUTH_BAD_ALGORITHM", "AUTH_MALFORMED")
    token = f"{b64({'alg': 'none', 'kid': 'ar2p-platform-1'})}.{b64(signer.claims(CHK, AMOUNT))}.c2ln"
    assert reason(platform, token) == "AUTH_BAD_ALGORITHM"


def test_hs256_with_the_public_key_as_secret_is_refused(signer: Signer, platform: Platform) -> None:
    pem = signer.key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    header = {"alg": "HS256", "kid": "ar2p-platform-1", "typ": "JWT"}
    signing_input = f"{b64(header)}.{b64(signer.claims(CHK, AMOUNT))}"
    import hashlib
    import hmac

    sig = base64.urlsafe_b64encode(hmac.new(pem, signing_input.encode(), hashlib.sha256).digest()).rstrip(
        b"="
    )
    assert reason(platform, f"{signing_input}.{sig.decode()}") == "AUTH_BAD_ALGORITHM"


def test_unknown_kid_missing_and_garbage_tokens(signer: Signer, platform: Platform) -> None:
    assert reason(platform, signer.sign(signer.claims(CHK, AMOUNT), kid="other")) == "AUTH_UNKNOWN_KEY"
    assert reason(platform, None) == "AUTH_MISSING"
    assert reason(platform, "") == "AUTH_MISSING"
    assert reason(platform, "a.b") == "AUTH_MALFORMED"


def test_platform_config_rejects_private_or_wrong_keys(signer: Signer) -> None:
    jwk = json.loads(signer.public_jwks())["keys"][0]
    with pytest.raises(ValueError):
        Platform.from_config(PLATFORM_PROFILE, PLATFORM_ISSUER, json.dumps({"keys": [jwk | {"d": "x"}]}))
    with pytest.raises(ValueError):
        Platform.from_config(
            PLATFORM_PROFILE, PLATFORM_ISSUER, json.dumps({"keys": [jwk | {"crv": "P-384"}]})
        )
    with pytest.raises(ValueError):
        Platform.from_config(PLATFORM_PROFILE, PLATFORM_ISSUER, json.dumps({"keys": []}))


def test_phone_binding_matches_the_protocol_formula() -> None:
    import hashlib

    expected = "sha256:" + hashlib.sha256(b"mdt_01JTEST:0000000000").hexdigest()
    assert phone_binding("mdt_01JTEST", "0000000000") == expected
    assert jwt
