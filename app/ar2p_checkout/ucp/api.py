"""UCP business endpoint, one per shop (Lambda behind the HTTP API).

Routes (shopify reference §3, §6; deliberately not the store's `/.well-known/ucp`, which Shopify owns: C8):

    GET  /s/{shopKey}/ucp/profile                              public business profile
    POST /s/{shopKey}/ucp/v1/catalog/search                    the AR2P platform, or tier 0 (below)
    POST /s/{shopKey}/ucp/v1/checkout-sessions                 "
    GET  /s/{shopKey}/ucp/v1/checkout-sessions/{id}            "
    PUT  /s/{shopKey}/ucp/v1/checkout-sessions/{id}            "
    POST /s/{shopKey}/ucp/v1/checkout-sessions/{id}/complete   " + the platform's purchase authorization (JWS)

The platform (profile URL, issuer, public JWKS) comes from config: `UCP_PLATFORM_PROFILE`,
`UCP_PLATFORM_ISSUER`, `UCP_PLATFORM_JWKS`. Missing or bad config fails closed (403 on every route but the
profile). A shop that isn't ACTIVE or hasn't turned on agent sales answers 404 everywhere.

Tier 0 (S21, ADR 014): on a shop with `agentOpenEnabled`, any other agent (or none) is served as tier
`open`. A `UCP-Agent` profile it sends is fetched and validated (`agent_profile`, the spec's 400/424/422 on
failure) but only keys rate limits and logs. Before a route runs: 60 requests an hour per claimed profile (GET
polling excluded) and 20 creates per 10 min per source IP (API Gateway's `sourceIp`, never X-Forwarded-For).
`complete` adds the per-checkout, per-phone and per-shop push limits and the amount cap (`checkouts`). If the
counter store fails, the request is refused.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import ipaddress
import json
import os
import re
from collections.abc import Callable
from functools import cache
from typing import Any
from urllib.parse import urlsplit

import boto3
from aws_lambda_powertools import Logger
from botocore.config import Config

from ar2p_checkout import payment, worker
from ar2p_checkout.pey_setup import pey_live
from ar2p_checkout.shop_tokens import RefreshFailedError, ShopNotActiveError
from ar2p_checkout.shopify_admin import ShopifyError
from ar2p_checkout.shops import Shop, ShopNotFound
from ar2p_checkout.ucp import agent_profile as profiles
from ar2p_checkout.ucp import catalog, checkouts, limits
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
def limiter() -> limits.Limiter | None:
    """Tier-0 counters. The pepper is derived from the app's client secret (domain-separated), so counter keys
    can't be reversed to phones without it. None (unconfigured) refuses every tier-0 request (fail closed)."""
    table = os.environ.get("RATE_LIMITS_TABLE")
    if not table:
        return None
    secret = boto3.client("secretsmanager", config=_AWS_CONFIG).get_secret_value(
        SecretId=os.environ["SHOPIFY_CLIENT_SECRET_NAME"]
    )["SecretString"]
    pepper = hmac.new(str(secret).encode(), b"ar2p-checkout/rate-limits/v1", hashlib.sha256).digest()
    return limits.Limiter(boto3.resource("dynamodb", config=_AWS_CONFIG).Table(table), pepper)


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


def _ip_class(ip: str) -> str:
    """What the abuse log keeps of the caller's address: its family, never the address."""
    try:
        return f"ipv{ipaddress.ip_address(ip).version}"
    except ValueError:
        return "unknown"


def _limited(content: str, retry_after: int) -> dict[str, Any]:
    """429 with a `Retry-After` that matches the wait the message names."""
    return _json(429, {"code": "rate_limited", "content": content}, {"Retry-After": str(retry_after)})


