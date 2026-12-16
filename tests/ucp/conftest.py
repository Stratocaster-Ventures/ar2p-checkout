"""Fixtures for the UCP business endpoint: moto DynamoDB (Charges, Shops with byShopKey, Checkouts),
the fake Admin API, the fake Pey from the payment tests, a platform ES256 key pair, and a JWS signer.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("ar2p.pey", reason="Q-AR2P-DEP: the `ar2p` library (not on PyPI yet) isn't linked here")

import boto3
import jwt
from cryptography.hazmat.primitives.asymmetric import ec
from jsonschema import Draft202012Validator
from moto import mock_aws
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT202012

from ar2p_checkout import payment
from ar2p_checkout.charges import ChargeRepository
from ar2p_checkout.shops import ShopStore
from ar2p_checkout.ucp.auth import Platform, phone_binding
from ar2p_checkout.ucp.common import Ctx
from ar2p_checkout.ucp.limits import Limiter
from ar2p_checkout.ucp.store import CheckoutStore
from tests.charges.conftest import FAKE_CREDS
from tests.payment.conftest import T0, Clock, FakePey, plain_decrypt
from tests.ucp.fake_shopify import FakeShopify

SHOP = "demo.myshopify.com"
SHOP_KEY = "k" * 22
HANDLER_ID = "codi_push_demo"
PHONE = "0000000000"
MANDATE = "mdt_01JTEST"
PLATFORM_PROFILE = "https://platform.test/.well-known/ucp"
PLATFORM_ISSUER = "https://platform.test"
KID = "ar2p-platform-1"
SPEC = Path(__file__).resolve().parents[2] / "spec" / "vendor"


def make_tables(ddb: Any, prefix: str) -> tuple[str, str, str]:
    charges, shops, checkouts = f"{prefix}-Charges", f"{prefix}-Shops", f"{prefix}-Checkouts"

    def table(name: str, pk: str, gsis: dict[str, tuple[str, ...]]) -> None:
        attrs = {pk, *(a for keys in gsis.values() for a in keys)}
        kw: dict[str, Any] = {}
        if gsis:
            kw["GlobalSecondaryIndexes"] = [
                {
                    "IndexName": n,
                    "KeySchema": [
                        {"AttributeName": a, "KeyType": t}
                        for a, t in zip(ks, ("HASH", "RANGE")[: len(ks)], strict=True)
                    ],
                    "Projection": {"ProjectionType": "ALL"},
                }
                for n, ks in gsis.items()
            ]
        ddb.create_table(
            TableName=name,
            BillingMode="PAY_PER_REQUEST",
            KeySchema=[{"AttributeName": pk, "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": a, "AttributeType": "S"} for a in sorted(attrs)],
            **kw,
        )

    table(charges, "chargeId", {"byOrder": ("orderKey", "createdAt"), "byTxn": ("peyTransactionId",),
                                "byStateDue": ("state", "expiresAt")})  # fmt: skip
    table(shops, "shop", {"byShopKey": ("shopKey",)})
    table(checkouts, "checkoutId", {"byShop": ("shop",)})
    table(f"{prefix}-RateLimits", "key", {})
    return charges, shops, checkouts


def shop_item(**over: Any) -> dict[str, Any]:
    return {
        "shop": SHOP,
        "shopKey": SHOP_KEY,
        "status": "ACTIVE",
        "name": "Demo",
        "autoSend": False,  # the agent path must push even with the checkout path's autoSend off
        "expirationSec": 360,
        "peyApiKey": b"test-key-not-real",
        "peyWebhookSecret": b"whsec_dGVzdC1zZWNyZXQtbm90LXJlYWw=",
        "accessToken": b"test-token-not-real",
        "numRefSeq": 0,
        "agentSalesEnabled": True,
        "agentShippingFlat": "99.00",
    } | over


@dataclass
class Signer:
    key: ec.EllipticCurvePrivateKey = field(default_factory=lambda: ec.generate_private_key(ec.SECP256R1()))
    seq: int = 0

    def public_jwks(self) -> str:
        jwk = jwt.algorithms.ECAlgorithm.to_jwk(self.key.public_key(), as_dict=True)
        return json.dumps({"keys": [jwk | {"kid": KID, "alg": "ES256", "use": "sig"}]})

    def claims(self, checkout_id: str, amount: int, **over: Any) -> dict[str, Any]:
        self.seq += 1
        iat = int(T0.timestamp())
        return {
            "iss": PLATFORM_ISSUER,
            "aud": HANDLER_ID,
            "sub": MANDATE,
            "jti": f"pa_{self.seq}",
            "iat": iat,
            "exp": iat + 600,
            "checkout": {"type": "dev.ucp.shopping.checkout", "id": checkout_id},
            "amount": amount,
            "currency": "MXN",
            "phone_binding": phone_binding(MANDATE, PHONE),
            "mandate_limits": {"per_purchase": 500_000},
            "mandate_expires_at": "2027-02-28T23:59:59-06:00",
        } | over

    def sign(self, claims: dict[str, Any], *, kid: str = KID, key: Any = None) -> str:
        return jwt.encode(claims, key or self.key, algorithm="ES256", headers={"kid": kid})

    def complete_body(self, checkout_id: str, amount: int, phone: str = PHONE, **over: Any) -> dict[str, Any]:
        return {
            "payment": {
                "instruments": [
                    {
                        "id": "pi_1",
                        "handler_id": HANDLER_ID,
                        "type": "codi_phone",
                        "credential": {"type": "codi_phone", "phone_number": phone},
                    }
                ]
            },
            "dev.ar2p.spending_mandate": {
                "authorization": self.sign(self.claims(checkout_id, amount, **over))
            },
        }


def checkout_body(*variants: tuple[str, int], address: bool = True) -> dict[str, Any]:
    body: dict[str, Any] = {
        "line_items": [{"item": {"id": v}, "quantity": q} for v, q in variants],
        "buyer": {"email": "comprador@example.com"},
    }
    if address:
        body["fulfillment"] = {"methods": [{"type": "shipping", "destinations": [{
            "first_name": "Ana", "last_name": "Prueba", "street_address": "Calle Falsa 123",
            "address_locality": "Ciudad de México", "address_region": "CMX", "postal_code": "01000",
            "address_country": "MX",
        }]}]}  # fmt: skip
    return body


@dataclass
class World:
    ctx: Ctx
    shopify: FakeShopify
    pey: FakePey
    clock: Clock
    repo: ChargeRepository
    signer: Signer
    shops_table: Any
    scheduled: list[Any]
    mug: str
    plate: str
    limiter: Limiter
    limits_table: Any


@contextmanager
def make_world() -> Iterator[World]:
    """Fresh tables, fakes and keys; the property tests open one per example."""
    with mock_aws():
        ddb = boto3.resource("dynamodb", **FAKE_CREDS)
        charges, shops, checkouts = make_tables(ddb, "ucp")
        ddb.Table(shops).put_item(Item=shop_item())
        repo = ChargeRepository(charges, shops, dynamodb=ddb)
        shopify, pey, clock, signer = FakeShopify(SHOP), FakePey(), Clock(), Signer()
        mug = shopify.add(101, "Chica", "649.00")
        plate = shopify.add(102, "Plato", "120.50", product_title="Plato de barro")
        scheduled: list[Any] = []
        store = ShopStore(ddb.Table(shops), plain_decrypt)
        deps = payment.Deps(
            repo=repo,
            shops=store,
            pey_for=lambda shop, payer=None: pey,  # type: ignore[arg-type,return-value]
            admin_for=lambda shop: shopify.admin(),
            schedule_expiry=scheduled.append,
            needs_attention=lambda c: None,
            now=clock,
        )
        platform = Platform.from_config(PLATFORM_PROFILE, PLATFORM_ISSUER, signer.public_jwks())
        ctx = Ctx(deps=deps, store=CheckoutStore(ddb.Table(checkouts)), shop=store.get(SHOP),
                  platform=platform, environment="sandbox")  # fmt: skip
        limits_table = ddb.Table("ucp-RateLimits")
        limiter = Limiter(limits_table, b"test-pepper-not-real")
        yield World(ctx, shopify, pey, clock, repo, signer, ddb.Table(shops), scheduled, mug, plate, limiter,
                    limits_table)  # fmt: skip


@pytest.fixture
def world() -> Iterator[World]:
    with make_world() as w:
        yield w


# ---- UCP schema validation (vendored 2026-08-25 + ar2p handler schemas; offline) ----------------------


def _registry() -> Registry:  # type: ignore[type-arg]
    docs = [json.loads(p.read_text()) for p in SPEC.rglob("*.json") if p.name != "SOURCES.json"]
    return Registry().with_resources(
        (d["$id"], Resource.from_contents(d, DRAFT202012)) for d in docs if isinstance(d, dict) and "$id" in d
    )


REGISTRY = _registry()
UCP = "https://ucp.dev/2026-08-25/schemas/"
CODI = "https://ar2p.dev/handlers/codi_push/"


def assert_valid(ref: str, instance: Any) -> None:
    v = Draft202012Validator(
        {"$ref": ref}, registry=REGISTRY, format_checker=Draft202012Validator.FORMAT_CHECKER
    )
    errors = sorted(v.iter_errors(instance), key=lambda e: list(e.path))
    assert not errors, "\n".join(f"{list(e.path)}: {e.message}" for e in errors)


def assert_checkout(body: dict[str, Any]) -> None:
    """Checkout against UCP checkout.json, its handler config and Action against our schemas."""
    assert_valid(UCP + "shopping/checkout.json", body)
    handler = body["ucp"]["payment_handlers"]["dev.ar2p.codi_push"][0]
    assert_valid(CODI + "types/response_config.json", handler["config"])
    for action in body.get("actions", {}).get("dev.ar2p.codi_approval.await_bank_approval", []):
        assert_valid(CODI + "actions/await_bank_approval.json", action["config"])
