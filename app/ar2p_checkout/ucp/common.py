"""Shared pieces of the UCP endpoint: versions, errors, request context, handler config, input parsing.

Input rules (agent text is untrusted): only variant ids and quantities are read from line items (prices,
titles and totals the agent sends are ignored), at most 10 lines of at most 10 units, a Mexican shipping
address capped at 120 chars per field, and exactly one `codi_phone` instrument for this shop's handler.
"""

from __future__ import annotations

import os
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from ar2p.phone import normalize_phone
from ar2p_checkout import payment
from ar2p_checkout.shops import Shop
from ar2p_checkout.ucp.auth import Platform
from ar2p_checkout.ucp.limits import Limiter
from ar2p_checkout.ucp.store import CheckoutStore

UCP_VERSION = "2026-08-25"
AR2P_VERSION = "2026-12-01"
HANDLER = "dev.ar2p.codi_push"
ACTION = "dev.ar2p.codi_approval.await_bank_approval"
MANDATE_EXT = "dev.ar2p.spending_mandate"
MAX_LINES = 10
MAX_QUANTITY = 10
MAX_FIELD = 120
SESSION_TTL = timedelta(hours=6)  # UCP's default checkout TTL
# No reserveInventoryUntil on drafts: UCP-Agent is a claim, so anyone could hold stock; inventory is committed
# only by draftOrderComplete after a verified authorization (review of this PR; Q-UCP-AGENT-AUTH).
# Tier 0 (S21, ADR 014): an agent that isn't the AR2P platform completes with the phone alone; bank approval
# is the only consent, so the amount is capped well below the mandate tier. Stack value `TIER0_MAX_CENTAVOS`.
OPEN_MAX_CENTAVOS = 200_000  # $2,000.00 MXN default
PUSH_BUDGET = 25.0  # seconds left in the invocation needed to start a push: Pey create deadline 20 s + margin
_VARIANT = re.compile(r"gid://shopify/ProductVariant/[0-9]{1,20}")
_REGION_CODE = re.compile(r"[A-Z]{2,4}")
_EMAIL = re.compile(r"[^@\s]{1,64}@[^@\s]{1,190}")


class UcpError(Exception):
    """A protocol error: HTTP status + `{code, content}` (UCP REST binding). Nothing was changed."""

    def __init__(self, status: int, code: str, content: str) -> None:
        super().__init__(code)
        self.status, self.code, self.content = status, code, content


class BusinessError(Exception):
    """A business outcome: HTTP 200, `ucp.status: error` and one message. Nothing was changed."""

    def __init__(
        self, code: str, content: str, severity: str = "recoverable", path: str | None = None
    ) -> None:
        super().__init__(code)
        self.message = msg(code, content, severity, path)


def msg(code: str, content: str, severity: str, path: str | None = None) -> dict[str, Any]:
    return {"type": "error", "code": code, "content": content, "severity": severity} | (
        {"path": path} if path else {}
    )


@dataclass
class Ctx:
    deps: payment.Deps
    store: CheckoutStore
    shop: Shop
    platform: Platform | None  # None: misconfigured, so `complete` refuses (fail closed)
    environment: str  # handler config `environment`: "production" when live Pey, else "sandbox"
    new_id: Callable[[], str] = field(default=lambda: "chk_" + uuid.uuid4().hex)
    time_left: Callable[[], float] = field(default=lambda: float("inf"))  # seconds left in this invocation
    tier: str = "platform"  # "platform": mandate JWS at complete; "open": any agent, bank approval only (S21)
    limiter: Limiter | None = None  # tier-0 counters; None on the open tier refuses every push (fail closed)

    @property
    def handler_id(self) -> str:
        return handler_id(self.shop)


def open_max_centavos() -> int:
    """The tier-0 per-order cap; a bad or non-positive value falls back to the default (never uncapped)."""
    try:
        value = int(os.environ.get("TIER0_MAX_CENTAVOS", OPEN_MAX_CENTAVOS))
    except ValueError:
        return OPEN_MAX_CENTAVOS
    return value if value > 0 else OPEN_MAX_CENTAVOS


def handler_id(shop: Shop) -> str:
    """This shop's `dev.ar2p.codi_push` instance id, the `aud` of its purchase authorizations."""
    return "codi_push_" + re.sub(r"[^a-z0-9]", "_", shop.shop.split(".", 1)[0].lower())


def business_config(ctx: Ctx) -> dict[str, Any]:
    return {
        "environment": ctx.environment,
        "currency": "MXN",
        "beneficiary_name": ctx.shop.display_name[:60],
        "request_expiration_seconds": ctx.shop.expiration_sec,
        "max_amount": open_max_centavos() if ctx.tier == "open" else 100_000_000,
        "supports_qr": False,
    }


