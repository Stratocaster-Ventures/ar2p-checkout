"""`POST /app/api/pey` and the "Conecta pey" page: onboarding steps 1-2 (merchant-onboarding.md)."""

from __future__ import annotations

import base64
import json
import logging
import secrets
from datetime import timedelta
from typing import Any

import boto3
import httpx
import pytest
import respx

from ar2p_checkout import app_home, pey_setup, shop_tokens
from tests import test_app_home
from tests.test_app_home import (
    SHOP,
    _bad_tokens,
    _install,
    call,
    document,
    event,
    id_token,
    row,
)

PEY = "https://pey.test"
aws = test_app_home.aws  # the fixture, shared


def fake_key() -> str:
    return "test-key-not-real-" + secrets.token_hex(8)


def fake_whsec() -> str:
    return "whsec_" + base64.b64encode(secrets.token_bytes(24)).decode()


def post(token: str, body: Any, *, raw: str | None = None) -> dict[str, Any]:
    evt = event(app_home.PEY_API_PATH, bearer=token)
    evt["requestContext"]["http"]["method"] = "POST"
    evt["routeKey"] = f"POST {app_home.PEY_API_PATH}"
    evt["body"] = raw if raw is not None else json.dumps(body)
    return call(evt)


@pytest.fixture
def installed(aws: dict[str, Any]) -> dict[str, Any]:
    assert _install(aws, expires_in=timedelta(hours=1))
    return aws


def test_saves_both_secrets_encrypted_and_never_returns_them(installed: dict[str, Any]) -> None:
    key, whsec = fake_key(), fake_whsec()
    token = id_token(installed["secret"])

    first = post(token, {"apiKey": f"  {key}\n", "webhookSecret": whsec})
    item_once = row(installed)
    second = post(token, {"apiKey": key, "webhookSecret": whsec})  # saving twice: last write wins

    for resp in (first, second):
        assert resp["statusCode"] == 200
        assert key not in resp["body"] and whsec not in resp["body"]
        assert json.loads(resp["body"]) == {
            "keyStatus": f"Llave guardada: ••••{key[-4:]}. Se verificará con la prueba de $0.01.",
            "secretStatus": "Secreto guardado",
        }
    item = row(installed)
    assert item is not None and item_once is not None
    assert item["peyKeyLast4"] == {"S": key[-4:]} and item["peyKeyVerified"] == {"BOOL": False}
    assert "peyConfiguredAt" in item and item["status"] == {"S": "ACTIVE"}
    # Encrypted under {shop, attr}: the right context decrypts, another attribute or shop doesn't.
    blob = bytes(item["peyApiKey"]["B"])
    assert key.encode() not in blob
    assert shop_tokens.decrypt(SHOP, "peyApiKey", blob) == key
    assert shop_tokens.decrypt(SHOP, "peyWebhookSecret", bytes(item["peyWebhookSecret"]["B"])) == whsec
    invalid = boto3.client("kms").exceptions.InvalidCiphertextException
    with pytest.raises(invalid):
        shop_tokens.decrypt(SHOP, "peyWebhookSecret", blob)
    with pytest.raises(invalid):
        shop_tokens.decrypt("other.myshopify.com", "peyApiKey", blob)
    # The token install fields are untouched.
    assert item["accessToken"] == item_once["accessToken"] and item["shopKey"] == item_once["shopKey"]


def test_secret_alone_keeps_the_saved_key(installed: dict[str, Any]) -> None:
    token, key = id_token(installed["secret"]), fake_key()
    post(token, {"apiKey": key})
    before = row(installed)
    resp = post(token, {"webhookSecret": fake_whsec()})
    assert resp["statusCode"] == 200
    after = row(installed)
    assert before is not None and after is not None
    assert after["peyApiKey"] == before["peyApiKey"] and "peyWebhookSecret" in after


