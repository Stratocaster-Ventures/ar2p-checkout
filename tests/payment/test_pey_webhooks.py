"""`POST /pey/webhooks/{shopKey}`: signature with the shop's own KMS-encrypted secret, dedupe, enqueue."""

from __future__ import annotations

import base64
import json
import os
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import boto3
import pytest
from moto import mock_aws
from standardwebhooks.webhooks import Webhook

from ar2p_checkout import pey_webhooks, shops
from tests.charges.conftest import FAKE_CREDS
from tests.payment.conftest import SHOP, shop_item

SHOP_KEY = "k" * 22


def _secret() -> str:
    return "whsec_" + base64.b64encode(os.urandom(24)).decode()


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    with mock_aws():
        monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
        for f in (pey_webhooks._shops, pey_webhooks._dedupe, pey_webhooks._sqs, shops._kms):
            f.cache_clear()
        ddb = boto3.resource("dynamodb", **FAKE_CREDS)
        shops_t = ddb.create_table(
            TableName="Shops",
            BillingMode="PAY_PER_REQUEST",
            KeySchema=[{"AttributeName": "shop", "KeyType": "HASH"}],
            AttributeDefinitions=[
                {"AttributeName": "shop", "AttributeType": "S"},
                {"AttributeName": "shopKey", "AttributeType": "S"},
            ],
            GlobalSecondaryIndexes=[
                {
                    "IndexName": "byShopKey",
                    "KeySchema": [{"AttributeName": "shopKey", "KeyType": "HASH"}],
                    "Projection": {"ProjectionType": "KEYS_ONLY"},
                }
            ],
        )
        ddb.create_table(
            TableName="Events",
            BillingMode="PAY_PER_REQUEST",
            KeySchema=[{"AttributeName": "eventKey", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "eventKey", "AttributeType": "S"}],
        )
        kms = boto3.client("kms", **FAKE_CREDS)
        key_id = kms.create_key()["KeyMetadata"]["KeyId"]
        secret = _secret()
        blob = kms.encrypt(
            KeyId=key_id,
            Plaintext=secret.encode(),
            EncryptionContext={"shop": SHOP, "attr": "peyWebhookSecret"},
        )["CiphertextBlob"]
        shops_t.put_item(Item=shop_item(peyWebhookSecret=blob))
        queue_url = boto3.client("sqs", **FAKE_CREDS).create_queue(QueueName="jobs")["QueueUrl"]
        monkeypatch.setenv("SHOPS_TABLE", "Shops")
        monkeypatch.setenv("EVENTS_TABLE_NAME", "Events")
        monkeypatch.setenv("JOBS_QUEUE_URL", queue_url)
        yield {"secret": secret, "queue_url": queue_url, "ddb": ddb, "kms": kms, "key_id": key_id}


def _payload(**over: Any) -> bytes:
    body = {
        "type": "codi.pn.payment_received",
        "amount": 649.00,
        "apiKeyId": "key_1",
        "transactionId": "txn-1",
        "datePaid": 1764612000,
        "metadata": {"trackingKey": "T1", "externalMetadata": {"chargeId": "ch1", "shop": SHOP}},
    } | over
    return json.dumps(body).replace("649.0", "649.00").encode()


def _event(
    secret: str, body: bytes, msg_id: str = "msg_1", key: str = SHOP_KEY, **sign: Any
) -> dict[str, Any]:
    ts = sign.get("ts", datetime.now(UTC))
    sig = Webhook(secret).sign(msg_id, ts, body.decode())
    return {
        "rawPath": f"/pey/webhooks/{key}",
        "pathParameters": {"shopKey": key},
        "headers": {
            "webhook-id": msg_id,
            "webhook-timestamp": str(int(ts.timestamp())),
            "webhook-signature": sig,
        },
        "body": base64.b64encode(body).decode(),
        "isBase64Encoded": True,
        "requestContext": {"http": {"method": "POST"}},
    }


