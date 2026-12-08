"""Compliance webhooks in the worker (readiness S6): real moto tables in, table contents and logs out."""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import boto3
import pytest
from moto import mock_aws

from ar2p_checkout import gdpr
from ar2p_checkout.charges import Charge, ChargeRepository
from ar2p_checkout.shopify_webhooks import _gdpr_identifiers
from tests.charges.conftest import FAKE_CREDS, create_tables

SHOP = "demo.myshopify.com"
OTHER = "other.myshopify.com"
T0 = datetime(2026, 12, 1, 18, 0, tzinfo=UTC)
EMAIL = "buyer@example.com"
PHONE = "0000000000"


@pytest.fixture
def tables(monkeypatch: pytest.MonkeyPatch) -> Iterator[gdpr.Tables]:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "test")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test")
    with mock_aws():
        ddb = boto3.resource("dynamodb", **FAKE_CREDS)
        charges, shops = create_tables(ddb, "gdpr")
        ddb.create_table(
            TableName="gdpr-Checkouts",
            BillingMode="PAY_PER_REQUEST",
            KeySchema=[{"AttributeName": "checkoutId", "KeyType": "HASH"}],
            AttributeDefinitions=[
                {"AttributeName": "checkoutId", "AttributeType": "S"},
                {"AttributeName": "shop", "AttributeType": "S"},
            ],
            GlobalSecondaryIndexes=[
                {
                    "IndexName": "byShop",
                    "KeySchema": [{"AttributeName": "shop", "KeyType": "HASH"}],
                    "Projection": {"ProjectionType": "ALL"},
                }
            ],
        )
        t = gdpr.Tables(ddb.Table(shops), ddb.Table(charges), ddb.Table("gdpr-Checkouts"))
        repo = ChargeRepository(charges, shops, dynamodb=ddb)
        for shop in (SHOP, OTHER):
            t.shops.put_item(Item={"shop": shop, "status": "UNINSTALLED", "shopKey": f"key-{shop}"})
            for order in ("1001", "1002"):
                c = repo.create(Charge(f"c-{shop}-{order}", shop, order, 64900, T0, num_ref=7))
                # Attributes the data model lists as PII-bearing (architecture §7), set outside the FSM.
                t.charges.update_item(
                    Key={"chargeId": c.charge_id},
                    UpdateExpression="SET phoneEnc = :e, phoneMasked = :m, peyTransactionId = :t",
                    ExpressionAttributeValues={":e": b"ciphertext", ":m": "00******00", ":t": f"txn-{order}"},
                )
                t.checkouts.put_item(
                    Item={
                        "checkoutId": f"co-{shop}-{order}",
                        "shop": shop,
                        "orderId": order,
                        "orderName": f"#{order}",
                        "orderUrl": "https://example.com/status/token",
                        "phoneLast4": "XX00",
                        "snapshot": "{}",
                    }
                )
        yield t


def _msg(topic: str, payload: Any, shop: str = SHOP) -> dict[str, Any]:
    # Dicts go through the real intake, so the worker sees exactly what gets queued (not Shopify's raw shape).
    body = payload if payload is None or isinstance(payload, str) else _gdpr_identifiers(json.dumps(payload))
    return {"type": "SHOPIFY_WEBHOOK", "topic": topic, "shop": shop, "webhookId": "wh-1", "payload": body}


def _all(table: Any) -> list[dict[str, Any]]:
    return list(table.scan()["Items"])


def _events(caplog: pytest.LogCaptureFixture, event: str) -> list[logging.LogRecord]:
    return [r for r in caplog.records if getattr(r, "event", None) == event]


def _shop_rows(t: gdpr.Tables, shop: str) -> int:
    rows = [i for i in _all(t.charges) if i.get("shop") == shop or i["chargeId"].startswith(f"order#{shop}#")]
    rows += [i for i in _all(t.checkouts) if i["shop"] == shop]
    rows += [i for i in _all(t.shops) if i["shop"] == shop]
    return len(rows)


# ---- shop/redact ----------------------------------------------------------------------------------------


def test_shop_redact_deletes_every_row_of_that_shop_only(tables: gdpr.Tables) -> None:
    other_before = _shop_rows(tables, OTHER)
    msg = _msg("shop/redact", {"shop_id": 1, "shop_domain": SHOP})

    assert gdpr.handle(tables, msg) is False
    assert _shop_rows(tables, SHOP) == 0
    assert _shop_rows(tables, OTHER) == other_before == 7  # Shops + 2 charges + 2 order heads + 2 checkouts

    snapshot = (_all(tables.shops), _all(tables.charges), _all(tables.checkouts))
    assert gdpr.handle(tables, msg) is False  # runs twice → same result
    assert (_all(tables.shops), _all(tables.charges), _all(tables.checkouts)) == snapshot


def test_shop_redact_of_a_reinstalled_shop_deletes_nothing_and_needs_a_human(tables: gdpr.Tables) -> None:
    tables.shops.update_item(
        Key={"shop": SHOP}, UpdateExpression="SET #s = :a", ExpressionAttributeNames={"#s": "status"},
        ExpressionAttributeValues={":a": "ACTIVE"},
    )  # fmt: skip
    assert gdpr.handle(tables, _msg("shop/redact", {"shop_domain": SHOP})) is True
    assert _shop_rows(tables, SHOP) == 7


