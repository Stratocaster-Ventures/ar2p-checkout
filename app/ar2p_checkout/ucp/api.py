"""UCP business endpoint, one per shop (Lambda behind the HTTP API).

Routes (shopify reference §3, §6; deliberately not the store's `/.well-known/ucp`, which Shopify owns: C8):

    GET  /s/{shopKey}/ucp/profile                              public business profile
    POST /s/{shopKey}/ucp/v1/catalog/search                    UCP-Agent must be the AR2P platform
    POST /s/{shopKey}/ucp/v1/checkout-sessions                 "
    GET  /s/{shopKey}/ucp/v1/checkout-sessions/{id}            "
    PUT  /s/{shopKey}/ucp/v1/checkout-sessions/{id}            "
    POST /s/{shopKey}/ucp/v1/checkout-sessions/{id}/complete   " + purchase authorization (ES256 JWS)

The platform (profile URL, issuer, public JWKS) comes from config: `UCP_PLATFORM_PROFILE`,
`UCP_PLATFORM_ISSUER`, `UCP_PLATFORM_JWKS`. Missing or bad config fails closed (403 on every route but the
profile). A shop that isn't ACTIVE or hasn't turned on agent sales answers 404 everywhere.
"""

from __future__ import annotations

import base64
import binascii
import json
import os
import re
from collections.abc import Callable
from functools import cache
from typing import Any

import boto3
from aws_lambda_powertools import Logger
from botocore.config import Config

from ar2p_checkout import payment, worker
from ar2p_checkout.shop_tokens import RefreshFailedError, ShopNotActiveError
from ar2p_checkout.shopify_admin import ShopifyError
from ar2p_checkout.shops import Shop, ShopNotFound
from ar2p_checkout.ucp import catalog, checkouts
from ar2p_checkout.ucp.admin import DraftRejected
from ar2p_checkout.ucp.auth import Platform
from ar2p_checkout.ucp.common import (
    AR2P_VERSION,
    HANDLER,
    UCP_VERSION,
    BusinessError,
    Ctx,
    UcpError,
    business_config,
    handler_id,
)
from ar2p_checkout.ucp.store import CheckoutStore

logger = Logger(service="ucp-api")
_AWS_CONFIG = Config(connect_timeout=2, read_timeout=5, retries={"max_attempts": 3, "mode": "standard"})
MAX_BODY = 64 * 1024
_PROFILE = re.compile(r'(?:^|[,;\s])profile="([^"]+)"')
_UCP = "https://ucp.dev/2026-08-25"
_AR2P = "https://ar2p.dev"

PREFIX = "/s/{shopKey}/ucp"
PROFILE = f"GET {PREFIX}/profile"
SEARCH = f"POST {PREFIX}/v1/catalog/search"
CREATE = f"POST {PREFIX}/v1/checkout-sessions"
GET = f"GET {PREFIX}/v1/checkout-sessions/{{id}}"
UPDATE = f"PUT {PREFIX}/v1/checkout-sessions/{{id}}"
COMPLETE = f"POST {PREFIX}/v1/checkout-sessions/{{id}}/complete"
ROUTES = (PROFILE, SEARCH, CREATE, GET, UPDATE, COMPLETE)


@cache
def platform() -> Platform | None:
    try:
        return Platform.from_config(
            os.environ.get("UCP_PLATFORM_PROFILE", ""),
            os.environ.get("UCP_PLATFORM_ISSUER", ""),
            os.environ.get("UCP_PLATFORM_JWKS", '{"keys": []}'),
        )
    except (ValueError, TypeError, AttributeError) as e:
        logger.error(
            "UCP platform config invalid; agent routes refuse",
            extra={"event": "ucp.config_invalid", "reason": type(e).__name__},
        )
        return None


@cache
def store() -> CheckoutStore:
    return CheckoutStore(boto3.resource("dynamodb", config=_AWS_CONFIG).Table(os.environ["CHECKOUTS_TABLE"]))


