"""Fixtures for the checkout payment path: moto DynamoDB, a fake Pey, a fake Shopify Admin, a settable clock.

These tests need the `ar2p` library (Pey client, money, phone, webhooks). Without it the package skips locally
(Q-AR2P-DEP, ADR 007; fix with `make ar2p-link`). CI links it; `tests/conftest.py` fails a CI run without it.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

pytest.importorskip("ar2p.pey", reason="Q-AR2P-DEP: the `ar2p` library (not on PyPI yet) isn't linked here")

import boto3
from moto import mock_aws

from ar2p.pey import PushCreated, Transaction
from ar2p_checkout import payment
from ar2p_checkout.charges import Charge, ChargeRepository
from ar2p_checkout.shopify_admin import Order
from ar2p_checkout.shops import ShopStore
from tests.charges.conftest import FAKE_CREDS, create_tables

SHOP = "demo.myshopify.com"
PHONE = "0000000000"
T0 = datetime(2026, 12, 1, 18, 0, tzinfo=UTC)
METHOD = "Pagar con CoDi (pey)"


def plain_decrypt(blob: bytes, context: dict[str, str]) -> str:
    """Stands in for KMS in unit tests: the 'ciphertext' is the plaintext."""
    return blob.decode()


def shop_item(**over: Any) -> dict[str, Any]:
    return {
        "shop": SHOP,
        "shopKey": "k" * 22,
        "status": "ACTIVE",
        "name": "Demo",
        "autoSend": True,
        "expirationSec": 360,
        "peyApiKey": b"test-key-not-real",
        "peyWebhookSecret": b"whsec_dGVzdC1zZWNyZXQtbm90LXJlYWw=",
        "accessToken": b"test-token-not-real",
        "numRefSeq": 0,
    } | over


class Clock:
    def __init__(self, t: datetime = T0) -> None:
        self.t = t

    def __call__(self) -> datetime:
        return self.t

    def advance(self, **kw: float) -> None:
        self.t += timedelta(**kw)


@dataclass
class FakePey:
    """`create_push` raises or returns the next scripted outcome; `get_transaction` reports `status`."""

    outcomes: list[Any] = field(default_factory=list)
    pushes: list[dict[str, Any]] = field(default_factory=list)
    status: str = "PENDING"
    paid_amount: Decimal = Decimal("649.00")
    on_push: Any = None  # called inside create_push (to simulate a crash or a racing webhook)

    def create_push(self, **kw: Any) -> PushCreated:
        self.pushes.append(kw)
        if self.on_push:
            self.on_push()
        out = self.outcomes.pop(0) if self.outcomes else None
        if isinstance(out, Exception):
            raise out
        return out or PushCreated(transactionId=f"txn-{len(self.pushes)}", codiId="codi-1")

    def get_transaction(self, transaction_id: str) -> Transaction:
        return Transaction(id=transaction_id, status=self.status, amount=self.paid_amount)  # type: ignore[arg-type]

    def _guard_amount(self, centavos: int) -> None:  # the real client's stage guards (payment.guard_refuses)
        pass

    def _guard_phone(self, phone: str) -> None:
        pass

    def close(self) -> None:
        pass


@dataclass
class FakeAdmin:
    order_: Order
    mark_calls: int = 0
    fail_mark: int = 0  # how many mark_paid calls raise first

    def order(self, order_id: str) -> Order | None:
        return self.order_

    def mark_paid(self, order_id: str) -> None:
        self.mark_calls += 1
        if self.fail_mark:
            self.fail_mark -= 1
            raise RuntimeError("Admin API down")
        self.order_ = replace(self.order_, financial_status="PAID")


def make_order(**over: Any) -> Order:
    base: dict[str, Any] = {
        "gid": "gid://shopify/Order/1001",
        "name": "#1001",
        "gateways": (METHOD,),
        "financial_status": "PENDING",
        "cancelled": False,
        "outstanding": "649.00",
        "currency": "MXN",
        "phones": (PHONE,),
    }
    return Order(**(base | over))


@dataclass
class World:
    deps: payment.Deps
    pey: FakePey
    admin: FakeAdmin
    clock: Clock
    repo: ChargeRepository
    scheduled: list[Charge]
    attention: list[Charge]

    def charge(self) -> Charge:
        c = self.repo.head(SHOP, "1001")
        assert c is not None
        return c


@pytest.fixture
def world() -> Iterator[World]:
    with mock_aws():
        ddb = boto3.resource("dynamodb", **FAKE_CREDS)
        charges, shops = create_tables(ddb, "pay")
        ddb.Table(shops).put_item(Item=shop_item())
        repo = ChargeRepository(charges, shops, dynamodb=ddb)
        pey, admin, clock = FakePey(), FakeAdmin(make_order()), Clock()
        scheduled: list[Charge] = []
        attention: list[Charge] = []
        deps = payment.Deps(
            repo=repo,
            shops=ShopStore(ddb.Table(shops), plain_decrypt),
            pey_for=lambda shop, payer=None: pey,  # type: ignore[arg-type,return-value]
            admin_for=lambda shop: admin,  # type: ignore[arg-type,return-value]
            schedule_expiry=scheduled.append,
            needs_attention=attention.append,
            now=clock,
        )
        yield World(deps, pey, admin, clock, repo, scheduled, attention)