def _tier0_gate(
    event: dict[str, Any],
    key: str,
    shop: Shop,
    agent: str | None,
    raw_header: bool,
    lim: limits.Limiter | None,
    verify_profile: Callable[[str], None],
    now: Any,
) -> dict[str, Any] | None:
    """Tier-0 checks before a route runs. A response to send back, or None to go on."""
    ip = str(((event.get("requestContext") or {}).get("http") or {}).get("sourceIp") or "")
    host = (urlsplit(agent).hostname or "invalid") if agent else "anonymous"
    log = {"route": key, "shop": shop.shop, "agentHost": host[:100], "ipClass": _ip_class(ip)}
    logger.info("Tier-0 request", extra={"event": "ucp.tier0.request"} | log)
    if raw_header and agent is None:  # a UCP-Agent header with no profile member: malformed, not anonymous
        logger.warning(
            "Tier-0 bad profile", extra={"event": "ucp.tier0.refused", "reason": "invalid_profile_url"} | log
        )
        return _error(400, "invalid_profile_url", "El encabezado UCP-Agent no trae un perfil.")
    if lim is None:
        return _error(503, "upstream_unavailable", checkouts.TIER0_UNAVAILABLE)
    if agent:  # verify first: an unverified claim never spends (or exhausts) a profile's budget
        try:
            verify_profile(agent)
        except UcpError as e:
            logger.warning("Tier-0 bad profile", extra={"event": "ucp.tier0.refused", "reason": e.code} | log)
            return _error(e.status, e.code, e.content)
    try:
        # Keyed on (profile, source IP): naming someone else's profile URL can't lock that agent out. GET is
        # the handler's own polling loop (every 2-3 s), so it isn't counted.
        if agent and key != GET and not lim.hit(limits.PROFILE_HOUR, f"{agent}|{ip}", now):
            logger.warning(
                "Tier-0 limit reached", extra={"event": "ucp.tier0.refused", "reason": "profile"} | log
            )
            return _limited("Este agente hizo demasiadas solicitudes; intenta en una hora.", 3600)
        if key == CREATE and not lim.hit(limits.IP_CREATES, ip or "unknown", now):
            logger.warning("Tier-0 limit reached", extra={"event": "ucp.tier0.refused", "reason": "ip"} | log)
            return _limited("Demasiados checkouts desde esta conexión; intenta en 10 minutos.", 600)
    except limits.LimitUnavailable as e:
        logger.error(
            "Tier-0 limit store failed",
            extra={"event": "ucp.tier0.limit_unavailable", "reason": str(e)} | log,
        )
        return _error(503, "upstream_unavailable", checkouts.TIER0_UNAVAILABLE)
    return None


def agent_profile(headers: dict[str, str]) -> str | None:
    """The `profile` member of the RFC 8941 `UCP-Agent` dictionary, e.g. `profile="https://…/.well-known/ucp"`."""
    m = _PROFILE.search(headers.get("ucp-agent", ""))
    return m.group(1) if m else None


def profile(shop: Shop, base: str, environment: str) -> dict[str, Any]:
    """The business profile. Platform keys are not here: `keys[]` is for the profile owner's own keys."""
    # An open shop advertises the tier-0 cap: the lower of the two, since anyone may read the profile.
    tier = "open" if shop.agent_open else "platform"
    bare = Ctx(deps=None, store=None, shop=shop, platform=None, environment=environment, tier=tier)  # type: ignore[arg-type]
    ctx_cfg = business_config(bare)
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
    lim: limits.Limiter | None = None,
    verify_profile: Callable[[str], None] = profiles.verify,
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
        if tier == "open":
            refused = _tier0_gate(
                event, key, shop, agent, "ucp-agent" in headers, lim, verify_profile, deps.now()
            )
            if refused is not None:
                return refused
        ctx = Ctx(
            deps=deps,
            store=checkout_store,
            shop=shop,
            platform=plat,
            environment=environment,
            time_left=time_left,
            tier=tier,
            limiter=lim,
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


def handler_environment() -> str:
    """Pey has no sandbox: a stage that talks to live Pey is "production"; "sandbox" means the simulator."""
    return "production" if pey_live() else "sandbox"


@worker.metrics.log_metrics  # flushes ChargeNeedsAttention when complete's push outcome is unknown
@logger.inject_lambda_context(clear_state=True)
def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    environment = handler_environment()
    try:
        seconds_left = lambda: context.get_remaining_time_in_millis() / 1000  # noqa: E731
        try:
            lim = limiter()
        except Exception:  # the platform tier must not depend on the tier-0 counters; tier 0 then refuses
            logger.exception("Tier-0 limiter unavailable", extra={"event": "ucp.tier0.limit_unavailable"})
            lim = None
        return route(event, worker.deps(), store(), platform(), environment, seconds_left, lim)
    except Exception:
        logger.exception("UCP request failed", extra={"event": "ucp.failed"})
        return _error(500, "internal_error", "Error interno; intenta de nuevo.")
