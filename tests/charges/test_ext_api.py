"""Thank-you block backend: verified session token → the order's CoDi state, read-only."""

import json
import secrets
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt
import pytest
from shopify_app import ShopifyApp

from ar2p_checkout import ext_api
from ar2p_checkout.charges import Charge, ChargeRepository
from ar2p_checkout.charges.fsm import Event, State
from tests.charges.conftest import SHOP

CLIENT_ID = "test-client-id"
SECRET = secrets.token_hex(16)


class Ctx:
    function_name, memory_limit_in_mb, aws_request_id = "ext", 256, "r1"
    invoked_function_arn = "arn:aws:lambda:us-east-1:000000000000:function:ext"


def token(dest: str = SHOP, secret: str = SECRET) -> str:
    now = int(time.time())
    claims = {"dest": dest, "aud": CLIENT_ID, "exp": now + 60, "nbf": now - 5, "iat": now - 5,
              "jti": str(uuid.uuid4())}  # fmt: skip
    return jwt.encode(claims, secret, algorithm="HS256")


def call(order_id: str | None, bearer: str | None, method: str = "GET") -> dict[str, Any]:
    headers = {"origin": "https://extensions.shopifycdn.com"}
    if bearer:
        headers["authorization"] = f"Bearer {bearer}"
    q = {} if order_id is None else {"order_id": order_id}
    ev = {"rawPath": "/ext/charges", "rawQueryString": "&".join(f"{k}={v}" for k, v in q.items()),
          "queryStringParameters": q, "headers": headers,
          "requestContext": {"http": {"method": method}, "domainName": "api.example.test"}}  # fmt: skip
    return ext_api.handler(ev, Ctx())


@pytest.fixture
def world(moto_repo: ChargeRepository, monkeypatch: pytest.MonkeyPatch) -> ChargeRepository:
    monkeypatch.setattr(ext_api, "_app", lambda: ShopifyApp(client_id=CLIENT_ID, client_secret=SECRET))
    monkeypatch.setattr(ext_api, "_repo", lambda: moto_repo)
    return moto_repo


def make_charge(repo: ChargeRepository, order_id: str, shop: str = SHOP) -> Charge:
    now = datetime.now(UTC)
    return repo.create(
        Charge(charge_id=uuid.uuid4().hex, shop=shop, order_id=order_id, amount_centavos=100, created_at=now)
    )


def test_requested_then_paid_and_never_more_than_state_amount_expiry(world: ChargeRepository) -> None:
    c = make_charge(world, "1042")
    now = datetime.now(UTC)
    exp = now + timedelta(minutes=10)
    world.apply(c.charge_id, Event.PUSH_ACCEPTED, now, pey_transaction_id="tx", codi_id="k", expires_at=exp)
    r = call("gid://shopify/Order/1042", token())
    body = json.loads(r["body"])
    assert r["statusCode"] == 200 and body["status"] == "requested" and body["amountCentavos"] == 100
    assert set(body) == {"status", "amountCentavos", "expiresAt"}  # no phone, no Pey ids
    world.record_payment(c.charge_id, 100, now)
    paid = json.loads(call("gid://shopify/Order/1042", token())["body"])
    assert paid == {"status": "paid", "amountCentavos": 100}


def test_thank_you_order_identity_gid_reads_the_same_charge(world: ChargeRepository) -> None:
    # Live Thank-you pages send gid://shopify/OrderIdentity/<n> (seen on #1019); <n> is the Admin order id.
    c = make_charge(world, "1042")
    now = datetime.now(UTC)
    world.apply(c.charge_id, Event.PUSH_ACCEPTED, now, pey_transaction_id="tx", codi_id="k", expires_at=now)
    world.record_payment(c.charge_id, 100, now)
    body = json.loads(call("gid://shopify/OrderIdentity/1042", token())["body"])
    assert body == {"status": "paid", "amountCentavos": 100}


def test_another_shops_order_is_invisible(world: ChargeRepository) -> None:
    make_charge(world, "7", shop="other.myshopify.com")
    assert json.loads(call("gid://shopify/Order/7", token())["body"]) == {"status": "none"}


@pytest.mark.parametrize("bearer", [None, "not-a-jwt", token(secret="wrong-secret")])
def test_unverified_requests_get_nothing(world: ChargeRepository, bearer: str | None) -> None:
    make_charge(world, "1042")
    r = call("gid://shopify/Order/1042", bearer)
    assert r["statusCode"] in (400, 401) and "amountCentavos" not in (r["body"] or "")


@pytest.mark.parametrize(
    "order_id", [None, "1042", "gid://shopify/Order/abc", "gid://shopify/DraftOrder/1042"]
)
def test_only_order_gids_are_accepted(world: ChargeRepository, order_id: str | None) -> None:
    assert call(order_id, token())["statusCode"] == 400


def test_cors_preflight_is_answered_without_a_token(world: ChargeRepository) -> None:
    r = call(None, None, method="OPTIONS")
    assert r["statusCode"] == 204 and r["headers"].get("Access-Control-Allow-Origin") == "*"


@pytest.mark.parametrize(
    ("order_id", "bearer", "status"),
    [("gid://shopify/Order/1042", "ok", 200), ("1042", "ok", 400), ("gid://shopify/Order/1042", None, 401)],
)
def test_every_answer_is_readable_cross_origin(
    world: ChargeRepository, order_id: str, bearer: str | None, status: int
) -> None:
    # Review of #16: the browser hides any response without this header from the extension's fetch.
    r = call(order_id, token() if bearer else None)
    assert r["statusCode"] == status and r["headers"].get("Access-Control-Allow-Origin") == "*"


@pytest.mark.parametrize("state", list(State))
def test_every_state_has_a_view_and_none_misleads(state: State) -> None:
    v = ext_api.VIEW[state]
    if state in (State.CREATED, State.NEEDS_ATTENTION):  # nothing sent yet / money uncertain
        assert v not in ("requested", "paid", "failed"), state
    if v == "paid":
        assert state in (State.PAID, State.SETTLED)
