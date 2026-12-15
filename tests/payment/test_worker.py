"""SQS worker: routing, per-record failures, the NEEDS_ATTENTION metric and the dev-stage Pey guards."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import boto3
import httpx
import pytest
import respx

from ar2p.pey import PeyGuardError, PeyOutcomeUnknown
from ar2p_checkout import shop_tokens, worker
from ar2p_checkout.charges import State
from ar2p_checkout.shopify_webhooks import _gdpr_identifiers
from ar2p_checkout.shops import shop_from_item
from tests.payment.conftest import METHOD, SHOP, World, plain_decrypt, shop_item


def _record(body: dict[str, Any], mid: str = "m1") -> dict[str, Any]:
    return {"messageId": mid, "body": json.dumps(body)}


def _order_job(**payload: Any) -> dict[str, Any]:
    p = {"id": 1001, "payment_gateway_names": [METHOD]} | payload
    return {"type": "SHOPIFY_WEBHOOK", "topic": "orders/create", "shop": SHOP, "payload": json.dumps(p)}


CTX = type("Ctx", (), {"function_name": "worker", "memory_limit_in_mb": 256, "invoked_function_arn": "a",
                       "aws_request_id": "r"})()  # fmt: skip


@pytest.fixture
def handler_world(world: World, monkeypatch: pytest.MonkeyPatch) -> World:
    # In Lambda the namespace comes from POWERTOOLS_METRICS_NAMESPACE at import; tests import earlier.
    monkeypatch.setattr(worker.metrics.provider, "namespace", "AR2PCheckout/test")
    monkeypatch.setattr(worker.metrics.provider, "service", "worker")
    monkeypatch.setattr(worker, "deps", lambda: world.deps)
    return world


def test_full_path_through_the_handler(handler_world: World) -> None:
    w = handler_world
    assert worker.handler({"Records": [_record(_order_job())]}, CTX) == {"batchItemFailures": []}
    cid = w.charge().charge_id
    paid = {"type": "PEY_PAID", "shop": SHOP, "transactionId": "txn-1", "amountCentavos": 64900}
    paid["chargeId"] = cid
    out = worker.handler({"Records": [_record(paid, "a"), _record(paid, "b")]}, CTX)
    assert out == {"batchItemFailures": []}
    assert w.charge().state is State.SETTLED and w.admin.mark_calls == 1


def test_only_the_failing_record_is_retried(handler_world: World) -> None:
    w = handler_world
    worker.handler({"Records": [_record(_order_job())]}, CTX)
    early = {"type": "EXPIRY_CHECK", "chargeId": w.charge().charge_id}
    out = worker.handler({"Records": [_record(early, "early"), _record({"type": "SWEEP"}, "sweep")]}, CTX)
    assert out == {"batchItemFailures": [{"itemIdentifier": "early"}]}


def test_needs_attention_emits_the_alarm_metric(
    handler_world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    handler_world.deps.needs_attention = worker._needs_attention
    handler_world.pey.outcomes = [PeyOutcomeUnknown(None, "TIMEOUT", "t")]
    worker.handler({"Records": [_record(_order_job())]}, CTX)
    emf = [json.loads(line) for line in capsys.readouterr().out.splitlines() if '"_aws"' in line]
    assert emf and emf[-1]["ChargeNeedsAttention"] == [1.0]
    assert emf[-1]["_aws"]["CloudWatchMetrics"][0]["Namespace"] == "AR2PCheckout/test"
    assert emf[-1]["service"] == "worker"


@pytest.mark.parametrize(
    "job",
    [
        {"type": "SHOPIFY_WEBHOOK", "topic": "orders/cancelled", "shop": SHOP, "payload": "{}"},
        {"type": "SHOPIFY_WEBHOOK", "topic": "orders/create", "shop": SHOP, "payload": None},
        {"type": "NOPE"},
    ],
)
def test_jobs_we_dont_handle_are_dropped_not_retried(handler_world: World, job: dict[str, Any]) -> None:
    assert worker.handler({"Records": [_record(job)]}, CTX) == {"batchItemFailures": []}
    assert handler_world.pey.pushes == []


def test_dev_pey_client_refuses_the_live_api_and_unknown_phones(monkeypatch: pytest.MonkeyPatch) -> None:
    shop = shop_from_item(shop_item(), plain_decrypt)
    monkeypatch.setenv("STAGE", "dev")
    monkeypatch.delenv("PEY_BASE_URL", raising=False)
    with pytest.raises(PeyGuardError):
        worker.pey_client(shop)  # no base URL in dev = the live API = refused
    monkeypatch.setenv("PEY_BASE_URL", "https://pey.test")
    monkeypatch.delenv("CODI_TEST_PHONE", raising=False)
    client = worker.pey_client(shop)
    with pytest.raises(PeyGuardError):  # no CODI_TEST_PHONE: every phone refused
        client.create_push(amount=Decimal("0.01"), phone="0000000000", concept="x",
                           num_ref="1", metadata={"chargeId": "c"})  # fmt: skip


def test_a_pey_double_never_gets_the_shops_real_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """ADR 011: the simulator behind a tunnel gets a fake key, never the merchant's."""
    shop = shop_from_item(shop_item(), plain_decrypt)
    monkeypatch.setenv("STAGE", "dev")
    monkeypatch.setenv("PEY_BASE_URL", "https://sim.example.test")
    client = worker.pey_client(shop)
    assert client._http.headers["Authorization"] == "Bearer sim-key-not-real"
    client.close()
    monkeypatch.delenv("PEY_BASE_URL")
    monkeypatch.setenv("STAGE", "prod")  # prod ignores doubles: the shop's own key, live API
    client = worker.pey_client(shop)
    assert client._http.headers["Authorization"] != "Bearer sim-key-not-real"
    client.close()


