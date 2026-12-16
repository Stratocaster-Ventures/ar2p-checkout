"""`POST`/`GET /app/api/self-test`: the $0.01 self-test, onboarding step 5 (merchant-onboarding.md, US-05).

moto (DynamoDB, KMS, Secrets Manager) + respx against a Pey double at `https://pey.test`, never api.pey.mx.
The
shop's client is the real `worker.pey_client`, so the stage guards are the ones production runs.
"""

from __future__ import annotations

import json
import logging
import re
import time
from datetime import timedelta
from typing import Any

import httpx
import pytest
import respx

pytest.importorskip("ar2p.pey", reason="Q-AR2P-DEP: the `ar2p` library (not on PyPI yet) isn't linked here")

from ar2p_checkout import app_home, self_test, shops
from tests import test_app_home
from tests.test_app_home import SHOP, _bad_tokens, _install, call, event, id_token, row
from tests.test_pey_setup import fake_key
from tests.test_pey_setup import post as post_pey

PEY = "https://pey.test"
PHONE = "0000000000"
aws = test_app_home.aws  # the fixture, shared
PUSH_OK = httpx.Response(200, json={"transactionId": "txn-1", "codiId": "codi-1"})


def paid(amount: str = "0.01") -> httpx.Response:
    return httpx.Response(200, text=f'{{"id": "txn-1", "status": "PAID", "amount": {amount}}}')


PENDING = httpx.Response(200, json={"id": "txn-1", "status": "PENDING"})