# ---- input ---------------------------------------------------------------------------------------------


def parse_lines(body: dict[str, Any]) -> list[tuple[str, int]]:
    """(variant gid, quantity) pairs. Anything else the agent sends (prices, titles, totals) is ignored."""
    items = body.get("line_items")
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_LINES:
        raise UcpError(400, "invalid_line_items", f"Entre 1 y {MAX_LINES} productos por compra.")
    out: dict[str, int] = {}
    for li in items:
        item = li.get("item") if isinstance(li, dict) else None
        vid = item.get("id") if isinstance(item, dict) else None
        qty = li.get("quantity") if isinstance(li, dict) else None
        if not isinstance(vid, str) or not _VARIANT.fullmatch(vid):
            raise UcpError(400, "invalid_line_items", "Cada producto necesita el id de su variante.")
        if type(qty) is not int or not 1 <= qty <= MAX_QUANTITY:
            raise UcpError(400, "invalid_quantity", f"La cantidad va de 1 a {MAX_QUANTITY}.")
        if vid in out:
            raise UcpError(400, "invalid_line_items", "Cada variante aparece una sola vez.")
        out[vid] = qty
    return list(out.items())


def _text(d: dict[str, Any], key: str) -> str | None:
    v = d.get(key)
    return v.strip()[:MAX_FIELD] or None if isinstance(v, str) else None


def _region(region: str | None) -> dict[str, str]:
    """A state code ("JAL", "CMX") → `provinceCode`; a state name ("Jalisco") → `province`, deprecated in
    2026-10 but still accepted, because we don't map names to Shopify's zone codes (Q-UCP-REGION)."""
    if region is None:
        return {}
    return {"provinceCode": region} if _REGION_CODE.fullmatch(region) else {"province": region}


def parse_address(body: dict[str, Any]) -> dict[str, Any] | None:
    """The first shipping destination (UCP fulfillment shape) as a MailingAddressInput, Mexico only."""
    fulfillment = body.get("fulfillment")
    methods = fulfillment.get("methods") if isinstance(fulfillment, dict) else None
    for m in methods if isinstance(methods, list) else []:
        dests = m.get("destinations") if isinstance(m, dict) and m.get("type") == "shipping" else None
        if isinstance(dests, list) and dests and isinstance(dests[0], dict):
            d = dests[0]
            break
    else:
        return None
    if d.get("address_country") != "MX":
        raise UcpError(400, "address_undeliverable", "Solo enviamos a México.")
    address = {
        "firstName": _text(d, "first_name"),
        "lastName": _text(d, "last_name"),
        "address1": _text(d, "street_address"),
        "address2": _text(d, "extended_address"),
        "city": _text(d, "address_locality"),
        **_region(_text(d, "address_region")),
        "zip": _text(d, "postal_code"),
        "countryCode": "MX",
    }
    if not (address["address1"] and address["city"] and address["zip"]):
        raise UcpError(400, "invalid_address", "La dirección necesita calle, ciudad y código postal.")
    return {k: v for k, v in address.items() if v is not None}


def email(body: dict[str, Any]) -> str | None:
    buyer = body.get("buyer")
    email = buyer.get("email") if isinstance(buyer, dict) else None
    return email if isinstance(email, str) and _EMAIL.fullmatch(email) else None


def instrument_phone(ctx: Ctx, body: dict[str, Any]) -> str:
    payment_ = body.get("payment")
    instruments = payment_.get("instruments") if isinstance(payment_, dict) else None
    if not isinstance(instruments, list) or len(instruments) != 1 or not isinstance(instruments[0], dict):
        raise BusinessError(
            "payment_failed", "Se necesita exactamente un instrumento CoDi.", path="$.payment"
        )
    inst = instruments[0]
    cred = inst.get("credential")
    if (
        inst.get("handler_id") != ctx.handler_id
        or inst.get("type") != "codi_phone"
        or not isinstance(cred, dict)
    ):
        raise BusinessError(
            "payment_failed", "Instrumento de pago no válido para esta tienda.", path="$.payment"
        )
    phone = cred.get("phone_number")
    if (
        cred.get("type") != "codi_phone"
        or not isinstance(phone, str)
        or not re.fullmatch(r"[0-9]{10}", phone)
    ):
        raise BusinessError("payment_failed", "El celular CoDi debe tener 10 dígitos.", path="$.payment")
    return str(normalize_phone(phone))  # str(): ar2p types as Any in CI (Q-AR2P-DEP)
