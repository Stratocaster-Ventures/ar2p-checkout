"""App home: API Gateway v2 events in; status, headers, Shops row (moto) and token calls (respx) out."""

from __future__ import annotations

import json
import logging
import secrets
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import boto3
import httpx
import jwt
import pytest
import respx
from moto import mock_aws
from shopify_app import ShopifyApp

from ar2p_checkout import app_home, shop_tokens

SHOP = "ar2p-dev.myshopify.com"
CLIENT_ID = "test-client-id"
TOKEN_URL = f"https://{SHOP}/admin/oauth/access_token"


@dataclass
class FakeContext:
    function_name: str = "app-home"
    memory_limit_in_mb: int = 256
    invoked_function_arn: str = "arn:aws:lambda:us-east-1:000000000000:function:app-home"
    aws_request_id: str = "req-1"


@pytest.fixture
def aws(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    for k, v in {
        "AWS_DEFAULT_REGION": "us-east-1",
        "AWS_ACCESS_KEY_ID": "testing",
        "AWS_SECRET_ACCESS_KEY": "testing",
        "SHOPIFY_CLIENT_SECRET_NAME": "/test/ar2p-checkout/shopify-client-secret",
        "SHOPIFY_CLIENT_ID": CLIENT_ID,
        "SHOPS_TABLE_NAME": "Shops",
    }.items():
        monkeypatch.setenv(k, v)
    with mock_aws():
        secret = secrets.token_hex(16)
        boto3.client("secretsmanager").create_secret(
            Name="/test/ar2p-checkout/shopify-client-secret", SecretString=secret
        )
        ddb = boto3.client("dynamodb")
        ddb.create_table(
            TableName="Shops",
            KeySchema=[{"AttributeName": "shop", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "shop", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        monkeypatch.setenv("SECRETS_KEY_ID", boto3.client("kms").create_key()["KeyMetadata"]["Arn"])
        caches = (app_home._app, shop_tokens._ddb, shop_tokens._kms)
        for fn in caches:
            fn.cache_clear()
        yield {"secret": secret, "ddb": ddb}
        for fn in caches:
            fn.cache_clear()


def id_token(secret: str, **overrides: Any) -> str:
    now = int(time.time())
    claims: dict[str, Any] = {
        "iss": f"https://{SHOP}/admin",
        "dest": f"https://{SHOP}",
        "aud": CLIENT_ID,
        "sub": "42",
        "exp": now + 60,
        "nbf": now - 5,
        "iat": now - 5,
        "jti": str(uuid.uuid4()),
        "sid": secrets.token_hex(8),
    }
    claims.update(overrides)
    return jwt.encode({k: v for k, v in claims.items() if v is not None}, secret, algorithm="HS256")


def event(path: str = "/app", *, query: str = "", bearer: str | None = None) -> dict[str, Any]:
    headers = {"accept": "text/html"}
    if bearer is not None:
        headers["Authorization"] = f"Bearer {bearer}"
    return {
        "version": "2.0",
        "routeKey": f"GET {path}",
        "rawPath": path,
        "rawQueryString": query,
        "headers": headers,
        "requestContext": {
            "domainName": "abc123.execute-api.us-east-1.amazonaws.com",
            "http": {"method": "GET", "path": path},
        },
        "isBase64Encoded": False,
    }


def document(token: str, shop: str = SHOP) -> dict[str, Any]:
    return event(query=f"embedded=1&host=YWRtaW4&shop={shop}&id_token={token}")


def call(evt: dict[str, Any]) -> dict[str, Any]:
    return app_home.handler(evt, FakeContext())  # type: ignore[no-any-return]


def token_response(access: str = "shpat_test_access", refresh: str = "shprt_test_refresh") -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "access_token": access,
            "scope": "read_orders,write_orders",
            "expires_in": 3600,
            "refresh_token": refresh,
            "refresh_token_expires_in": 7776000,
        },
    )


def row(aws: dict[str, Any]) -> dict[str, Any] | None:
    item = aws["ddb"].get_item(TableName="Shops", Key={"shop": {"S": SHOP}}).get("Item")
    return dict(item) if item else None


@respx.mock
def test_first_load_exchanges_and_stores_encrypted_expiring_token(aws: dict[str, Any]) -> None:
    route = respx.post(TOKEN_URL).mock(return_value=token_response())

    resp = call(document(id_token(aws["secret"])))

    assert resp["statusCode"] == 200
    assert route.call_count == 1
    sent = json.loads(route.calls[0].request.content)
    assert sent["grant_type"] == "urn:ietf:params:oauth:grant-type:token-exchange"
    assert sent["requested_token_type"] == "urn:shopify:params:oauth:token-type:offline-access-token"
    assert sent["expiring"] == 1
    item = row(aws)
    assert item is not None
    assert item["status"]["S"] == "ACTIVE"
    assert len(item["shopKey"]["S"]) == 22
    assert item["clientId"]["S"] == CLIENT_ID
    assert "tokenExpiresAt" in item and "refreshTokenExpiresAt" in item
    # Ciphertext at rest, bound to this shop and field.
    assert b"shpat_test_access" not in item["accessToken"]["B"]
    assert shop_tokens.decrypt(SHOP, "accessToken", item["accessToken"]["B"]) == "shpat_test_access"
    assert shop_tokens.decrypt(SHOP, "refreshToken", item["refreshToken"]["B"]) == "shprt_test_refresh"
    with pytest.raises(boto3.client("kms").exceptions.InvalidCiphertextException):
        shop_tokens.decrypt("other.myshopify.com", "accessToken", item["accessToken"]["B"])


@respx.mock
def test_page_shell_and_csp(aws: dict[str, Any]) -> None:
    respx.post(TOKEN_URL).mock(return_value=token_response())

    resp = call(document(id_token(aws["secret"])))

    headers = resp["headers"]
    assert headers["Content-Security-Policy"] == (
        f"frame-ancestors https://{SHOP} https://admin.shopify.com;"
    )
    assert headers["Content-Type"] == "text/html; charset=utf-8"
    assert headers["Cache-Control"] == "no-store"
    body = resp["body"]
    assert f'<meta name="shopify-api-key" content="{CLIENT_ID}">' in body
    assert '<script src="https://cdn.shopify.com/shopifycloud/app-bridge.js"></script>' in body
    assert '<script src="https://cdn.shopify.com/shopifycloud/polaris-1.js"></script>' in body
    assert "Conecta pey" not in body and "Paso" not in body
    headings = (
        "1 · Conecta tu llave",
        "2 · Webhook",
        "3 · Prueba de $0.01",
        "4 · Hazte visible para agentes",
    )
    for heading in headings:
        assert f'<s-section heading="{heading}">' in body
    # Nothing saved yet: no success badge, every step's detail open, no self-test badge.
    assert "Aún no has guardado tu llave." in body
    for step in ("pey-key", "pey-whsec"):
        assert f'id="{step}-done" display="none"' in body and f'id="{step}-detail" display="auto"' in body
    assert 'id="st-badge-box" display="none"' in body and 'id="st-detail" display="auto"' in body
    assert body.count('variant="primary"') == 4  # one primary action per step
    assert '<s-button id="pey-copy" icon="clipboard"' in body and "navigator.clipboard.writeText" in body
    assert "polaris-1.js" in headers["Link"]


@respx.mock
def test_csp_names_the_token_shop_not_another(aws: dict[str, Any]) -> None:
    other = "other-shop.myshopify.com"
    respx.post(f"https://{other}/admin/oauth/access_token").mock(return_value=token_response())

    token = id_token(aws["secret"], iss=f"https://{other}/admin", dest=f"https://{other}")
    resp = call(document(token, shop=other))

    assert (
        resp["headers"]["Content-Security-Policy"]
        == f"frame-ancestors https://{other} https://admin.shopify.com;"
    )


@respx.mock
def test_reload_with_fresh_token_skips_exchange(aws: dict[str, Any]) -> None:
    route = respx.post(TOKEN_URL).mock(return_value=token_response())

    call(document(id_token(aws["secret"])))
    resp = call(document(id_token(aws["secret"])))

    assert resp["statusCode"] == 200
    assert route.call_count == 1


@respx.mock
def test_exchange_retry_is_safe(aws: dict[str, Any]) -> None:
    """A failed exchange stores nothing; a retry stores one row; a re-exchange keeps shopKey and createdAt."""
    route = respx.post(TOKEN_URL).mock(
        side_effect=[
            httpx.Response(500, json={"error": "server_error"}),
            token_response("shpat_first"),
            token_response("shpat_second"),
        ]
    )

    assert call(document(id_token(aws["secret"])))["statusCode"] == 500
    assert row(aws) is None

    assert call(document(id_token(aws["secret"])))["statusCode"] == 200
    first = row(aws)
    assert first is not None

    # Token close to expiry → the next load exchanges again (same as a concurrent second load).
    soon = (datetime.now(UTC) + timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    aws["ddb"].update_item(
        TableName="Shops",
        Key={"shop": {"S": SHOP}},
        UpdateExpression="SET tokenExpiresAt = :s",
        ExpressionAttributeValues={":s": {"S": soon}},
    )
    assert call(document(id_token(aws["secret"])))["statusCode"] == 200

    second = row(aws)
    assert second is not None
    assert route.call_count == 3
    assert second["shopKey"] == first["shopKey"]
    assert second["createdAt"] == first["createdAt"]
    assert shop_tokens.decrypt(SHOP, "accessToken", second["accessToken"]["B"]) == "shpat_second"
    assert aws["ddb"].scan(TableName="Shops")["Count"] == 1


@respx.mock
def test_reinstall_after_uninstall_reactivates_with_same_shop_key(aws: dict[str, Any]) -> None:
    respx.post(TOKEN_URL).mock(return_value=token_response())
    call(document(id_token(aws["secret"])))
    key = row(aws)["shopKey"]  # type: ignore[index]
    assert shop_tokens.mark_uninstalled(SHOP, datetime.now(UTC) - timedelta(seconds=10))

    resp = call(document(id_token(aws["secret"])))

    item = row(aws)
    assert resp["statusCode"] == 200
    assert item is not None
    assert item["status"]["S"] == "ACTIVE"
    assert item["shopKey"] == key


@respx.mock
def test_rejected_id_token_from_exchange_bounces_to_patch_page(aws: dict[str, Any]) -> None:
    respx.post(TOKEN_URL).mock(return_value=httpx.Response(400, json={"error": "invalid_subject_token"}))

    resp = call(document(id_token(aws["secret"])))

    assert resp["statusCode"] == 302
    assert resp["headers"]["Location"].startswith(
        "https://abc123.execute-api.us-east-1.amazonaws.com/auth/patch-id-token?"
    )
    assert row(aws) is None


def _bad_tokens(secret: str) -> dict[str, str]:
    now = int(time.time())
    return {
        "expired": id_token(secret, exp=now - 60, nbf=now - 120, iat=now - 120),
        "not-yet-valid": id_token(secret, nbf=now + 60),
        "wrong-aud": id_token(secret, aud="someone-else"),
        "wrong-secret": id_token("not-the-client-secret-but-32-bytes-long"),
        "alg-none": jwt.encode(
            jwt.decode(id_token(secret), options={"verify_signature": False}), None, algorithm="none"
        ),
        "iss-other-shop": id_token(secret, iss="https://evil-shop.myshopify.com/admin"),
        "dest-not-myshopify": id_token(secret, iss="https://evil.example/admin", dest="https://evil.example"),
        "missing-exp": id_token(secret, exp=None),
        "missing-nbf": id_token(secret, nbf=None),
    }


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
@respx.mock
def test_bad_id_token_in_bearer_is_401_and_no_exchange(aws: dict[str, Any], case: str) -> None:
    route = respx.post(url__regex=r".*/admin/oauth/access_token").mock(return_value=token_response())

    resp = call(event(bearer=_bad_tokens(aws["secret"])[case]))

    assert resp["statusCode"] == 401
    assert route.call_count == 0
    assert row(aws) is None


@respx.mock
def test_shop_param_must_match_token_dest(aws: dict[str, Any]) -> None:
    route = respx.post(url__regex=r".*/admin/oauth/access_token").mock(return_value=token_response())

    resp = call(document(id_token(aws["secret"]), shop="other-shop.myshopify.com"))

    assert resp["statusCode"] == 401
    assert route.call_count == 0


@respx.mock
def test_document_with_expired_token_bounces_and_never_exchanges(aws: dict[str, Any]) -> None:
    route = respx.post(url__regex=r".*/admin/oauth/access_token").mock(return_value=token_response())

    resp = call(document(_bad_tokens(aws["secret"])["expired"]))

    assert resp["statusCode"] == 302
    assert "/auth/patch-id-token?" in resp["headers"]["Location"]
    assert "id_token=" not in resp["headers"]["Location"]
    assert route.call_count == 0


def test_document_without_id_token_bounces(aws: dict[str, Any]) -> None:
    resp = call(event(query=f"embedded=1&shop={SHOP}"))

    assert resp["statusCode"] == 302
    assert "/auth/patch-id-token?" in resp["headers"]["Location"]


def test_patch_id_token_page(aws: dict[str, Any]) -> None:
    resp = call(event("/auth/patch-id-token", query=f"shop={SHOP}&shopify-reload=%2Fapp"))

    assert resp["statusCode"] == 200
    assert f'data-api-key="{CLIENT_ID}"' in resp["body"]
    assert (
        resp["headers"]["Content-Security-Policy"]
        == f"frame-ancestors https://{SHOP} https://admin.shopify.com;"
    )


@respx.mock
def test_logs_never_contain_tokens_or_secret(aws: dict[str, Any], caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)  # every logger at INFO, including httpx and shopifyapp
    respx.post(TOKEN_URL).mock(
        side_effect=[httpx.Response(500, json={"error": "server_error"}), token_response()]
    )
    good = id_token(aws["secret"])

    call(document(good))  # exchange fails
    call(document(good))  # exchange succeeds
    call(event(bearer=_bad_tokens(aws["secret"])["wrong-aud"]))

    # Render with the Lambda's own JSON formatter: that's exactly what reaches CloudWatch.
    out = "\n".join(app_home.logger.registered_formatter.format(r) for r in caplog.records)
    assert "shop.installed" in out and "shop.token_exchange_failed" in out and "app_home.unverified" in out
    for leaked in (good, aws["secret"], "shpat_test_access", "shprt_test_refresh"):
        assert leaked not in out


# --- shop_tokens.access_token: background refresh of the expiring offline token ---


def _install(
    aws: dict[str, Any],
    *,
    expires_in: timedelta,
    started_at: datetime | None = None,
    access: str = "shpat_old",
) -> bool:
    from shopify_app import TokenExchangeAccessToken

    return shop_tokens.save_install(
        SHOP,
        TokenExchangeAccessToken(
            shop="ar2p-dev",
            token=access,
            expires=(datetime.now(UTC) + expires_in).strftime("%Y-%m-%dT%H:%M:%SZ"),
            scope="read_orders",
            access_mode="offline",
            refresh_token="shprt_old",
            refresh_token_expires=(datetime.now(UTC) + timedelta(days=80)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            user=None,
        ),
        CLIENT_ID,
        started_at or datetime.now(UTC),
    )


def test_exchange_that_began_before_an_uninstall_is_not_stored(aws: dict[str, Any]) -> None:
    """Exchange starts, uninstall lands, exchange returns: the revoked token must not revive the shop."""
    assert _install(aws, expires_in=timedelta(hours=1), started_at=datetime.now(UTC) - timedelta(minutes=10))
    began = datetime.now(UTC) - timedelta(seconds=30)
    assert shop_tokens.mark_uninstalled(SHOP, datetime.now(UTC) - timedelta(seconds=5))

    assert not _install(aws, expires_in=timedelta(hours=1), started_at=began)

    item = row(aws)
    assert item is not None
    assert item["status"]["S"] == "UNINSTALLED"
    assert "accessToken" not in item


@respx.mock
def test_access_token_returns_stored_token_while_fresh(aws: dict[str, Any]) -> None:
    route = respx.post(TOKEN_URL).mock(return_value=token_response())
    _install(aws, expires_in=timedelta(minutes=50))

    assert shop_tokens.access_token(SHOP, ShopifyApp(CLIENT_ID, aws["secret"])) == "shpat_old"
    assert route.call_count == 0


@respx.mock
def test_access_token_refreshes_near_expiry_and_stores_rotation(aws: dict[str, Any]) -> None:
    route = respx.post(TOKEN_URL).mock(return_value=token_response("shpat_new", "shprt_new"))
    _install(aws, expires_in=timedelta(minutes=2))

    assert shop_tokens.access_token(SHOP, ShopifyApp(CLIENT_ID, aws["secret"])) == "shpat_new"
    sent = json.loads(route.calls[0].request.content)
    assert sent["grant_type"] == "refresh_token"
    assert sent["refresh_token"] == "shprt_old"
    item = row(aws)
    assert item is not None
    assert shop_tokens.decrypt(SHOP, "refreshToken", item["refreshToken"]["B"]) == "shprt_new"


@respx.mock
def test_access_token_refused_after_uninstall(aws: dict[str, Any]) -> None:
    route = respx.post(TOKEN_URL).mock(return_value=token_response())
    _install(aws, expires_in=timedelta(minutes=2))
    shop_tokens.mark_uninstalled(SHOP, datetime.now(UTC) + timedelta(minutes=2))

    with pytest.raises(shop_tokens.ShopNotActiveError):
        shop_tokens.access_token(SHOP, ShopifyApp(CLIENT_ID, aws["secret"]))
    assert route.call_count == 0


@respx.mock
def test_access_token_dead_refresh_token_is_not_retryable(aws: dict[str, Any]) -> None:
    respx.post(TOKEN_URL).mock(return_value=httpx.Response(400, json={"error": "invalid_grant"}))
    _install(aws, expires_in=timedelta(minutes=2))

    with pytest.raises(shop_tokens.ShopNotActiveError):
        shop_tokens.access_token(SHOP, ShopifyApp(CLIENT_ID, aws["secret"]))


@respx.mock
def test_concurrent_refresh_keeps_the_pair_stored_first(aws: dict[str, Any]) -> None:
    """Two Lambdas refresh at the hour mark; the slower one must not overwrite the newer pair."""
    _install(aws, expires_in=timedelta(minutes=2))

    def other_refresh_lands_first(request: httpx.Request) -> httpx.Response:
        _install(aws, expires_in=timedelta(hours=1), access="shpat_other")
        return token_response("shpat_mine", "shprt_mine")

    respx.post(TOKEN_URL).mock(side_effect=other_refresh_lands_first)

    assert shop_tokens.access_token(SHOP, ShopifyApp(CLIENT_ID, aws["secret"])) == "shpat_other"
    item = row(aws)
    assert item is not None
    assert shop_tokens.decrypt(SHOP, "accessToken", item["accessToken"]["B"]) == "shpat_other"


# --- Section 5: the open-tier switch (`POST /app/api/agent-open`, ADR 014) ---

SWITCH_LABEL = "Permitir que cualquier agente compatible con UCP envíe solicitudes de cobro CoDi"


def agent_open(
    aws: dict[str, Any], body: Any, *, method: str = "POST", bearer: bool = True
) -> dict[str, Any]:
    token = id_token(aws["secret"])
    evt = event(app_home.AGENT_OPEN_PATH, bearer=token if bearer else None)
    if not bearer:
        evt["rawQueryString"] = f"shop={SHOP}&id_token={token}"
    evt["requestContext"]["http"]["method"] = method
    evt["body"] = json.dumps(body)
    resp = call(evt)
    resp["json"] = json.loads(resp["body"]) if resp["body"] else None
    return resp


@respx.mock
def test_agent_open_round_trip(aws: dict[str, Any]) -> None:
    from ar2p_checkout import agents_md

    respx.post(TOKEN_URL).mock(return_value=token_response())
    page = call(document(id_token(aws["secret"])))["body"]
    assert '<s-section heading="5 · Cobros CoDi de cualquier agente">' in page
    assert f'label="{SWITCH_LABEL}"' in page and f'details="{app_home.AGENT_OPEN_DETAILS}"' in page
    assert '<s-switch id="ao-switch"' in page and "checked>" not in page  # off by default
    assert "Las ventas con agentes aún no están activas en esta tienda." in page

    on = agent_open(aws, {"enabled": True})
    assert on["statusCode"] == 200
    assert on["json"]["enabled"] is True and on["json"]["message"] == app_home.MSG_AGENT_OPEN_ON
    assert "/ucp/v1/checkout-sessions" in on["json"]["template"]
    assert "codi_phone" in on["json"]["template"]
    item = row(aws)
    assert item is not None
    assert item["agentOpenEnabled"] == {"BOOL": True} and "agentOpenChangedAt" in item
    assert agent_open(aws, {"enabled": True})["json"] == on["json"]  # twice → same state
    assert "checked>" in call(document(id_token(aws["secret"])))["body"]

    off = agent_open(aws, {"enabled": False})
    assert off["statusCode"] == 200 and off["json"]["message"] == app_home.MSG_AGENT_OPEN_OFF
    assert row(aws)["agentOpenEnabled"] == {"BOOL": False}  # type: ignore[index]
    profile = f"https://{event()['requestContext']['domainName']}/s/{item['shopKey']['S']}/ucp/profile"
    assert off["json"]["template"] == agents_md.template(profile, "codi_push_ar2p_dev")


@pytest.mark.parametrize("body", [{}, {"enabled": "true"}, {"enabled": 1}, {"enabled": None}, ["x"]])
@respx.mock
def test_agent_open_needs_a_json_bool(aws: dict[str, Any], body: Any) -> None:
    respx.post(TOKEN_URL).mock(return_value=token_response())
    call(document(id_token(aws["secret"])))

    resp = agent_open(aws, body)

    assert resp["statusCode"] == 400
    assert resp["json"] == {"code": "bad_body", "message": app_home.MSG_AGENT_OPEN_BAD}
    assert "agentOpenEnabled" not in row(aws)  # type: ignore[operator]


@respx.mock
def test_agent_open_is_bearer_post_only(aws: dict[str, Any]) -> None:
    respx.post(TOKEN_URL).mock(return_value=token_response())
    call(document(id_token(aws["secret"])))

    assert agent_open(aws, {"enabled": True}, method="GET")["statusCode"] == 405
    assert agent_open(aws, {"enabled": True}, bearer=False)["statusCode"] == 405
    assert "agentOpenEnabled" not in row(aws)  # type: ignore[operator]


def test_agent_open_on_uninstalled_or_unknown_shop_is_409(aws: dict[str, Any]) -> None:
    from ar2p_checkout import pey_setup

    unknown = agent_open(aws, {"enabled": True})
    assert unknown["statusCode"] == 409 and unknown["json"]["message"] == pey_setup.MSG_NOT_ACTIVE
    assert row(aws) is None  # the conditional write didn't create a row

    _install(aws, expires_in=timedelta(hours=1))
    shop_tokens.mark_uninstalled(SHOP, datetime.now(UTC) + timedelta(minutes=1))
    assert agent_open(aws, {"enabled": True})["statusCode"] == 409
    assert "agentOpenEnabled" not in row(aws)  # type: ignore[operator]