@respx.mock
def test_page_shows_webhook_url_last4_and_saved_secret_only(installed: dict[str, Any]) -> None:
    key, whsec = fake_key(), fake_whsec()
    post(id_token(installed["secret"]), {"apiKey": key, "webhookSecret": whsec})
    shop_key = row(installed)["shopKey"]["S"]  # type: ignore[index]

    body = call(document(id_token(installed["secret"])))["body"]

    assert f"https://abc123.execute-api.us-east-1.amazonaws.com/pey/webhooks/{shop_key}" in body
    assert "portal.pey.mx → Desarrollador → ⚙ en tu llave → URL del Webhook" in body
    assert f"••••{key[-4:]}" in body and "Secreto guardado" in body
    # Both steps done: success badge shown, detail folded behind its tertiary button.
    for step in ("pey-key", "pey-whsec"):
        assert f'id="{step}-done" display="auto"' in body and f'id="{step}-detail" display="none"' in body
    assert key not in body and whsec not in body


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"apiKey": "   ", "webhookSecret": ""},
        {"apiKey": "has a space-in-it"},
        {"apiKey": "short"},
        {"apiKey": "x" * 513},
        {"apiKey": "llave-con-ñ-no-ascii"},
        {"apiKey": 12345678},
        {"webhookSecret": "not-a-whsec-value"},
        {"webhookSecret": "whsec_"},
        {"webhookSecret": "whsec_" + "A" * 69},  # one stray character: can't be base64 (dev, Dec 7)
        {"webhookSecret": "whsec_" + "-_" * 16},  # url-safe alphabet would verify nothing
        {"webhookSecret": "whsec_QUJD"},  # base64, but 3 bytes is no key
        {
            "apiKey": "test-key-not-real-ok",
            "webhookSecret": "secret-without-prefix",
        },  # one bad → nothing saved
        [],
    ],
)
def test_invalid_input_is_400_in_spanish_and_saves_nothing(installed: dict[str, Any], body: Any) -> None:
    before = row(installed)
    resp = post(id_token(installed["secret"]), body)
    assert resp["statusCode"] == 400
    assert json.loads(resp["body"])["message"] in (
        pey_setup.MSG_EMPTY,
        pey_setup.MSG_BAD_KEY,
        pey_setup.MSG_BAD_WHSEC,
    )
    assert row(installed) == before


def test_a_valid_secret_saves_with_or_without_base64_padding(installed: dict[str, Any]) -> None:
    # The verifier (standardwebhooks) accepts unpadded secrets; so must the form (review of PR #15).
    padded = base64.b64encode(secrets.token_bytes(32)).decode()  # 44 chars, ends with "="
    for whsec in ("whsec_" + padded, "whsec_" + padded.rstrip("=")):
        resp = post(id_token(installed["secret"]), {"webhookSecret": whsec})
        assert resp["statusCode"] == 200, (len(whsec), resp["body"])


def test_unparseable_body_is_400(installed: dict[str, Any]) -> None:
    assert post(id_token(installed["secret"]), None, raw="{not json")["statusCode"] == 400


@pytest.mark.parametrize(
    "case",
    [
        "expired",
        "not-yet-valid",
        "wrong-aud",
        "wrong-secret",
        "alg-none",
        "iss-other-shop",
        "dest-not-myshopify",
        "missing-exp",
        "missing-nbf",
    ],
)
def test_bad_id_token_is_401_and_saves_nothing(installed: dict[str, Any], case: str) -> None:
    before = row(installed)
    resp = post(_bad_tokens(installed["secret"])[case], {"apiKey": fake_key()})
    assert resp["statusCode"] == 401
    assert row(installed) == before


def test_shop_param_must_match_the_token(installed: dict[str, Any]) -> None:
    evt = event(
        app_home.PEY_API_PATH, query="shop=other-shop.myshopify.com", bearer=id_token(installed["secret"])
    )
    evt["requestContext"]["http"]["method"] = "POST"
    evt["body"] = json.dumps({"apiKey": fake_key()})
    assert call(evt)["statusCode"] == 401
    assert "peyApiKey" not in row(installed)  # type: ignore[operator]


def test_document_request_cannot_write(installed: dict[str, Any]) -> None:
    """An id_token in the query (a link someone could be sent) is never enough to save."""
    evt = event(app_home.PEY_API_PATH, query=f"shop={SHOP}&id_token={id_token(installed['secret'])}")
    evt["requestContext"]["http"]["method"] = "POST"
    evt["body"] = json.dumps({"apiKey": fake_key()})
    assert call(evt)["statusCode"] == 405
    assert "peyApiKey" not in row(installed)  # type: ignore[operator]
    # An empty Authorization header must not let shopifyapp fall back to the query id_token.
    evt["headers"]["authorization"] = ""
    assert call(evt)["statusCode"] == 405
    assert "peyApiKey" not in row(installed)  # type: ignore[operator]