def _json(status: int, body: Any, headers: dict[str, str] | None = None) -> dict[str, Any]:
    return {
        "statusCode": status,
        "headers": {"Content-Type": "application/json"} | (headers or {}),
        "body": json.dumps(body, ensure_ascii=False),
    }


def _error(status: int, code: str, content: str) -> dict[str, Any]:
    return _json(status, {"code": code, "content": content})


def agent_profile(headers: dict[str, str]) -> str | None:
    """The `profile` member of the RFC 8941 `UCP-Agent` dictionary, e.g. `profile="https://…/.well-known/ucp"`."""
    m = _PROFILE.search(headers.get("ucp-agent", ""))
    return m.group(1) if m else None


def profile(shop: Shop, base: str, environment: str) -> dict[str, Any]:
    """The business profile. Platform keys are not here: `keys[]` is for the profile owner's own keys."""
    ctx_cfg = business_config(Ctx(deps=None, store=None, shop=shop, platform=None, environment=environment))  # type: ignore[arg-type]
    return {
        "ucp": {
            "version": UCP_VERSION,
            "services": {
                "dev.ucp.shopping": [
                    {
                        "version": UCP_VERSION,
                        "spec": f"{_UCP}/specification/overview/",
                        "transport": "rest",
                        "endpoint": f"{base}/v1",
                        "schema": f"{_UCP}/services/shopping/rest.openapi.json",
                    }
                ]
            },
            "capabilities": {
                "dev.ucp.shopping.checkout": [
                    {
                        "version": UCP_VERSION,
                        "spec": f"{_UCP}/specification/shopping/checkout",
                        "schema": f"{_UCP}/schemas/shopping/checkout.json",
                    }
                ],
                "dev.ucp.shopping.catalog.search": [
                    {
                        "version": UCP_VERSION,
                        "spec": f"{_UCP}/specification/shopping/catalog/search/",
                        "schema": f"{_UCP}/schemas/shopping/catalog_search.json",
                    }
                ],
                "dev.ar2p.codi_approval": [
                    {
                        "version": AR2P_VERSION,
                        "spec": f"{_AR2P}/handlers/codi_push/",
                        "schema": f"{_AR2P}/handlers/codi_push/extensions/codi_approval.json",
                        "extends": "dev.ucp.shopping.checkout",
                    }
                ],
                "dev.ar2p.spending_mandate": [
                    {
                        "version": AR2P_VERSION,
                        "spec": f"{_AR2P}/mandate/",
                        "schema": f"{_AR2P}/mandate/extension.json",
                        "extends": "dev.ucp.shopping.checkout",
                    }
                ],
            },
            "payment_handlers": {
                HANDLER: [
                    {
                        "id": handler_id(shop),
                        "version": AR2P_VERSION,
                        "spec": f"{_AR2P}/handlers/codi_push/",
                        "schema": f"{_AR2P}/handlers/codi_push/schema.json",
                        "available_instruments": [{"type": "codi_phone"}],
                        "config": ctx_cfg,
                    }
                ]
            },
        }
    }


def _body(event: dict[str, Any]) -> dict[str, Any]:
    raw = event.get("body") or "{}"
    try:
        text = base64.b64decode(raw, validate=True).decode() if event.get("isBase64Encoded") else str(raw)
        if len(text) > MAX_BODY:
            raise UcpError(413, "payload_too_large", "La solicitud es demasiado grande.")
        body = json.loads(text)
    except (binascii.Error, UnicodeDecodeError, json.JSONDecodeError):
        raise UcpError(400, "invalid_json", "El cuerpo debe ser JSON.") from None
    if not isinstance(body, dict):
        raise UcpError(400, "invalid_json", "El cuerpo debe ser un objeto JSON.")
    return body