@pytest.fixture
def ready(aws: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """An installed shop with a saved key, on dev behind a Pey double (ADR 011)."""
    monkeypatch.setenv("STAGE", "dev")
    monkeypatch.delenv("PEY_LIVE", raising=False)
    monkeypatch.setenv("PEY_BASE_URL", PEY)
    monkeypatch.setenv("CODI_TEST_PHONE", PHONE)
    for fn in (self_test._table, shops._kms):
        fn.cache_clear()
    assert _install(aws, expires_in=timedelta(hours=1))
    assert post_pey(id_token(aws["secret"]), {"apiKey": fake_key()})["statusCode"] == 200
    return aws


def req(aws: dict[str, Any], method: str, body: Any = None, *, token: str | None = None) -> dict[str, Any]:
    evt = event(app_home.SELF_TEST_PATH, bearer=token or id_token(aws["secret"]))
    evt["requestContext"]["http"]["method"] = method
    evt["routeKey"] = f"{method} {app_home.SELF_TEST_PATH}"
    if body is not None:
        evt["body"] = json.dumps(body)
    resp = call(evt)
    is_json = resp["headers"].get("Content-Type") == "application/json"
    resp["json"] = json.loads(resp["body"]) if is_json else None
    return resp


def start(aws: dict[str, Any], phone: str = PHONE) -> dict[str, Any]:
    return req(aws, "POST", {"phone": phone})


def status(aws: dict[str, Any]) -> dict[str, Any]:
    return req(aws, "GET")


def set_row(aws: dict[str, Any], expr: str, values: dict[str, Any]) -> None:
    aws["ddb"].update_item(
        TableName="Shops", Key={"shop": {"S": SHOP}}, UpdateExpression=expr, ExpressionAttributeValues=values
    )


@respx.mock
def test_start_sends_one_cent_with_the_shops_client_and_stores_no_phone(ready: dict[str, Any]) -> None:
    push = respx.post(f"{PEY}/codi/pn").mock(return_value=PUSH_OK)

    resp = start(ready, "000-000-0000")  # separators are fine

    assert resp["statusCode"] == 200
    assert resp["json"] == {"status": "pending", "message": self_test.MSG_PENDING}
    assert push.call_count == 1
    sent = json.loads(push.calls[0].request.content)
    assert sent["amount"] == 0.01 and sent["phoneNumber"] == PHONE and sent["concept"] == "Prueba AR2P"
    assert sent["expiration"] == 360 and sent["numRef"] == "1"
    assert sent["metadata"]["chargeId"].startswith("selftest_") and sent["metadata"]["ref"] == "selftest"
    item = row(ready)
    assert item is not None
    assert item["selfTestStatus"] == {"S": "PENDING"} and item["selfTestTxnId"] == {"S": "txn-1"}
    assert item["selfTestId"] == {"S": sent["metadata"]["chargeId"]}
    assert item["selfTestStarts"] == {"N": "1"} and item["numRefSeq"] == {"N": "1"}
    assert PHONE not in json.dumps(item, default=str)  # never stored, not even encrypted


@respx.mock
def test_double_click_sends_one_push(ready: dict[str, Any]) -> None:
    push = respx.post(f"{PEY}/codi/pn").mock(return_value=PUSH_OK)
    respx.get(f"{PEY}/transaction/txn-1").mock(return_value=PENDING)

    first, second = start(ready), start(ready)

    assert push.call_count == 1
    assert first["json"] == second["json"] == {"status": "pending", "message": self_test.MSG_PENDING}
    assert row(ready)["selfTestStarts"] == {"N": "1"}  # type: ignore[index]


@respx.mock
def test_racing_claims_let_one_through(ready: dict[str, Any]) -> None:
    """Two starts that both read "no test in flight": only one conditional claim wins."""
    first = self_test._claim(SHOP, int(time.time()))
    second = self_test._claim(SHOP, int(time.time()))
    assert first is not None and second is None


@respx.mock
def test_polling_after_paid_writes_passed_once(ready: dict[str, Any]) -> None:
    respx.post(f"{PEY}/codi/pn").mock(return_value=PUSH_OK)
    poll = respx.get(f"{PEY}/transaction/txn-1").mock(side_effect=[PENDING, paid(), paid()])
    start(ready)

    assert status(ready)["json"]["status"] == "pending"
    passed = status(ready)
    item_once = row(ready)
    again = status(ready)

    assert passed["json"]["status"] == "passed" and passed["json"]["message"].startswith(
        "Cobro de $0.01 MXN recibido en "
    )
    assert passed["json"]["message"].endswith(" s.") and again["json"] == passed["json"]
    assert poll.call_count == 2  # PASSED isn't polled again
    item = row(ready)
    assert item == item_once and item is not None
    assert item["selfTestStatus"] == {"S": "PASSED"} and "selfTestPassedAt" in item
    assert "selfTestSecondsToPaid" in item


@respx.mock
def test_concurrent_pass_writes_once(ready: dict[str, Any]) -> None:
    respx.post(f"{PEY}/codi/pn").mock(return_value=PUSH_OK)
    start(ready)
    item = self_test._get(SHOP)
    assert item is not None
    assert self_test._finish(item, "PASSED", int(time.time())) is True
    assert self_test._finish(item, "PASSED", int(time.time()) + 5) is False  # the racing poll writes nothing


@respx.mock
def test_paid_for_another_amount_is_not_a_pass(ready: dict[str, Any]) -> None:
    respx.post(f"{PEY}/codi/pn").mock(return_value=PUSH_OK)
    respx.get(f"{PEY}/transaction/txn-1").mock(return_value=paid("5.00"))
    start(ready)
    out = status(ready)["json"]
    assert out["status"] == "failed" and "selfTestPassedAt" not in row(ready)  # type: ignore[operator]


@pytest.mark.parametrize(("pey", "message"), [
    (httpx.Response(400, json={"error": {"type": "INVALID_STATE", "message": "CoDi not enabled",
                                         "requestId": "r1"}}), self_test.MSG_INVALID_STATE),
    (httpx.Response(401, json={"error": {"type": "UNAUTHORIZED", "message": "no", "requestId": "r2"}}),
     self_test.MSG_KEY_REJECTED),
    (httpx.Response(400, json={"error": {"type": "VALIDATION_ERROR", "message": "raw pey text",
                                         "requestId": "r3"}}), self_test.MSG_REFUSED),
])  # fmt: skip
@respx.mock
def test_pey_refusal_fails_with_our_spanish_copy(
    ready: dict[str, Any], pey: httpx.Response, message: str
) -> None:
    respx.post(f"{PEY}/codi/pn").mock(return_value=pey)
    resp = start(ready)
    assert resp["statusCode"] == 200 and resp["json"] == {"status": "failed", "message": message}
    assert "CoDi not enabled" not in resp["body"] and "raw pey text" not in resp["body"]
    assert row(ready)["selfTestStatus"] == {"S": "FAILED"}  # type: ignore[index]
    assert "selfTestPassedAt" not in row(ready)  # type: ignore[operator]


@respx.mock
def test_uncertain_push_stays_pending_and_is_never_resent(ready: dict[str, Any]) -> None:
    """ADR 005: Pey may have sent it. No transaction id to poll; the deadline ends it, never a resend."""
    push = respx.post(f"{PEY}/codi/pn").mock(return_value=httpx.Response(500, text="<html>oops</html>"))
    respx.get(f"{PEY}/transaction/api-key").mock(return_value=httpx.Response(200, json={"items": []}))

    assert start(ready)["json"]["status"] == "pending"
    assert start(ready)["json"]["status"] == "pending"
    assert status(ready)["json"]["status"] == "pending"
    assert push.call_count == 1
    assert "selfTestTxnId" not in row(ready)  # type: ignore[operator]

    set_row(ready, "SET selfTestDeadline = :d", {":d": {"N": str(int(time.time()) - 1)}})
    assert status(ready)["json"] == {"status": "expired", "message": self_test.MSG_EXPIRED}
    push.mock(return_value=PUSH_OK)
    assert start(ready)["json"]["status"] == "pending"  # a new test after the deadline
    assert push.call_count == 2


@respx.mock
def test_unpaid_past_the_deadline_expires_after_one_last_poll(ready: dict[str, Any]) -> None:
    respx.post(f"{PEY}/codi/pn").mock(return_value=PUSH_OK)
    poll = respx.get(f"{PEY}/transaction/txn-1").mock(return_value=PENDING)
    start(ready)
    set_row(ready, "SET selfTestDeadline = :d", {":d": {"N": str(int(time.time()) - 1)}})
    assert status(ready)["json"]["status"] == "expired"
    assert status(ready)["json"]["status"] == "expired"
    assert poll.call_count == 1


@pytest.mark.parametrize(
    "failure",
    [httpx.Response(503, json={"error": {"type": "SERVICE_UNAVAILABLE"}}), httpx.ConnectError("down")],
    ids=["503", "transport"],
)
@respx.mock
def test_retryable_poll_failure_keeps_it_pending(ready: dict[str, Any], failure: Any) -> None:
    respx.post(f"{PEY}/codi/pn").mock(return_value=PUSH_OK)
    poll = respx.get(f"{PEY}/transaction/txn-1").mock(side_effect=failure)
    start(ready)
    assert status(ready)["json"]["status"] == "pending"
    set_row(ready, "SET selfTestDeadline = :d", {":d": {"N": str(int(time.time()) - 1)}})
    assert status(ready)["json"]["status"] == "pending"  # Pey may still answer PAID: only Pey decides
    poll.mock(return_value=paid())
    assert status(ready)["json"]["status"] == "passed"


@pytest.mark.parametrize("pey_status", [401, 403, 404])
@respx.mock
def test_permanent_poll_error_waits_for_the_deadline_then_expires(
    ready: dict[str, Any], pey_status: int
) -> None:
    """A revoked or rotated key (or an unknown id) never answers again: past the deadline, end the test."""
    push = respx.post(f"{PEY}/codi/pn").mock(return_value=PUSH_OK)
    respx.get(f"{PEY}/transaction/txn-1").mock(return_value=httpx.Response(pey_status, json={}))
    start(ready)
    assert status(ready)["json"]["status"] == "pending"

    set_row(ready, "SET selfTestDeadline = :d", {":d": {"N": str(int(time.time()) - 1)}})
    assert status(ready)["json"] == {"status": "expired", "message": self_test.MSG_EXPIRED}
    assert row(ready)["selfTestError"] == {"S": "poll_failed"}  # type: ignore[index]
    assert start(ready)["json"]["status"] == "pending" and push.call_count == 2  # a new test can start


@respx.mock
def test_start_never_polls_pey_before_its_push(ready: dict[str, Any]) -> None:
    """Readiness N1: a poll's retries before the push could run the 25 s Lambda out mid-push."""
    push = respx.post(f"{PEY}/codi/pn").mock(return_value=PUSH_OK)
    poll = respx.get(f"{PEY}/transaction/txn-1").mock(side_effect=httpx.ConnectError("slow"))
    start(ready)
    assert start(ready)["json"]["status"] == "pending"  # in flight: no poll, no second push
    set_row(ready, "SET selfTestDeadline = :d", {":d": {"N": str(int(time.time()) - 1)}})
    assert start(ready)["json"]["status"] == "pending"  # stale: claimed over, one new push
    assert poll.call_count == 0 and push.call_count == 2


@respx.mock
def test_status_requires_an_active_shop(ready: dict[str, Any]) -> None:
    ready["ddb"].update_item(
        TableName="Shops", Key={"shop": {"S": SHOP}}, UpdateExpression="SET #s = :u",
        ExpressionAttributeNames={"#s": "status"}, ExpressionAttributeValues={":u": {"S": "UNINSTALLED"}},
    )  # fmt: skip
    resp = status(ready)
    assert resp["statusCode"] == 409 and resp["json"]["message"] == self_test.MSG_NOT_ACTIVE


@respx.mock
def test_sixth_start_of_the_day_is_refused(ready: dict[str, Any]) -> None:
    push = respx.post(f"{PEY}/codi/pn").mock(return_value=PUSH_OK)
    day = self_test._day(int(time.time()))
    set_row(ready, "SET selfTestDay = :d, selfTestStarts = :n, selfTestStatus = :s",
            {":d": {"S": day}, ":n": {"N": "5"}, ":s": {"S": "EXPIRED"}})  # fmt: skip
    resp = start(ready)
    assert resp["statusCode"] == 429 and resp["json"]["message"] == self_test.MSG_CAP
    assert push.call_count == 0
    # Yesterday's count doesn't carry over.
    set_row(ready, "SET selfTestDay = :d", {":d": {"S": "2000-01-01"}})
    assert start(ready)["statusCode"] == 200 and push.call_count == 1
    assert row(ready)["selfTestStarts"] == {"N": "1"}  # type: ignore[index]


@pytest.mark.parametrize("phone", ["", "123", "55-abc", "+1 212 555 0000", None, 5500000000])
@respx.mock
def test_bad_phone_is_400_and_nothing_happens(ready: dict[str, Any], phone: Any) -> None:
    before = row(ready)
    resp = req(ready, "POST", {"phone": phone})
    assert resp["statusCode"] == 400 and resp["json"]["message"] == self_test.MSG_BAD_PHONE
    assert row(ready) == before  # respx.mock: any Pey call would have failed the test


@respx.mock
def test_no_key_is_409(aws: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STAGE", "dev")
    monkeypatch.setenv("PEY_BASE_URL", PEY)
    self_test._table.cache_clear()
    assert _install(aws, expires_in=timedelta(hours=1))
    resp = start(aws)
    assert resp["statusCode"] == 409 and resp["json"]["message"] == self_test.MSG_NO_KEY
    assert "selfTestStatus" not in row(aws)  # type: ignore[operator]


@respx.mock
def test_uninstalled_shop_is_409(ready: dict[str, Any]) -> None:
    ready["ddb"].update_item(
        TableName="Shops", Key={"shop": {"S": SHOP}}, UpdateExpression="SET #s = :u",
        ExpressionAttributeNames={"#s": "status"}, ExpressionAttributeValues={":u": {"S": "UNINSTALLED"}},
    )  # fmt: skip
    resp = start(ready)
    assert resp["statusCode"] == 409 and resp["json"]["message"] == self_test.MSG_NOT_ACTIVE


@respx.mock
def test_dev_without_a_pey_double_or_opt_in_refuses_locally(
    ready: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("PEY_BASE_URL")  # the live URL without PEY_LIVE: the client's guard refuses
    resp = start(ready)
    assert resp["statusCode"] == 409 and resp["json"]["message"] == self_test.MSG_UNAVAILABLE
    assert "selfTestStatus" not in row(ready)  # type: ignore[operator]


@respx.mock
def test_another_phone_is_refused_outside_prod(
    ready: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Outside prod only CODI_TEST_PHONE may be charged (ADR 010/011); the client refuses before sending."""
    push = respx.post(f"{PEY}/codi/pn").mock(return_value=PUSH_OK)
    monkeypatch.setenv("CODI_TEST_PHONE", "0000000001")
    resp = start(ready, PHONE)
    assert resp["json"] == {"status": "failed", "message": self_test.MSG_GUARD}
    assert push.call_count == 0


@respx.mock
def test_prod_sends_the_shops_own_key(ready: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STAGE", "prod")  # PEY_BASE_URL stays the fake: prod sends the real key there
    monkeypatch.delenv("CODI_TEST_PHONE")
    respx.get(f"{PEY}/transaction/api-key").mock(return_value=httpx.Response(200, json={"items": []}))
    key = fake_key()
    assert post_pey(id_token(ready["secret"]), {"apiKey": key})["statusCode"] == 200
    push = respx.post(f"{PEY}/codi/pn").mock(return_value=PUSH_OK)
    assert start(ready)["json"]["status"] == "pending"
    assert push.calls[0].request.headers["Authorization"] == f"Bearer {key}"


@pytest.mark.parametrize("case", list(_bad_tokens("x" * 32)))
def test_bad_id_token_is_401(ready: dict[str, Any], case: str) -> None:
    token = _bad_tokens(ready["secret"])[case]
    assert req(ready, "POST", {"phone": PHONE}, token=token)["statusCode"] == 401
    assert req(ready, "GET", token=token)["statusCode"] == 401


def test_document_request_cannot_start_or_poll(ready: dict[str, Any]) -> None:
    token = id_token(ready["secret"])
    for method in ("GET", "POST"):
        evt = event(app_home.SELF_TEST_PATH, query=f"shop={SHOP}&id_token={token}")
        evt["requestContext"]["http"]["method"] = method
        evt["body"] = json.dumps({"phone": PHONE})
        assert call(evt)["statusCode"] == 405


def test_status_before_any_test(ready: dict[str, Any]) -> None:
    assert status(ready)["json"] == {"status": "none", "message": ""}


SELF_TEST_RESET = ("selfTestPassedAt", "selfTestStatus", "selfTestId", "selfTestTxnId", "selfTestError",
                   "selfTestSecondsToPaid")  # fmt: skip


@respx.mock
def test_a_new_key_resets_the_test_but_not_the_daily_count(ready: dict[str, Any]) -> None:
    respx.post(f"{PEY}/codi/pn").mock(return_value=PUSH_OK)
    respx.get(f"{PEY}/transaction/txn-1").mock(return_value=paid())
    start(ready)
    assert status(ready)["json"]["status"] == "passed"
    post_pey(id_token(ready["secret"]), {"webhookSecret": "whsec_" + "QUJD" * 6})  # secret only: pass kept
    assert "selfTestPassedAt" in row(ready) and status(ready)["json"]["status"] == "passed"  # type: ignore[operator]

    post_pey(id_token(ready["secret"]), {"apiKey": fake_key()})

    item = row(ready)
    assert item is not None and not set(SELF_TEST_RESET) & set(item)
    assert item["selfTestStarts"] == {"N": "1"} and "selfTestDay" in item  # the cap still holds
    assert status(ready)["json"] == {"status": "none", "message": ""}
    page = call(test_app_home.document(id_token(ready["secret"])))["body"]
    assert 'data-status="none"' in page and "recibido en" not in page


@respx.mock
def test_a_test_sent_with_the_old_key_cannot_pass_after_a_key_swap(ready: dict[str, Any]) -> None:
    respx.post(f"{PEY}/codi/pn").mock(return_value=PUSH_OK)
    poll = respx.get(f"{PEY}/transaction/txn-1").mock(return_value=paid())
    start(ready)  # pending, pushed with key A
    post_pey(id_token(ready["secret"]), {"apiKey": fake_key()})  # key B

    assert status(ready)["json"]["status"] == "none"
    assert poll.call_count == 0 and "selfTestPassedAt" not in row(ready)  # type: ignore[operator]


@respx.mock
def test_a_key_swap_during_the_push_is_logged_not_a_500(ready: dict[str, Any]) -> None:
    def swap_key_then_accept(request: httpx.Request) -> httpx.Response:
        post_pey(id_token(ready["secret"]), {"apiKey": fake_key()})  # the merchant saves key B mid-push
        return PUSH_OK

    respx.post(f"{PEY}/codi/pn").mock(side_effect=swap_key_then_accept)
    resp = start(ready)
    assert resp["statusCode"] == 200 and resp["json"] == {"status": "none", "message": ""}
    item = row(ready)
    assert item is not None and "selfTestTxnId" not in item and "selfTestStatus" not in item


@respx.mock
def test_page_shows_the_step_and_the_stored_status(ready: dict[str, Any]) -> None:
    respx.post(f"{PEY}/codi/pn").mock(return_value=PUSH_OK)
    start(ready)
    body = call(test_app_home.document(id_token(ready["secret"])))["body"]
    assert "Prueba de $0.01" in body and "Enviar prueba de $0.01 MXN" in body
    assert 'data-status="pending"' in body and self_test.MSG_PENDING in body
    assert '<s-badge id="st-badge" tone="info">Esperando aprobación</s-badge>' in body
    assert 'id="st-spinner" display="auto"' in body and 'id="st-detail" display="auto"' in body


@respx.mock
def test_page_shows_paid_after_the_test_passes(ready: dict[str, Any]) -> None:
    respx.post(f"{PEY}/codi/pn").mock(return_value=PUSH_OK)
    respx.get(f"{PEY}/transaction/txn-1").mock(return_value=paid())
    start(ready)
    assert status(ready)["json"]["status"] == "passed"

    body = call(test_app_home.document(id_token(ready["secret"])))["body"]

    assert '<s-badge id="st-badge" tone="success">Pagado</s-badge>' in body
    assert 'data-status="passed"' in body
    assert 'id="st-spinner" display="none"' in body and 'id="st-detail" display="none"' in body


@respx.mock
def test_logs_mask_the_phone(ready: dict[str, Any], caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    respx.post(f"{PEY}/codi/pn").mock(return_value=PUSH_OK)
    respx.get(f"{PEY}/transaction/txn-1").mock(return_value=paid())
    start(ready)
    status(ready)
    out = "\n".join(app_home.logger.registered_formatter.format(r) for r in caplog.records)
    assert "shop.self_test_started" in out and "shop.self_test_passed" in out
    assert not re.search(rf"(?<!\d){PHONE}(?!\d)", out) and "00******00" in out


# UI standard: each self-test status → the shared label and tone (docs/features/merchant-onboarding.md).
@pytest.mark.parametrize(
    ("stored", "status", "label", "tone"),
    [
        ({}, "none", "", "auto"),
        ({"selfTestStatus": {"S": "PENDING"}}, "pending", "Esperando aprobación", "info"),
        (
            {"selfTestStatus": {"S": "PASSED"}, "selfTestSecondsToPaid": {"N": "7"}},
            "passed",
            "Pagado",
            "success",
        ),
        ({"selfTestStatus": {"S": "EXPIRED"}}, "expired", "Expiró", "warning"),
        (
            {"selfTestStatus": {"S": "FAILED"}, "selfTestError": {"S": "INVALID_STATE"}},
            "failed",
            "No se pudo cobrar",
            "critical",
        ),
    ],
)
def test_self_test_status_maps_to_the_shared_label_and_tone(
    monkeypatch: pytest.MonkeyPatch, stored: dict[str, Any], status: str, label: str, tone: str
) -> None:
    monkeypatch.setenv("SHOPIFY_CLIENT_ID", "client-id")
    page = app_home.render_page({"shopKey": {"S": "k"}, **stored}, "api.test")

    assert f'data-status="{status}"' in page
    assert f'<s-badge id="st-badge" tone="{tone}">{label}</s-badge>' in page
    assert f'id="st-badge-box" display="{"auto" if label else "none"}"' in page
    assert set(app_home.SELF_TEST_LABELS) == {"pending", "passed", "expired", "failed"}