def test_a_pey_double_client_takes_demo_amounts_but_only_the_simulator_phone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ADR 011: with a double, a $1 cart goes through; any phone but the placeholder is still refused."""
    shop = shop_from_item(shop_item(), plain_decrypt)
    monkeypatch.setenv("STAGE", "dev")
    monkeypatch.setenv("PEY_BASE_URL", "https://pey.test")
    monkeypatch.setenv("CODI_TEST_PHONE", "0000000001")
    monkeypatch.setenv("PEY_MAX_LIVE_AMOUNT", "1000000")
    client = worker.pey_client(shop)
    with respx.mock(base_url="https://pey.test", assert_all_called=True) as pey:
        pey.post("/codi/pn").respond(200, json={"transactionId": "t1", "codiId": "c1"})
        client.create_push(amount=Decimal("1.00"), phone="0000000001", concept="x", num_ref="1",
                           metadata={"chargeId": "c"})  # fmt: skip
        with pytest.raises(PeyGuardError):
            client.create_push(amount=Decimal("1.00"), phone="0000000002", concept="x", num_ref="1",
                               metadata={"chargeId": "c"})  # fmt: skip
    client.close()


def test_dev_opted_into_live_pey_keeps_the_money_guards(monkeypatch: pytest.MonkeyPatch) -> None:
    """ADR 010: with `-c peyLive=true` a dev client targets live Pey; 0.01 MXN and the phone guard hold."""
    shop = shop_from_item(shop_item(), plain_decrypt)
    monkeypatch.setenv("STAGE", "dev")
    monkeypatch.setenv("PEY_LIVE", "1")
    monkeypatch.setenv("CODI_TEST_PHONE", "0000000000")
    monkeypatch.delenv("PEY_BASE_URL", raising=False)
    client = worker.pey_client(shop)  # live base URL, no guard error
    assert client.base_url == "https://api.pey.mx"
    with respx.mock(assert_all_mocked=True):  # a request reaching the transport would fail differently
        for amount, phone in ((Decimal("0.02"), "0000000000"), (Decimal("0.01"), "0000000001")):
            with pytest.raises(PeyGuardError):
                client.create_push(amount=amount, phone=phone, concept="x", num_ref="1",
                                   metadata={"chargeId": "c"})  # fmt: skip
    client.close()


def test_expiry_schedule_is_created_once_and_never_early(monkeypatch: pytest.MonkeyPatch) -> None:
    import boto3
    from moto import mock_aws

    from ar2p_checkout.charges import Charge
    from tests.payment.conftest import T0

    with mock_aws():
        monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
        monkeypatch.setenv("SCHEDULE_GROUP", "ar2p-checkout-test")
        monkeypatch.setenv("JOBS_QUEUE_ARN", "arn:aws:sqs:us-east-1:123456789012:jobs")
        monkeypatch.setenv("SCHEDULER_ROLE_ARN", "arn:aws:iam::123456789012:role/scheduler")
        client = boto3.client("scheduler")
        client.create_schedule_group(Name="ar2p-checkout-test")
        c = Charge("c1", SHOP, "1001", 64900, created_at=T0, expires_at=T0.replace(microsecond=250_000))
        worker._schedule_expiry(c)
        worker._schedule_expiry(c)  # a redelivery: ConflictException swallowed
        got = client.get_schedule(Name="exp-c1", GroupName="ar2p-checkout-test")
        assert got["ScheduleExpression"] == "at(2026-12-01T18:00:31)"  # 18:00:30.25 rounded up, never early
        assert json.loads(got["Target"]["Input"]) == {"type": "EXPIRY_CHECK", "chargeId": "c1"}


def test_sweep_failures_are_counted_not_retried(
    handler_world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    w = handler_world
    worker.handler({"Records": [_record(_order_job())]}, CTX)
    w.clock.advance(seconds=391)
    w.deps.pey_for = lambda shop, payer=None: (_ for _ in ()).throw(RuntimeError("Pey down"))  # type: ignore[assignment]
    assert worker.handler({"Records": [_record({"type": "SWEEP"})]}, CTX) == {"batchItemFailures": []}
    emf = [json.loads(line) for line in capsys.readouterr().out.splitlines() if '"_aws"' in line]
    assert emf[-1]["SweepFailures"] == [1.0]


TOKEN_URL = f"https://{SHOP}/admin/oauth/access_token"


@respx.mock
def test_job_after_token_expiry_refreshes_and_settles(
    handler_world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stored Admin token expired: the worker refreshes it, stores the rotation and carries on."""
    w = handler_world
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("SHOPS_TABLE_NAME", w.repo._shops.name)
    monkeypatch.setenv("SHOPIFY_CLIENT_ID", "test-client-id")
    monkeypatch.setenv("SHOPIFY_CLIENT_SECRET_NAME", "test-shopify-client-secret")
    boto3.client("secretsmanager").create_secret(Name="test-shopify-client-secret", SecretString="s" * 32)
    monkeypatch.setenv("SECRETS_KEY_ID", boto3.client("kms").create_key()["KeyMetadata"]["Arn"])
    # Uncached clients inside this test's moto mock; the app client is cleared again at the end.
    monkeypatch.setattr(shop_tokens, "_ddb", lambda: boto3.client("dynamodb"))
    monkeypatch.setattr(shop_tokens, "_kms", lambda: boto3.client("kms"))
    shop_tokens.shopify_app.cache_clear()

    past = (datetime.now(UTC) - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    later = (datetime.now(UTC) + timedelta(days=80)).strftime("%Y-%m-%dT%H:%M:%SZ")
    w.repo._shops.update_item(
        Key={"shop": SHOP},
        UpdateExpression="SET accessToken = :at, refreshToken = :rt, tokenExpiresAt = :exp, "
        "refreshTokenExpiresAt = :rexp",
        ExpressionAttributeValues={
            ":at": shop_tokens.encrypt(SHOP, "accessToken", "shpat_expired"),
            ":rt": shop_tokens.encrypt(SHOP, "refreshToken", "shprt_old"),
            ":exp": past,
            ":rexp": later,
        },
    )
    refresh = respx.post(TOKEN_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "access_token": "shpat_new",
                "scope": "read_orders,write_orders",
                "expires_in": 3600,
                "refresh_token": "shprt_new",
                "refresh_token_expires_in": 7776000,
            },
        )
    )
    used: list[str] = []

    def admin_for(shop: Any) -> Any:
        used.append(worker.shopify_token(shop).get_secret_value())
        return w.admin

    w.deps.admin_for = admin_for

    assert worker.handler({"Records": [_record(_order_job())]}, CTX) == {"batchItemFailures": []}
    assert w.charge().state is State.REQUESTED
    paid = {"type": "PEY_PAID", "shop": SHOP, "transactionId": "txn-1", "amountCentavos": 64900}
    assert worker.handler({"Records": [_record(paid | {"chargeId": w.charge().charge_id})]}, CTX) == {
        "batchItemFailures": []
    }

    assert w.charge().state is State.SETTLED and w.admin.mark_calls == 1
    assert used == ["shpat_new", "shpat_new"]  # refreshed once, then the stored rotation is reused
    assert refresh.call_count == 1
    assert json.loads(refresh.calls[0].request.content)["refresh_token"] == "shprt_old"
    row = boto3.client("dynamodb").get_item(TableName=w.repo._shops.name, Key={"shop": {"S": SHOP}})["Item"]
    assert shop_tokens.decrypt(SHOP, "refreshToken", row["refreshToken"]["B"]) == "shprt_new"
    shop_tokens.shopify_app.cache_clear()