def route(
    event: dict[str, Any],
    deps: payment.Deps,
    checkout_store: CheckoutStore,
    plat: Platform | None,
    environment: str,
    time_left: Callable[[], float] = lambda: float("inf"),
) -> dict[str, Any]:
    key = event.get("routeKey", "")
    params = event.get("pathParameters") or {}
    headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    try:
        try:
            shop = deps.shops.by_key(str(params.get("shopKey", "")))
        except ShopNotFound:
            shop = None
        if shop is None or shop.status != "ACTIVE" or not shop.agent_sales:
            return _error(404, "not_found", "Tienda no encontrada.")
        if key == PROFILE:
            domain = (event.get("requestContext") or {}).get("domainName", "")
            base = f"https://{domain}/s/{params['shopKey']}/ucp"
            return _json(200, profile(shop, base, environment), {"Cache-Control": "public, max-age=300"})
        if key not in ROUTES:
            return _error(404, "not_found", "Ruta no encontrada.")
        agent = agent_profile(headers)
        is_platform = plat is not None and agent == plat.profile
        tier = "platform" if is_platform else "open" if shop.agent_open else None
        if tier is None:
            return _error(403, "agent_not_allowed", "Este agente no está autorizado en esta tienda.")
        if tier == "open":  # abuse trail: who claimed to be the agent (a claim, unverified), never the phone
            logger.info("Open-tier request", extra={"event": "ucp.open_tier", "route": key, "shop": shop.shop,
                        "agentProfile": (agent or "anonymous")[:200]})  # fmt: skip
        ctx = Ctx(
            deps=deps,
            store=checkout_store,
            shop=shop,
            platform=plat,
            environment=environment,
            time_left=time_left,
            tier=tier,
        )
        body = _body(event) if key in (SEARCH, CREATE, UPDATE, COMPLETE) else {}
        if key == SEARCH:
            return _json(200, catalog.search(ctx, body))
        if key == CREATE:
            return _json(201, checkouts.create(ctx, body))
        cid = str(params.get("id", ""))
        if key == GET:
            return _json(200, checkouts.get(ctx, cid))
        if key == UPDATE:
            return _json(200, checkouts.update(ctx, cid, body))
        return _json(200, checkouts.complete(ctx, cid, body))
    except UcpError as e:
        return _error(e.status, e.code, e.content)
    except BusinessError as e:
        return _json(200, {"ucp": {"version": UCP_VERSION, "status": "error"}, "messages": [e.message]})
    except DraftRejected as e:
        # Shopify refused the draft (sold out since the reservation lapsed, an address it can't use): the
        # agent must change the checkout, not retry. The reason is Shopify's userError text, no PII of ours.
        logger.warning("Draft refused by Shopify", extra={"event": "ucp.draft_rejected", "reason": str(e)})
        message = {
            "type": "error",
            "code": "item_unavailable",
            "severity": "recoverable",
            "content": "La tienda rechazó el pedido; revisa productos, cantidades y dirección.",
        }
        return _json(200, {"ucp": {"version": UCP_VERSION, "status": "error"}, "messages": [message]})
    except ShopifyError as e:
        # Message carries GraphQL error texts and the status only, never the token (shopify_admin.py).
        logger.error("Shopify Admin call failed", extra={"event": "ucp.shopify_failed", "reason": str(e)})
        return _error(503, "upstream_unavailable", "La tienda no responde; intenta de nuevo en un minuto.")
    except ShopNotActiveError:
        # Uninstalled mid-request, or a dead refresh token: no sales until the merchant reopens the app.
        logger.warning("Shop has no usable Admin token", extra={"event": "ucp.shop_inactive"})
        return _error(404, "not_found", "Tienda no encontrada.")
    except RefreshFailedError:
        logger.error("Admin token refresh failed", extra={"event": "ucp.token_refresh_failed"})
        return _error(503, "upstream_unavailable", "La tienda no responde; intenta de nuevo en un minuto.")


@worker.metrics.log_metrics  # flushes ChargeNeedsAttention when complete's push outcome is unknown
@logger.inject_lambda_context(clear_state=True)
def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    environment = "production" if os.environ.get("STAGE") == "prod" else "sandbox"
    try:
        seconds_left = lambda: context.get_remaining_time_in_millis() / 1000  # noqa: E731
        return route(event, worker.deps(), store(), platform(), environment, seconds_left)
    except Exception:
        logger.exception("UCP request failed", extra={"event": "ucp.failed"})
        return _error(500, "internal_error", "Error interno; intenta de nuevo.")