def test_shop_not_active_is_409(aws: dict[str, Any]) -> None:
    from datetime import UTC, datetime

    assert _install(aws, expires_in=timedelta(hours=1), started_at=datetime.now(UTC) - timedelta(minutes=10))
    assert shop_tokens.mark_uninstalled(SHOP, datetime.now(UTC))
    resp = post(id_token(aws["secret"]), {"apiKey": fake_key()})
    assert resp["statusCode"] == 409
    assert "peyApiKey" not in row(aws)  # type: ignore[operator]


def test_never_installed_shop_gets_no_row(aws: dict[str, Any]) -> None:
    assert post(id_token(aws["secret"]), {"apiKey": fake_key()})["statusCode"] == 409
    assert row(aws) is None


def test_logs_never_contain_the_key_or_secret(
    installed: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    key, whsec = fake_key(), fake_whsec()
    post(id_token(installed["secret"]), {"apiKey": key, "webhookSecret": whsec})
    post(id_token(installed["secret"]), {"apiKey": key + " x"})
    out = "\n".join(app_home.logger.registered_formatter.format(r) for r in caplog.records)
    assert "shop.pey_configured" in out and "shop.pey_setup_refused" in out
    assert key not in out and whsec not in out


# --- live key check: prod only, against a fake Pey base URL (never api.pey.mx) ---


@pytest.fixture(params=[("prod", None), ("dev", "1")], ids=["prod", "dev-peyLive"])
def prod(
    installed: dict[str, Any], monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> dict[str, Any]:
    """A stage that may reach live Pey: prod, or dev with PEY_LIVE=1 (ADR 010). The base URL is fake."""
    pytest.importorskip(
        "ar2p.pey", reason="Q-AR2P-DEP: the `ar2p` library (not on PyPI yet) isn't linked here"
    )
    stage, live = request.param
    monkeypatch.setenv("STAGE", stage)
    if live:
        monkeypatch.setenv("PEY_LIVE", live)
    monkeypatch.setenv("PEY_BASE_URL", PEY)
    return installed


@respx.mock
def test_prod_verifies_the_key_with_pey_before_saving(prod: dict[str, Any]) -> None:
    key = fake_key()
    route = respx.get(f"{PEY}/transaction/api-key").mock(return_value=httpx.Response(200, json={"items": []}))

    resp = post(id_token(prod["secret"]), {"apiKey": key})

    assert resp["statusCode"] == 200
    assert route.call_count == 1
    assert route.calls[0].request.headers["Authorization"] == f"Bearer {key}"
    assert row(prod)["peyKeyVerified"] == {"BOOL": True}  # type: ignore[index]
    assert "Verificada con pey." in json.loads(resp["body"])["keyStatus"]


@pytest.mark.parametrize(("pey_status", "status", "message"), [
    (401, 400, pey_setup.MSG_KEY_REJECTED),
    (403, 400, pey_setup.MSG_KEY_REJECTED),
    (404, 503, pey_setup.MSG_PEY_DOWN),
])  # fmt: skip
@respx.mock
def test_prod_key_pey_refuses_is_not_saved(
    prod: dict[str, Any], pey_status: int, status: int, message: str
) -> None:
    respx.get(f"{PEY}/transaction/api-key").mock(
        return_value=httpx.Response(pey_status, json={"message": "nope", "type": "UNAUTHORIZED"})
    )
    resp = post(id_token(prod["secret"]), {"apiKey": fake_key(), "webhookSecret": fake_whsec()})
    assert resp["statusCode"] == status and json.loads(resp["body"])["message"] == message
    assert "peyApiKey" not in row(prod) and "peyWebhookSecret" not in row(prod)  # type: ignore[operator]


def test_dev_never_calls_pey(installed: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STAGE", "dev")
    monkeypatch.delenv("PEY_LIVE", raising=False)
    with respx.mock(assert_all_mocked=True):  # any HTTP call would fail the test
        assert post(id_token(installed["secret"]), {"apiKey": fake_key()})["statusCode"] == 200
