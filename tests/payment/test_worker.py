"""SQS worker: routing, per-record failures, the NEEDS_ATTENTION metric and the dev-stage Pey guards."""

from __future__ import annotations

import json
from decimal import Decimal
from typing import Any

import pytest

from ar2p.pey import PeyGuardError, PeyOutcomeUnknown
from ar2p_checkout import worker
from ar2p_checkout.charges import State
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
    monkeypatch.setattr(worker, "_deps", lambda: world.deps)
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