def _uninstall(w: World) -> None:
    w.repo._shops.update_item(
        Key={"shop": SHOP},
        UpdateExpression="SET #s = :u REMOVE accessToken, refreshToken, peyApiKey, peyWebhookSecret",
        ExpressionAttributeNames={"#s": "status"},
        ExpressionAttributeValues={":u": "UNINSTALLED"},
    )  # what shop_tokens.mark_uninstalled leaves behind


def test_shop_uninstalled_mid_flight_ends_quietly(handler_world: World) -> None:
    """A REQUESTED and a PAID charge whose shop uninstalls: no Pey/Admin call, no retry, no sweep loop."""
    w = handler_world
    worker.handler({"Records": [_record(_order_job())]}, CTX)
    requested = w.charge()
    assert requested.state is State.REQUESTED
    _uninstall(w)
    w.deps.pey_for = lambda shop, payer=None: pytest.fail("no Pey call without a key")  # type: ignore[assignment]
    w.deps.admin_for = lambda shop: pytest.fail("no Admin call without a token")  # type: ignore[assignment]

    w.clock.advance(seconds=391)
    job = {"type": "EXPIRY_CHECK", "chargeId": requested.charge_id}
    assert worker.handler({"Records": [_record(job), _record({"type": "SWEEP"}, "s")]}, CTX) == {
        "batchItemFailures": []
    }
    expired = w.charge()
    assert expired.state is State.EXPIRED and expired.error == "shop_uninstalled"
    assert [c.charge_id for c in w.attention] == [expired.charge_id]  # a human checks Pey
    assert w.repo.due(State.REQUESTED, w.clock() + timedelta(days=1)) == []  # the sweeper won't see it again
    # A paid charge still waiting to settle when the shop goes: a human, once.
    paid = w.repo.record_payment(expired.charge_id, 64900, w.clock()).charge
    assert paid.state is State.PAID
    w.clock.advance(minutes=3)
    for _ in range(2):  # two sweeps: the first hands it to a human, the second finds nothing
        out = worker.handler({"Records": [_record({"type": "SWEEP"})]}, CTX)
        assert out == {"batchItemFailures": []}
    assert w.charge().state is State.NEEDS_ATTENTION
    # Twice for this charge: once unconfirmed at expiry (the buyer may have paid), once paid but unsettleable.
    assert [c.charge_id for c in w.attention] == [paid.charge_id, paid.charge_id]
    assert w.admin.mark_calls == 0


