"""Shopify webhook intake: real API Gateway v2 events in, status + DynamoDB/SQS state out (moto)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import boto3
import pytest
from botocore.exceptions import EndpointConnectionError
from moto import mock_aws

from ar2p_checkout import shop_tokens
from ar2p_checkout import shopify_webhooks as wh

BODY = json.dumps({"id": 820982911946154508, "name": "#1001", "currency": "MXN"}, separators=(",", ":"))


@dataclass
class FakeContext:
    function_name: str = "shopify-webhooks"
    memory_limit_in_mb: int = 256
    invoked_function_arn: str = "arn:aws:lambda:us-east-1:000000000000:function:shopify-webhooks"
    aws_request_id: str = "req-1"


@pytest.fixture
def aws(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    for k, v in {
        "AWS_DEFAULT_REGION": "us-east-1",
        "AWS_ACCESS_KEY_ID": "testing",
        "AWS_SECRET_ACCESS_KEY": "testing",
        "SHOPIFY_CLIENT_SECRET_NAME": "/test/ar2p-checkout/shopify-client-secret",
    }.items():
        monkeypatch.setenv(k, v)
    with mock_aws():
        secret = secrets.token_hex(16)
        boto3.client("secretsmanager").create_secret(
            Name="/test/ar2p-checkout/shopify-client-secret", SecretString=secret
        )
        ddb = boto3.client("dynamodb")
        ddb.create_table(
            TableName="Events",
            KeySchema=[{"AttributeName": "eventKey", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "eventKey", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        ddb.create_table(
            TableName="Shops",
            KeySchema=[{"AttributeName": "shop", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "shop", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        monkeypatch.setenv("SHOPS_TABLE_NAME", "Shops")
        sqs = boto3.client("sqs")
        queue_url = sqs.create_queue(QueueName="jobs")["QueueUrl"]
        monkeypatch.setenv("EVENTS_TABLE_NAME", "Events")
        monkeypatch.setenv("JOBS_QUEUE_URL", queue_url)
        for fn in (wh._dynamodb, wh._sqs, wh._client_secret, shop_tokens._ddb):
            fn.cache_clear()
        yield {"secret": secret, "ddb": ddb, "sqs": sqs, "queue_url": queue_url}
        for fn in (wh._dynamodb, wh._sqs, wh._client_secret, shop_tokens._ddb):
            fn.cache_clear()


def sign(body: bytes, secret: str) -> str:
    return base64.b64encode(hmac.new(secret.encode(), body, hashlib.sha256).digest()).decode()


def make_event(
    body: str,
    *,
    hmac_value: str | None,
    topic: str = "orders/create",
    webhook_id: str = "b54557e4-bdd9-4b37-8a5f-bf7d70bcd043",
    b64: bool = False,
    triggered_at: str | None = None,
) -> dict[str, Any]:
    headers = {
        # Mixed case on purpose: HTTP/2 lowercases, but don't rely on it.
        "X-Shopify-Topic": topic,
        "x-shopify-shop-domain": "ar2p-dev.myshopify.com",
        "x-shopify-webhook-id": webhook_id,
        "x-shopify-event-id": "98880550-7158-44d4-b7cd-2c97c8a091b5",
        "x-shopify-api-version": "2026-10",
        "content-type": "application/json",
    }
    if hmac_value is not None:
        headers["X-Shopify-Hmac-Sha256"] = hmac_value
    if triggered_at is not None:
        headers["X-Shopify-Triggered-At"] = triggered_at
    return {
        "version": "2.0",
        "routeKey": "POST /shopify/webhooks",
        "rawPath": "/shopify/webhooks",
        "headers": headers,
        "requestContext": {"http": {"method": "POST", "path": "/shopify/webhooks"}},
        "body": base64.b64encode(body.encode()).decode() if b64 else body,
        "isBase64Encoded": b64,
    }


def call(event: dict[str, Any]) -> dict[str, Any]:
    return wh.handler(event, FakeContext())  # type: ignore[no-any-return]


def queued(aws: dict[str, Any]) -> list[dict[str, Any]]:
    out = aws["sqs"].receive_message(QueueUrl=aws["queue_url"], MaxNumberOfMessages=10)
    return [json.loads(m["Body"]) for m in out.get("Messages", [])]


def test_valid_hmac_dedupes_and_enqueues(aws: dict[str, Any]) -> None:
    resp = call(make_event(BODY, hmac_value=sign(BODY.encode(), aws["secret"])))

    assert resp["statusCode"] == 200
    [msg] = queued(aws)
    assert msg["topic"] == "orders/create"
    assert msg["shop"] == "ar2p-dev.myshopify.com"
    assert msg["webhookId"] == "b54557e4-bdd9-4b37-8a5f-bf7d70bcd043"
    assert msg["payload"] == BODY
    item = aws["ddb"].get_item(
        TableName="Events", Key={"eventKey": {"S": "shopify#b54557e4-bdd9-4b37-8a5f-bf7d70bcd043"}}
    )["Item"]
    assert "ttl" in item
    assert item["state"]["S"] == "DONE"


def test_base64_encoded_body_verifies_against_raw_bytes(aws: dict[str, Any]) -> None:
    body = json.dumps({"note": "Envío a Mérida ñ"}, ensure_ascii=False)
    resp = call(make_event(body, hmac_value=sign(body.encode(), aws["secret"]), b64=True))

    assert resp["statusCode"] == 200
    assert queued(aws)[0]["payload"] == body


@pytest.mark.parametrize(
    ("hmac_for", "body"),
    [
        pytest.param("wrong-secret", BODY, id="wrong-secret"),
        pytest.param("tampered", BODY.replace("1001", "1002"), id="tampered-body"),
        pytest.param(None, BODY, id="missing-header"),
        pytest.param("garbage", BODY, id="not-base64"),
    ],
)
def test_bad_signature_is_401_with_no_side_effects(
    aws: dict[str, Any], hmac_for: str | None, body: str
) -> None:
    value = {
        "wrong-secret": sign(BODY.encode(), secrets.token_hex(16)),
        "tampered": sign(BODY.encode(), aws["secret"]),  # signed the original, delivered the edit
        "garbage": "not-a-signature",
        None: None,
    }[hmac_for]

    resp = call(make_event(body, hmac_value=value))

    assert resp == {"statusCode": 401, "body": ""}
    assert queued(aws) == []
    assert aws["ddb"].scan(TableName="Events")["Count"] == 0


def test_invalid_base64_body_is_401(aws: dict[str, Any]) -> None:
    event = make_event(BODY, hmac_value=sign(BODY.encode(), aws["secret"]))
    event.update(body="%%%not base64%%%", isBase64Encoded=True)

    assert call(event)["statusCode"] == 401


def test_duplicate_delivery_enqueues_once(aws: dict[str, Any]) -> None:
    event = make_event(BODY, hmac_value=sign(BODY.encode(), aws["secret"]))

    first, second = call(event), call(event)

    assert (first["statusCode"], second["statusCode"]) == (200, 200)
    assert len(queued(aws)) == 1


def test_compliance_topic_is_acknowledged_and_queued(aws: dict[str, Any]) -> None:
    body = json.dumps({"shop_id": 1, "shop_domain": "ar2p-dev.myshopify.com"})
    resp = call(make_event(body, hmac_value=sign(body.encode(), aws["secret"]), topic="shop/redact"))

    assert resp["statusCode"] == 200
    assert queued(aws)[0]["topic"] == "shop/redact"


def test_gdpr_redact_queues_identifiers_only(aws: dict[str, Any]) -> None:
    # Payload shape from shopify.dev "Privacy law compliance" (customers/redact).
    body = json.dumps(
        {
            "shop_id": 954889,
            "shop_domain": "ar2p-dev.myshopify.com",
            "customer": {"id": 191167, "email": "john@example.com", "phone": "0000000000"},
            "orders_to_redact": [299938, 280263],
        }
    )
    resp = call(make_event(body, hmac_value=sign(body.encode(), aws["secret"]), topic="customers/redact"))

    assert resp["statusCode"] == 200
    [msg] = queued(aws)
    assert json.loads(msg["payload"]) == {
        "shop_id": 954889,
        "shop_domain": "ar2p-dev.myshopify.com",
        "customer_id": 191167,
        "orders_to_redact": [299938, 280263],
    }
    assert "john@example.com" not in json.dumps(msg)
    assert "0000000000" not in json.dumps(msg)


def test_gdpr_data_request_keeps_request_and_order_ids(aws: dict[str, Any]) -> None:
    body = json.dumps(
        {
            "shop_id": 954889,
            "shop_domain": "ar2p-dev.myshopify.com",
            "orders_requested": [299938],
            "customer": {"id": 191167, "email": "john@example.com", "phone": "0000000000"},
            "data_request": {"id": 9999},
        }
    )
    call(make_event(body, hmac_value=sign(body.encode(), aws["secret"]), topic="customers/data_request"))

    payload = json.loads(queued(aws)[0]["payload"])
    assert payload["orders_requested"] == [299938]
    assert payload["data_request_id"] == 9999
    assert "email" not in json.dumps(payload)


def test_unknown_topic_is_200_and_not_queued(aws: dict[str, Any]) -> None:
    resp = call(make_event(BODY, hmac_value=sign(BODY.encode(), aws["secret"]), topic="products/update"))

    assert resp["statusCode"] == 200
    assert queued(aws) == []


def test_enqueue_failure_returns_500_and_releases_dedupe_so_retry_works(
    aws: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    event = make_event(BODY, hmac_value=sign(BODY.encode(), aws["secret"]))
    monkeypatch.setenv("JOBS_QUEUE_URL", aws["queue_url"] + "-missing")

    assert call(event)["statusCode"] == 500
    assert aws["ddb"].scan(TableName="Events")["Count"] == 0

    monkeypatch.setenv("JOBS_QUEUE_URL", aws["queue_url"])
    assert call(event)["statusCode"] == 200
    assert len(queued(aws)) == 1


def put_lease(aws: dict[str, Any], lease_until: int) -> None:
    """A PENDING record as left by an invocation that claimed the delivery and then died."""
    aws["ddb"].put_item(
        TableName="Events",
        Item={
            "eventKey": {"S": "shopify#b54557e4-bdd9-4b37-8a5f-bf7d70bcd043"},
            "state": {"S": "PENDING"},
            "leaseUntil": {"N": str(lease_until)},
            "ttl": {"N": str(int(time.time()) + 3600)},
        },
    )


def test_network_error_on_send_returns_500_and_retry_is_processed(
    aws: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    event = make_event(BODY, hmac_value=sign(BODY.encode(), aws["secret"]))
    sqs_client = wh._sqs()

    def unreachable(**_: Any) -> None:
        raise EndpointConnectionError(endpoint_url="https://sqs.us-east-1.amazonaws.com")

    with monkeypatch.context() as m:
        m.setattr(sqs_client, "send_message", unreachable)
        assert call(event)["statusCode"] == 500
    assert aws["ddb"].scan(TableName="Events")["Count"] == 0

    assert call(event)["statusCode"] == 200
    assert len(queued(aws)) == 1


def test_crash_after_put_is_reclaimed_after_lease_expiry(aws: dict[str, Any]) -> None:
    put_lease(aws, lease_until=int(time.time()) - 1)

    resp = call(make_event(BODY, hmac_value=sign(BODY.encode(), aws["secret"])))

    assert resp["statusCode"] == 200
    assert len(queued(aws)) == 1
    assert call(make_event(BODY, hmac_value=sign(BODY.encode(), aws["secret"])))["statusCode"] == 200
    assert queued(aws) == []  # now DONE: a further retry is a duplicate


def test_retry_within_lease_is_503_and_not_queued(aws: dict[str, Any]) -> None:
    put_lease(aws, lease_until=int(time.time()) + wh.LEASE_SECONDS)

    resp = call(make_event(BODY, hmac_value=sign(BODY.encode(), aws["secret"])))

    assert resp["statusCode"] == 503
    assert queued(aws) == []


def test_oversized_payload_is_queued_without_body(aws: dict[str, Any]) -> None:
    body = json.dumps({"note": "x" * (wh.MAX_PAYLOAD_BYTES + 1)})
    resp = call(make_event(body, hmac_value=sign(body.encode(), aws["secret"])))

    assert resp["statusCode"] == 200
    [msg] = queued(aws)
    assert msg["payload"] is None
    assert msg["topic"] == "orders/create"


def test_logs_never_contain_body_or_secret(aws: dict[str, Any], caplog: pytest.LogCaptureFixture) -> None:
    call(make_event(BODY, hmac_value=sign(BODY.encode(), aws["secret"])))
    call(make_event(BODY, hmac_value="bad"))

    # Render with the Lambda's own JSON formatter: that's exactly what reaches CloudWatch.
    out = "\n".join(wh.logger.registered_formatter.format(r) for r in caplog.records)
    assert "webhook.queued" in out
    assert "webhook.signature_invalid" in out
    assert "#1001" not in out
    assert aws["secret"] not in out


UNINSTALL_BODY = json.dumps({"id": 1, "myshopify_domain": "ar2p-dev.myshopify.com"})


def seed_shop(aws: dict[str, Any], installed_at: int) -> None:
    aws["ddb"].put_item(
        TableName="Shops",
        Item={
            "shop": {"S": "ar2p-dev.myshopify.com"},
            "status": {"S": "ACTIVE"},
            "shopKey": {"S": "k" * 22},
            "installedAt": {"N": str(installed_at)},
            "accessToken": {"B": b"encrypted-access"},
            "refreshToken": {"B": b"encrypted-refresh"},
            "peyApiKey": {"B": b"encrypted-pey"},
            "peyWebhookSecret": {"B": b"encrypted-whsec"},
            "manualMethodName": {"S": "Pagar con CoDi (pey)"},
        },
    )


def shop_row(aws: dict[str, Any]) -> dict[str, Any] | None:
    item = aws["ddb"].get_item(TableName="Shops", Key={"shop": {"S": "ar2p-dev.myshopify.com"}}).get("Item")
    return dict(item) if item else None


def uninstall_event(aws: dict[str, Any], webhook_id: str, triggered_at: str) -> dict[str, Any]:
    return make_event(
        UNINSTALL_BODY,
        hmac_value=sign(UNINSTALL_BODY.encode(), aws["secret"]),
        topic="app/uninstalled",
        webhook_id=webhook_id,
        triggered_at=triggered_at,
    )


def test_uninstall_twice_wipes_secrets_once_and_stays_uninstalled(aws: dict[str, Any]) -> None:
    seed_shop(aws, installed_at=int(time.time()) - 3600)
    now = datetime.now(UTC).isoformat().replace("+00:00", "Z")

    # Two distinct deliveries (Shopify can send the topic again with a new webhook id).
    first = call(uninstall_event(aws, "uninstall-1", now))
    second = call(uninstall_event(aws, "uninstall-2", now))

    assert first["statusCode"] == second["statusCode"] == 200
    row = shop_row(aws)
    assert row is not None
    assert row["status"]["S"] == "UNINSTALLED"
    assert not {"accessToken", "refreshToken", "peyApiKey", "peyWebhookSecret"} & row.keys()
    # Kept, so a reinstall gets the same Pey webhook URL and settings.
    assert row["shopKey"]["S"] == "k" * 22
    assert row["manualMethodName"]["S"] == "Pagar con CoDi (pey)"
    assert [(m["topic"], m["uninstallApplied"]) for m in queued(aws)] == [
        ("app/uninstalled", True),
        ("app/uninstalled", True),
    ]


def test_late_uninstall_from_previous_install_keeps_reinstall_tokens(aws: dict[str, Any]) -> None:
    seed_shop(aws, installed_at=int(time.time()))
    an_hour_ago = (datetime.now(UTC) - timedelta(hours=1)).isoformat()

    resp = call(uninstall_event(aws, "uninstall-old", an_hour_ago))

    assert resp["statusCode"] == 200
    row = shop_row(aws)
    assert row is not None
    assert row["status"]["S"] == "ACTIVE"
    assert row["accessToken"]["B"] == b"encrypted-access"
    # Still queued, flagged so the worker leaves the reinstall's charges alone.
    assert [m["uninstallApplied"] for m in queued(aws)] == [False]


def test_uninstall_for_unknown_shop_creates_no_row(aws: dict[str, Any]) -> None:
    resp = call(uninstall_event(aws, "uninstall-x", datetime.now(UTC).isoformat()))

    assert resp["statusCode"] == 200
    assert shop_row(aws) is None


def test_uninstall_write_failure_is_500_and_retry_applies(
    aws: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_shop(aws, installed_at=int(time.time()) - 3600)
    now = datetime.now(UTC).isoformat()
    real = shop_tokens._ddb()
    original = real.update_item
    down = True

    def flaky(**kwargs: Any) -> Any:
        if down:
            raise EndpointConnectionError(endpoint_url="https://dynamodb.test")
        return original(**kwargs)

    monkeypatch.setattr(real, "update_item", flaky)
    assert call(uninstall_event(aws, "uninstall-r", now))["statusCode"] == 500
    assert queued(aws) == []

    down = False
    assert call(uninstall_event(aws, "uninstall-r", now))["statusCode"] == 200
    row = shop_row(aws)
    assert row is not None
    assert row["status"]["S"] == "UNINSTALLED"