def test_shop_redact_trusts_only_the_signed_body_shop(tables: gdpr.Tables) -> None:
    """The HMAC covers the body, not the X-Shopify-Shop-Domain header: a mismatch deletes nothing."""
    assert gdpr.handle(tables, _msg("shop/redact", {"shop_domain": OTHER}, shop=SHOP)) is True
    assert gdpr.handle(tables, _msg("shop/redact", {"shop_id": 1})) is True
    assert _shop_rows(tables, SHOP) == _shop_rows(tables, OTHER) == 7


def test_shop_redact_after_the_shop_row_is_gone_still_cleans_up(tables: gdpr.Tables) -> None:
    """A crash after deleting the Shops row (or a shop that never finished onboarding) is not a reinstall."""
    tables.shops.delete_item(Key={"shop": SHOP})
    assert gdpr.handle(tables, _msg("shop/redact", {"shop_domain": SHOP})) is False
    assert _shop_rows(tables, SHOP) == 0


# ---- customers/redact -----------------------------------------------------------------------------------


def _redact(order_ids: list[Any], shop: str = SHOP) -> dict[str, Any]:
    customer = {"id": 191167, "email": EMAIL, "phone": PHONE}
    payload = {"shop_domain": shop, "customer": customer, "orders_to_redact": order_ids}
    return _msg("customers/redact", payload)


def test_customer_redact_removes_pii_and_keeps_accounting(tables: gdpr.Tables) -> None:
    before = {i["chargeId"]: i for i in _all(tables.charges)}
    assert gdpr.handle(tables, _redact([1001])) is False

    charge = tables.charges.get_item(Key={"chargeId": f"c-{SHOP}-1001"})["Item"]
    assert "phoneEnc" not in charge and "phoneMasked" not in charge
    kept = {k: v for k, v in before[f"c-{SHOP}-1001"].items() if k not in ("phoneEnc", "phoneMasked")}
    assert charge == kept  # amount, state, version, transaction id, numRef, order key: untouched

    checkout = tables.checkouts.get_item(Key={"checkoutId": f"co-{SHOP}-1001"})["Item"]
    assert "phoneLast4" not in checkout and "orderUrl" not in checkout
    assert checkout["orderId"] == "1001" and checkout["orderName"] == "#1001"

    # Other orders of the same shop, and the same order id at another shop: untouched.
    for cid in (f"c-{SHOP}-1002", f"c-{OTHER}-1001"):
        assert tables.charges.get_item(Key={"chargeId": cid})["Item"] == before[cid]
    for co in (f"co-{SHOP}-1002", f"co-{OTHER}-1001"):
        assert "phoneLast4" in tables.checkouts.get_item(Key={"checkoutId": co})["Item"]


def test_customer_redact_twice_is_one_effect_and_creates_nothing(tables: gdpr.Tables) -> None:
    assert gdpr.handle(tables, _redact([1001, 99999])) is False  # 99999: an order we never charged
    snapshot = (_all(tables.charges), _all(tables.checkouts))
    assert gdpr.handle(tables, _redact([1001, 99999])) is False
    assert (_all(tables.charges), _all(tables.checkouts)) == snapshot


def test_customer_redact_after_shop_redact_is_a_no_op(tables: gdpr.Tables) -> None:
    gdpr.handle(tables, _msg("shop/redact", {"shop_domain": SHOP}))
    assert gdpr.handle(tables, _redact([1001])) is False
    assert _shop_rows(tables, SHOP) == 0  # no empty item recreated by an UpdateItem


# ---- customers/data_request -----------------------------------------------------------------------------


def test_data_request_logs_ids_only_and_needs_a_human(
    tables: gdpr.Tables, caplog: pytest.LogCaptureFixture
) -> None:
    before = (_all(tables.charges), _all(tables.checkouts))
    payload = {
        "shop_domain": SHOP,
        "customer": {"id": 191167, "email": EMAIL, "phone": PHONE},
        "orders_requested": [1001, 1002],
        "data_request": {"id": 9999},
    }
    assert gdpr.handle(tables, _msg("customers/data_request", payload)) is True
    (entry,) = _events(caplog, "gdpr.data_request")
    assert entry.levelname == "ERROR"
    assert vars(entry)["shop"] == SHOP and vars(entry)["dataRequestId"] == 9999
    assert vars(entry)["orderIds"] == ["1001", "1002"]
    logged = str([vars(r) for r in caplog.records])
    assert EMAIL not in logged and PHONE not in logged
    assert (_all(tables.charges), _all(tables.checkouts)) == before  # nothing changed or sent


# ---- malformed ------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "msg",
    [
        _msg("customers/redact", None),  # intake dropped a non-JSON or oversized body
        _msg("customers/redact", "not json"),
        _msg("customers/redact", {"shop_domain": SHOP, "orders_to_redact": "1001"}),
        _msg("customers/redact", {"shop_domain": SHOP, "orders_to_redact": [True]}),
        _msg("customers/redact", {"shop_domain": SHOP, "orders_to_redact": ["1001; drop"]}),
        _msg("customers/data_request", {"shop_domain": SHOP, "orders_requested": None}),
        _msg("shop/redact", ["not", "an", "object"]),
    ],
)
def test_malformed_payload_is_logged_and_dropped_not_retried(
    tables: gdpr.Tables, msg: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    before = (_all(tables.shops), _all(tables.charges), _all(tables.checkouts))
    assert gdpr.handle(tables, msg) is True  # no exception: a retry can't fix the body
    assert (_all(tables.shops), _all(tables.charges), _all(tables.checkouts)) == before
    assert _events(caplog, "gdpr.unreadable")