def test_uninstall_racing_a_token_read_retries_once_then_stops(handler_world: World) -> None:
    """The row said ACTIVE, then the uninstall wiped the token before the refresh: retry, then ignore."""
    w = handler_world

    def gone(shop: Any) -> Any:
        _uninstall(w)
        raise shop_tokens.ShopNotActiveError(shop.shop)

    w.deps.admin_for = gone
    assert worker.handler({"Records": [_record(_order_job())]}, CTX) == {
        "batchItemFailures": [{"itemIdentifier": "m1"}]
    }
    assert worker.handler({"Records": [_record(_order_job())]}, CTX) == {"batchItemFailures": []}
    assert w.repo.head(SHOP, "1001") is None


def test_dead_refresh_token_hands_a_paid_charge_to_a_human(handler_world: World) -> None:
    """invalid_grant: no retry helps until the merchant reopens the app (no DLQ loop); a 5xx is retried."""
    w = handler_world
    worker.handler({"Records": [_record(_order_job())]}, CTX)
    cid = w.charge().charge_id
    paid = {"type": "PEY_PAID", "shop": SHOP, "transactionId": "txn-1", "amountCentavos": 64900}
    paid["chargeId"] = cid

    def flaky(shop: Any) -> Any:
        raise shop_tokens.RefreshFailedError("server_error")

    w.deps.admin_for = flaky
    retried = {"batchItemFailures": [{"itemIdentifier": "m1"}]}
    assert worker.handler({"Records": [_record(paid)]}, CTX) == retried
    assert w.charge().state is State.PAID  # still ours to settle on the retry

    def dead(shop: Any) -> Any:
        raise shop_tokens.ShopNotActiveError("invalid_grant")

    w.deps.admin_for = dead
    assert worker.handler({"Records": [_record(paid)]}, CTX) == {"batchItemFailures": []}
    assert w.charge().state is State.NEEDS_ATTENTION and w.admin.mark_calls == 0
    assert [c.charge_id for c in w.attention] == [cid]