def _call(event: dict[str, Any]) -> int:
    ctx = type("Ctx", (), {"function_name": "f", "memory_limit_in_mb": 128, "invoked_function_arn": "a",
                           "aws_request_id": "r"})()  # fmt: skip
    return int(pey_webhooks.handler(event, ctx)["statusCode"])


def _messages(queue_url: str) -> list[dict[str, Any]]:
    out = boto3.client("sqs", **FAKE_CREDS).receive_message(QueueUrl=queue_url, MaxNumberOfMessages=10)
    return [json.loads(m["Body"]) for m in out.get("Messages", [])]


def test_valid_webhook_is_queued_once_with_centavos(env: dict[str, Any]) -> None:
    body = _payload()
    assert _call(_event(env["secret"], body)) == 200
    assert _call(_event(env["secret"], body)) == 200  # same webhook-id redelivered
    msgs = _messages(env["queue_url"])
    assert msgs == [
        {"type": "PEY_PAID", "shop": SHOP, "webhookId": "msg_1", "transactionId": "txn-1",
         "amountCentavos": 64900, "chargeId": "ch1"}
    ]  # fmt: skip


@pytest.mark.parametrize(
    "tamper",
    ["wrong_secret", "tampered_body", "old_timestamp", "unknown_shop", "no_signature"],
)
def test_bad_requests_get_401_and_queue_nothing(env: dict[str, Any], tamper: str) -> None:
    body = _payload()
    if tamper == "wrong_secret":
        ev = _event(_secret(), body)
    elif tamper == "tampered_body":
        ev = _event(env["secret"], body)
        ev["body"] = base64.b64encode(_payload(amount=1.00)).decode()
    elif tamper == "old_timestamp":
        ev = _event(env["secret"], body, ts=datetime.now(UTC) - timedelta(minutes=10))
    elif tamper == "unknown_shop":
        ev = _event(env["secret"], body, key="x" * 22)
    else:
        ev = _event(env["secret"], body)
        del ev["headers"]["webhook-signature"]
    assert _call(ev) == 401
    assert _messages(env["queue_url"]) == []


def test_secret_of_another_shop_does_not_decrypt(env: dict[str, Any]) -> None:
    """The KMS encryption context binds the ciphertext to its shop: a copied value fails closed."""
    blob = env["kms"].encrypt(
        KeyId=env["key_id"], Plaintext=env["secret"].encode(),
        EncryptionContext={"shop": "other.myshopify.com", "attr": "peyWebhookSecret"},
    )["CiphertextBlob"]  # fmt: skip
    env["ddb"].Table("Shops").put_item(Item=shop_item(peyWebhookSecret=blob))
    with pytest.raises(Exception, match="InvalidCiphertext"):
        _call(_event(env["secret"], _payload()))


def test_other_event_types_are_acked_and_ignored(env: dict[str, Any]) -> None:
    body = _payload(type="codi.qr.payment_received", codiQrId="qr1")
    assert _call(_event(env["secret"], body)) == 200
    assert _messages(env["queue_url"]) == []


def test_odd_amount_is_queued_as_none_so_the_worker_flags_it(env: dict[str, Any]) -> None:
    body = json.dumps(json.loads(_payload()) | {"amount": 0}).encode()
    assert _call(_event(env["secret"], body, msg_id="msg_2")) == 200
    assert _messages(env["queue_url"])[0]["amountCentavos"] is None


def test_self_test_payment_is_acked_and_not_queued(env: dict[str, Any]) -> None:
    """The $0.01 self-test matches no charge: queueing it would only retry into the DLQ."""
    meta = {
        "trackingKey": "T1",
        "externalMetadata": {"chargeId": "selftest_abc", "shop": SHOP, "ref": "selftest"},
    }
    body = json.dumps(json.loads(_payload()) | {"amount": 0.01, "metadata": meta}).encode()
    assert _call(_event(env["secret"], body, msg_id="msg_st")) == 200
    assert _messages(env["queue_url"]) == []