def test_compliance_jobs_reach_gdpr_and_a_data_request_is_alarmed(
    handler_world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    w = handler_world
    ddb = boto3.resource("dynamodb", region_name="us-east-1")
    ddb.create_table(
        TableName="pay-Checkouts", BillingMode="PAY_PER_REQUEST",
        KeySchema=[{"AttributeName": "checkoutId", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": n, "AttributeType": "S"} for n in ("checkoutId", "shop")],
        GlobalSecondaryIndexes=[{"IndexName": "byShop", "Projection": {"ProjectionType": "ALL"},
                                 "KeySchema": [{"AttributeName": "shop", "KeyType": "HASH"}]}],
    )  # fmt: skip
    tables = worker.gdpr.Tables(w.repo._shops, w.repo._charges, ddb.Table("pay-Checkouts"))
    monkeypatch.setattr(worker, "gdpr_tables", lambda: tables)
    worker.handler({"Records": [_record(_order_job())]}, CTX)
    request = {"shop_domain": SHOP, "orders_requested": [1001], "data_request": {"id": 1}}
    jobs = [
        {"type": "SHOPIFY_WEBHOOK", "topic": "customers/redact", "shop": SHOP,
         "payload": json.dumps({"shop_domain": SHOP, "orders_to_redact": [1001]})},
        {"type": "SHOPIFY_WEBHOOK", "topic": "customers/data_request", "shop": SHOP,
         "payload": _gdpr_identifiers(json.dumps(request))},  # what the intake queues
    ]  # fmt: skip
    capsys.readouterr()
    out = worker.handler({"Records": [_record(j, str(i)) for i, j in enumerate(jobs)]}, CTX)
    assert out == {"batchItemFailures": []}
    emf = [json.loads(line) for line in capsys.readouterr().out.splitlines() if '"_aws"' in line]
    assert emf and emf[-1]["GdprNeedsHuman"] == [1.0]  # the data request only; the redact needed no human
    assert w.charge().amount_centavos == 64900  # accounting kept

    shop_redact = {"type": "SHOPIFY_WEBHOOK", "topic": "shop/redact", "shop": SHOP,
                   "payload": json.dumps({"shop_domain": SHOP})}  # fmt: skip
    w.repo._shops.update_item(Key={"shop": SHOP}, UpdateExpression="SET #s = :u",
                              ExpressionAttributeNames={"#s": "status"},
                              ExpressionAttributeValues={":u": "UNINSTALLED"})  # fmt: skip
    assert worker.handler({"Records": [_record(shop_redact)]}, CTX) == {"batchItemFailures": []}
    assert w.repo.head(SHOP, "1001") is None


def test_the_hosted_double_gets_its_stage_token_never_the_shops_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """`ar2p` ADR 010: the hosted double refuses the public fake key, so the worker sends the stage token
    from Secrets Manager; still never the merchant's key."""
    from moto import mock_aws

    shop = shop_from_item(shop_item(), plain_decrypt)
    monkeypatch.setenv("STAGE", "dev")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("PEY_BASE_URL", "https://sim.example.test/store")
    with mock_aws():
        arn = boto3.client("secretsmanager").create_secret(Name="t", SecretString="sim-token-not-real")["ARN"]
        monkeypatch.setenv("PEY_SIM_TOKEN_SECRET_ARN", arn)
        worker._secret_string.cache_clear()
        client = worker.pey_client(shop)
    assert client._http.headers["Authorization"] == "Bearer sim-token-not-real"
    client.close()
    worker._secret_string.cache_clear()
