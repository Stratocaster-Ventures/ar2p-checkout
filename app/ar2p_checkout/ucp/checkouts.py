"""UCP checkout sessions over Shopify draft orders, completed with `dev.ar2p.codi_push` (agent path, ADR 009).

create/update → `draftOrderCreate/Update` (Shopify computes every amount; the agent sends variant ids and
quantities only) → `get` renders the stored snapshot plus the order's Charge → `complete` verifies the
purchase authorization, turns the draft into a payment-pending order (S4), and sends the CoDi push through
the checkout path's own `push_charge` (Charge FSM, push-intent lease, ADR 008) with the shop's own Pey key.
Pey's `codi.pn.payment_received` then settles it through the unchanged worker path (`orderMarkAsPaid`).

Repeat `complete` calls are safe: once a Charge exists past CREATED, `complete` only renders it (the same
Action, no Shopify or Pey call); the draft completes at most once (lease, plus re-reading `draftOrder.order`);
the Charge is idempotent per order; a push is guarded by the push-intent lease.
"""

from __future__ import annotations

import dataclasses
import json
import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from aws_lambda_powertools import Logger
from aws_lambda_powertools.metrics import MetricUnit

from ar2p.phone import mask_phone
from ar2p_checkout import payment, worker
from ar2p_checkout.charges import Charge, ChargeError, State, ucp_status
from ar2p_checkout.ucp import admin as shopify
from ar2p_checkout.ucp import limits
from ar2p_checkout.ucp.auth import AuthError, Authorization, verify
from ar2p_checkout.ucp.common import (
    ACTION,
    AR2P_VERSION,
    HANDLER,
    MANDATE_EXT,
    PUSH_BUDGET,
    SESSION_TTL,
    UCP_VERSION,
    BusinessError,
    Ctx,
    UcpError,
    business_config,
    email,
    instrument_phone,
    msg,
    open_max_centavos,
    parse_address,
    parse_lines,
)

logger = Logger(service="ucp-api", child=True)

# ---- rendering -----------------------------------------------------------------------------------------


def _iso(t: datetime | None) -> str | None:
    return t.isoformat() if t else None


def _pesos(centavos: int) -> str:
    return f"${Decimal(centavos).scaleb(-2):,.2f}"


def snapshot(draft: shopify.Draft, links: list[dict[str, str]], ships: bool = True) -> str:
    """What `get` renders without calling Shopify: Shopify's own line items, totals and the shop's links.
    A cart where nothing ships has no fulfillment total."""
    lines = [
        {
            "id": f"li_{i}",
            "item": {"id": li.variant_id, "title": li.title, "price": li.unit_price},
            "quantity": li.quantity,
            "totals": [
                {"type": "subtotal", "amount": li.unit_price * li.quantity},
                {"type": "total", "amount": li.total},
            ],
        }
        for i, li in enumerate(draft.lines, start=1)
    ]
    totals: list[dict[str, Any]] = [{"type": "subtotal", "amount": draft.subtotal}]
    if ships:
        totals.append({"type": "fulfillment", "display_text": "Envío", "amount": draft.shipping})
    if draft.tax and not draft.taxes_included:  # included IVA is already inside subtotal and total
        totals.append({"type": "tax", "display_text": "Impuestos", "amount": draft.tax})
    totals.append({"type": "total", "amount": draft.total})
    return json.dumps({"line_items": lines, "totals": totals, "links": links, "total": draft.total})


def _envelope(ctx: Ctx, checkout_id: str, error: bool) -> dict[str, Any]:
    return {
        "version": UCP_VERSION,
        "status": "error" if error else "success",
        "capabilities": {
            "dev.ucp.shopping.checkout": [{"version": UCP_VERSION}],
            "dev.ar2p.codi_approval": [{"version": AR2P_VERSION}],
            MANDATE_EXT: [{"version": AR2P_VERSION}],
        },
        "payment_handlers": {
            HANDLER: [
                {
                    "id": ctx.handler_id,
                    "version": AR2P_VERSION,
                    "available_instruments": [{"type": "codi_phone"}],
                    "config": business_config(ctx)
                    | {"checkout_binding": {"type": "dev.ucp.shopping.checkout", "id": checkout_id}},
                }
            ]
        },
    }


def _action(ctx: Ctx, item: dict[str, Any], c: Charge) -> dict[str, Any]:
    name = ctx.shop.display_name[:60]
    config: dict[str, Any] = {
        "codi_reference": c.codi_id or c.pey_transaction_id,  # "" codiId: recovered by lookup, no folio
        "amount": c.amount_centavos,
        "currency": "MXN",
        "beneficiary_name": name,
        "requested_at": _iso(c.requested_at),
        "expires_at": _iso(c.expires_at),
        "qr_payload": None,
        "instructions_es": f"Abre tu app bancaria y autoriza la solicitud de pago CoDi de {name} "
        f"por {_pesos(c.amount_centavos)}.",
    }
    if item.get("phoneLast4"):
        config["phone_last4"] = item["phoneLast4"]
    return {ACTION: [{"id": f"act_{c.charge_id}", "config": config}]}  # stable id: same Action every call


# The live-test guard (cap / payer allowlist): plain words, so the agent doesn't blame the shopper's number.
GUARD_REFUSED_MSG = (
    "Esta tienda de prueba solo acepta cobros de $0.01 MXN a un número autorizado. "
    "No se envió ninguna solicitud ni se cobró nada."
)


TIER0_WAIT = (
    "Pide al comprador que apruebe la solicitud de pago CoDi en su app bancaria. Consulta este checkout cada "
    "pocos segundos hasta que diga completed; no lo vuelvas a completar mientras tanto."
)
TIER0_LIMITED = "Demasiadas solicitudes de cobro CoDi para este {what}; intenta más tarde."
TIER0_CHECKOUT_DONE = "Este checkout ya envió 3 solicitudes de cobro CoDi; crea un nuevo checkout."
TIER0_UNAVAILABLE = "No pudimos enviar la solicitud ahora; intenta de nuevo en un minuto."


def _state(
    ctx: Ctx, item: dict[str, Any], c: Charge | None
) -> tuple[str, list[dict[str, Any]], dict[str, Any]]:
    """(UCP status, messages, extra top-level fields) for the checkout and its current Charge."""
    now = ctx.deps.now()
    if c is None:
        if int(item.get("completeLeaseUntil", 0)) >= now.timestamp():
            return "complete_in_progress", [], {}  # another call is turning the draft into an order
        if item.get("orderId"):
            return "ready_for_complete", [], {}  # order placed, no request yet (a crash): complete again
        if now >= datetime.fromisoformat(item["expiresAt"]):
            return "canceled", [], {}
        # `ready`: an address is on the draft. `ships` absent (older items): the cart needs shipping.
        if item.get("ships", True) and not item.get("ready"):
            return (
                "incomplete",
                [msg("missing", "Falta la dirección de envío.", "recoverable", "$.fulfillment")],
                {},
            )
        return "ready_for_complete", [], {}
    if c.state is State.CREATED and not ctx.deps.repo.push_in_flight(c.charge_id, now):
        # Pey rejected it cleanly (429/503) and nobody is retrying: `complete` again pushes it.
        return (
            "incomplete",
            [msg("payment_failed", "Intenta de nuevo en un minuto.", "recoverable", "$.payment")],
            {},
        )
    if c.state is State.REQUESTED:
        return "complete_in_progress", [], {"actions": _action(ctx, item, c)}
    if c.state is State.EXPIRED:
        expired = msg("codi_request_expired", "La solicitud venció. ¿Reenvío?", "recoverable", "$.payment")
        return "incomplete", [expired], {}
    if c.state is State.FAILED:
        content = {
            "INVALID_STATE": "Esta tienda no puede cobrar con CoDi ahora.",
            # Our live-test guard refused it (cap or payer allowlist): don't let the agent blame the number.
            "guard_refused": GUARD_REFUSED_MSG,
        }.get(c.error or "", "No pudimos enviar la solicitud CoDi; revisa tu número.")
        # unrecoverable: no new request for the same order after a refusal in this version (Q-UCP-FAILED)
        return "incomplete", [msg("payment_failed", content, "unrecoverable", "$.payment")], {}
    if c.state is State.SETTLED:
        order = {
            "id": item["orderId"],
            "label": item.get("orderName") or item["orderId"],
            "permalink_url": item.get("orderUrl") or f"https://{ctx.shop.shop}",
        }
        return "completed", [], {"order": order}
    # CREATED in flight, PAID (settling), SUPERSEDED, NEEDS_ATTENTION (money may have moved), REFUNDED_MANUAL
    return ucp_status(c.state), [], {}


def render(
    ctx: Ctx, item: dict[str, Any], charge: Charge | None, extra_messages: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    snap = json.loads(item["snapshot"])
    status, messages, extra = _state(ctx, item, charge)
    messages = (extra_messages or []) + messages
    body: dict[str, Any] = {
        "ucp": _envelope(ctx, item["checkoutId"], error=bool(extra_messages)),
        "id": item["checkoutId"],
        "line_items": snap["line_items"],
        "currency": "MXN",
        "totals": snap["totals"],
        "links": snap["links"],
        "status": status,
        "expires_at": item["expiresAt"],
    }
    if ctx.tier == "open" and status == "complete_in_progress":
        # Tier 0 negotiated no `dev.ar2p.codi_approval`: say in plain words what the Action means (ADR 014).
        messages.append({"type": "info", "code": "await_bank_approval", "content": TIER0_WAIT})
    if messages:
        body["messages"] = messages
    return body | extra


# ---- operations ----------------------------------------------------------------------------------------


def _load(ctx: Ctx, checkout_id: str) -> dict[str, Any]:
    item = (
        ctx.store.get(checkout_id)
        if isinstance(checkout_id, str) and checkout_id.startswith("chk_")
        else None
    )
    if item is None or item.get("shop") != ctx.shop.shop:  # another shop's checkout looks like a missing one
        raise UcpError(404, "not_found", "No encontramos ese checkout.")
    # A checkout belongs to the tier that created it (rows from before S21: platform). Without this, a client
    # naming the platform's profile URL could create outside the tier-0 IP limit and complete as tier 0.
    if item.get("tier", "platform") != ctx.tier:
        raise UcpError(404, "not_found", "No encontramos ese checkout.")
    return item


def _charge(ctx: Ctx, item: dict[str, Any]) -> Charge | None:
    return ctx.deps.repo.head(ctx.shop.shop, item["orderId"]) if item.get("orderId") else None


def _draft_input(
    ctx: Ctx,
    lines: list[tuple[str, int]],
    address: dict[str, Any] | None,
    mail: str | None,
    ships: bool,
    updating: bool = False,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "lineItems": [{"variantId": v, "quantity": q} for v, q in lines],
        "presentmentCurrencyCode": "MXN",
        "tags": ["ar2p-agent"],
    }
    # Nothing ships: no fee. A new draft gets no shipping line; an update sets a $0 one, because leaving it
    # out keeps the old fee and clearing it with null isn't documented (Q-UCP-NO-SHIPPING).
    if ships or updating:
        shipping = shopify.cents(ctx.shop.agent_shipping) if ships else 0  # validates the merchant's setting
        out["shippingLine"] = {
            "title": "Envío",
            "priceWithCurrency": {"amount": str(Decimal(shipping).scaleb(-2)), "currencyCode": "MXN"},
        }
    if address:
        out["shippingAddress"] = address
    if mail:
        out["email"] = mail
    return out


def _check_draft(draft: shopify.Draft) -> None:
    if draft.currency != "MXN" or not 0 < draft.total <= 100_000_000:
        raise BusinessError("payment_failed", "CoDi solo cobra en MXN, hasta $1,000,000.00.", "unrecoverable")


def _sellable(admin: Any, lines: list[tuple[str, int]]) -> bool:
    """Refuse unsellable lines; True if any line needs shipping."""
    ok = shopify.sellable_variants(admin, [v for v, _ in lines])
    for i, (v, _) in enumerate(lines):
        if v not in ok:
            raise BusinessError(
                "item_unavailable", "Ese producto no está disponible.", path=f"$.line_items[{i}]"
            )
    return any(ok[v] for v, _ in lines)


def create(ctx: Ctx, body: dict[str, Any]) -> dict[str, Any]:
    lines, address, mail = parse_lines(body), parse_address(body), email(body)
    admin = ctx.deps.admin_for(ctx.shop)
    ships = _sellable(admin, lines)
    info = shopify.shop_info(admin)
    if info.currency != "MXN" or info.receipt_terms_id is None:
        raise BusinessError(
            "store_not_configured", "Esta tienda no puede vender con CoDi ahora.", "unrecoverable"
        )
    terms = {"paymentTerms": {"paymentTermsTemplateId": info.receipt_terms_id}}
    draft = shopify.create_draft(admin, _draft_input(ctx, lines, address, mail, ships) | terms)
    _check_draft(draft)
    now, checkout_id = ctx.deps.now(), ctx.new_id()
    links = [{"type": t, "url": u} for t, u in info.links]
    item = {
        "checkoutId": checkout_id,
        "shop": ctx.shop.shop,
        "draftOrderId": draft.gid,
        "snapshot": snapshot(draft, links, ships),
        "ready": address is not None,
        "ships": ships,
        "tier": ctx.tier,
        "createdAt": now.isoformat(),
    }
    ctx.store.create(item, now + SESSION_TTL)
    logger.info(
        "Checkout created",
        extra={
            "event": "ucp.checkout_created",
            "checkoutId": checkout_id,
            "shop": ctx.shop.shop,
            "total": draft.total,
        },
    )
    return render(ctx, ctx.store.get(checkout_id) or item, None)


def update(ctx: Ctx, checkout_id: str, body: dict[str, Any]) -> dict[str, Any]:
    item = _load(ctx, checkout_id)
    if item.get("jti") or item.get("orderId"):
        raise UcpError(409, "checkout_locked", "El pago ya empezó; este checkout no se puede cambiar.")
    if ctx.deps.now() >= datetime.fromisoformat(item["expiresAt"]):
        raise BusinessError("checkout_expired", "Este checkout venció; crea uno nuevo.", "unrecoverable")
    lines, address, mail = parse_lines(body), parse_address(body), email(body)
    if not ctx.store.lock_update(checkout_id, ctx.deps.now()):
        raise UcpError(409, "checkout_locked", "El pago ya empezó o hay otro cambio en curso.")
    admin = ctx.deps.admin_for(ctx.shop)
    ships = _sellable(admin, lines)
    draft_input = _draft_input(ctx, lines, address, mail, ships, updating=True)
    draft = shopify.update_draft(admin, item["draftOrderId"], draft_input)
    _check_draft(draft)
    links = json.loads(item["snapshot"])["links"]
    ready = bool(item.get("ready")) or bool(address)
    if not ctx.store.save_snapshot(checkout_id, snapshot(draft, links, ships), ready, ships):
        raise UcpError(409, "checkout_locked", "El pago ya empezó; este checkout no se puede cambiar.")
    return render(ctx, _load(ctx, checkout_id), None)


def get(ctx: Ctx, checkout_id: str) -> dict[str, Any]:
    item = _load(ctx, checkout_id)
    return render(ctx, item, _charge(ctx, item))


def complete(ctx: Ctx, checkout_id: str, body: dict[str, Any]) -> dict[str, Any]:
    item = _load(ctx, checkout_id)
    charge = _charge(ctx, item)
    now = ctx.deps.now()
    if charge is not None and (
        charge.state not in (State.CREATED, State.EXPIRED)
        or (charge.state is State.CREATED and ctx.deps.repo.push_in_flight(charge.charge_id, now))
    ):
        return render(ctx, item, charge)  # a repeat: same status, same Action, nothing sent
    status, _, _ = _state(ctx, item, charge)
    if status in ("canceled", "complete_in_progress") or (status == "incomplete" and charge is None):
        return render(ctx, item, charge)  # nothing to complete yet (or any more); the status says why
    try:
        return _complete(ctx, item, charge, body)
    except (AuthError, BusinessError) as e:
        if isinstance(e, BusinessError):
            refusal, reason = e.message, e.message["code"]
        else:
            content = f"Autorización de compra no válida ({e.reason})."
            refusal, reason = msg("payment_failed", content, "recoverable", f"$.{MANDATE_EXT}"), e.reason
        logger.warning(
            "Complete refused",
            extra={"event": "ucp.complete_refused", "checkoutId": checkout_id, "shop": ctx.shop.shop,
                   "reason": reason},
        )  # fmt: skip
        return render(ctx, ctx.store.get(checkout_id) or item, _charge(ctx, item), [refusal])


def _authorize(ctx: Ctx, item: dict[str, Any], body: dict[str, Any], phone: str, total: int) -> Authorization:
    if ctx.tier == "open":
        # No mandate: the payer's bank approval is the consent (handler spec, "Bind"). A fresh request id per
        # complete; the Charge FSM still allows one open push per checkout.
        if total > open_max_centavos():
            raise BusinessError("payment_failed", "Este total necesita un agente con reglas de gasto (AR2P).",
                                "unrecoverable")  # fmt: skip
        return Authorization(mandate_id="", jti="t0_" + uuid.uuid4().hex, amount=total)
    if ctx.platform is None:
        raise BusinessError("payment_failed", "Esta tienda no puede cobrar con CoDi ahora.", "unrecoverable")
    ext = body.get(MANDATE_EXT)
    token = ext.get("authorization") if isinstance(ext, dict) else None
    return verify(
        token,
        ctx.platform,
        handler_id=ctx.handler_id,
        checkout_id=item["checkoutId"],
        amount=total,
        phone10=phone,
        now=ctx.deps.now(),
    )


# Order: the narrowest key first, so a refused checkout or phone doesn't spend the shop's hourly budget.
_TIER0 = (
    (limits.CHECKOUT_TOTAL, "checkout", "checkout"),
    (limits.PHONE_10M, "phone", "celular"),
    (limits.PHONE_DAY, "phone", "celular"),
    (limits.SHOP_HOUR, "shop", "tienda"),
)


def _tier0_limits(ctx: Ctx, checkout_id: str, phone: str) -> None:
    """Count this push attempt against every tier-0 limit (S21). Refuse on the first one that is full, or
    if the counter store fails (fail closed). Phones are keyed by HMAC, never stored."""
    subjects = {"checkout": checkout_id, "phone": phone, "shop": ctx.shop.shop}
    now = ctx.deps.now()
    for lim, subject, what in _TIER0:
        try:
            allowed = ctx.limiter is not None and ctx.limiter.hit(lim, subjects[subject], now)
        except limits.LimitUnavailable as e:
            logger.error("Tier-0 limit store failed; push refused",
                         extra={"event": "ucp.tier0.limit_unavailable", "shop": ctx.shop.shop,
                                "reason": str(e)})  # fmt: skip
            raise BusinessError("payment_failed", TIER0_UNAVAILABLE, path="$.payment") from None
        if ctx.limiter is None:
            raise BusinessError("payment_failed", TIER0_UNAVAILABLE, path="$.payment")
        if not allowed:
            logger.warning("Tier-0 limit reached", extra={"event": "ucp.tier0.refused", "reason": lim.name,
                           "shop": ctx.shop.shop, "checkoutId": checkout_id,
                           "phone": mask_phone(phone)})  # fmt: skip
            if lim is limits.CHECKOUT_TOTAL:  # no window resets it: this checkout is done
                raise BusinessError("rate_limited", TIER0_CHECKOUT_DONE, "unrecoverable", "$.payment")
            raise BusinessError("rate_limited", TIER0_LIMITED.format(what=what), path="$.payment")


def _complete(ctx: Ctx, item: dict[str, Any], charge: Charge | None, body: dict[str, Any]) -> dict[str, Any]:
    deps, shop, checkout_id = ctx.deps, ctx.shop, item["checkoutId"]
    admin = deps.admin_for(shop)
    phone = instrument_phone(ctx, body)
    draft = shopify.get_draft(
        admin, item["draftOrderId"]
    )  # Shopify's total, not the snapshot, not the agent's
    if draft is None:
        raise BusinessError(
            "not_found", "El pedido borrador ya no existe; crea un nuevo checkout.", "unrecoverable"
        )
    if payment.self_test_blocks(shop, draft.total):
        # Prod, before the draft is completed: no order, no push for a shop that hasn't passed its self-test.
        raise BusinessError("store_not_configured", "Esta tienda aún no termina su configuración de CoDi.",
                            "unrecoverable")  # fmt: skip
    auth = _authorize(ctx, item, body, phone, draft.total)
    if charge is not None and charge.state is State.EXPIRED and auth.jti == item.get("jti"):
        raise AuthError("AUTH_REPLAYED")  # a new CoDi request needs a new authorization
    if ctx.tier == "open":
        _tier0_limits(ctx, checkout_id, phone)  # before any order or push: a refusal leaves nothing behind

    if not item.get("orderId"):
        if reason := payment.guard_refuses(deps, shop, draft.total, phone):
            # Before the draft becomes an order: a push the client will refuse must not leave an unpaid order.
            logger.warning("Push would be refused; no order placed", extra={"event": "ucp.guard_refused",
                           "checkoutId": checkout_id, "shop": shop.shop, "reason": reason})  # fmt: skip
            refusal = (
                GUARD_REFUSED_MSG
                if reason == "guard_refused"
                else "Esta tienda no puede cobrar con CoDi ahora."
            )
            raise BusinessError("payment_failed", refusal,
                                "unrecoverable")  # fmt: skip
        if not draft.pays_on_receipt:  # completing without terms would mark the order paid (S4): never
            raise BusinessError(
                "store_not_configured", "Esta tienda no puede cobrar con CoDi ahora.", "unrecoverable"
            )
        if not ctx.store.claim_complete(checkout_id, auth.jti, deps.now()):
            return render(ctx, ctx.store.get(checkout_id) or item, None)  # another call is completing it
        placed = draft.order or shopify.complete_draft(admin, draft.gid)  # re-read: completes at most once
        ctx.store.set_order(checkout_id, placed.order_id, placed.name, placed.url)
        item = ctx.store.get(checkout_id) or item
        logger.info(
            "Draft completed",
            extra={
                "event": "ucp.order_created",
                "checkoutId": checkout_id,
                "shop": shop.shop,
                "orderId": placed.order_id,
            },
        )

    order_id = item["orderId"]
    order = admin.order(order_id)
    if (
        order is None
        or order.cancelled
        or order.financial_status != "PENDING"
        or payment.centavos_or_none(order.outstanding) != auth.amount
        or order.currency != "MXN"
    ):
        logger.error(
            "Agent order not payable as authorized",
            extra={
                "event": "ucp.order_mismatch",
                "checkoutId": checkout_id,
                "shop": shop.shop,
                "orderId": order_id,
            },
        )
        raise BusinessError(
            "payment_failed", "El total del pedido cambió; crea un nuevo checkout.", "unrecoverable"
        )

    last4 = "XX" + phone[-2:]
    replacing = item.get("jti") if charge is not None and charge.state is State.EXPIRED else None
    if not ctx.store.set_request(checkout_id, auth.jti, last4, replacing):
        return render(ctx, ctx.store.get(checkout_id) or item, _charge(ctx, item))  # a racing resend won
    if charge is None:
        charge = deps.repo.create(
            Charge(
                charge_id=uuid.uuid4().hex,
                shop=shop.shop,
                order_id=order_id,
                amount_centavos=auth.amount,
                created_at=deps.now(),
                num_ref=deps.repo.next_num_ref(shop.shop),
            )
        )  # idempotent per order: a racing call gets the same charge back
    elif charge.state is State.EXPIRED:
        charge = deps.repo.resend(charge.charge_id, uuid.uuid4().hex, deps.now())
    if ctx.time_left() < PUSH_BUDGET:
        # Shopify was slow: a push started now could be cut off mid-call by the Lambda timeout and become
        # uncertain. Leave the charge CREATED; the status says "try again" and the next complete pushes it.
        logger.warning("Push deferred: not enough time left", extra={"event": "ucp.push_deferred",
                       "checkoutId": checkout_id, "chargeId": charge.charge_id})  # fmt: skip
        return render(ctx, ctx.store.get(checkout_id) or item, _charge(ctx, item))
    if ctx.tier == "open":
        worker.metrics.add_metric(name="Tier0Pushes", unit=MetricUnit.Count, value=1)
        logger.info("Tier-0 push", extra={"event": "ucp.tier0.push", "shop": shop.shop,
                    "checkoutId": checkout_id, "chargeId": charge.charge_id,
                    "phone": mask_phone(phone)})  # fmt: skip
    try:
        # The phone is the verified instrument's, never the order's; agent orders always push (no autoSend).
        payment.push_charge(
            deps,
            dataclasses.replace(shop, auto_send=True),
            dataclasses.replace(order, phones=(phone,)),
            charge.charge_id,
            rate_limit=ctx.tier != "open",  # tier 0 counted this attempt in _tier0_limits
        )
    except (payment.RetryLater, ChargeError) as e:
        logger.warning(
            "Push not sent now",
            extra={
                "event": "ucp.push_deferred",
                "checkoutId": checkout_id,
                "chargeId": charge.charge_id,
                "reason": type(e).__name__,
            },
        )
    logger.info(
        "Complete processed",
        extra={
            "event": "ucp.complete",
            "checkoutId": checkout_id,
            "chargeId": charge.charge_id,
            "shop": shop.shop,
            "phone": mask_phone(phone),
        },
    )
    item = ctx.store.get(checkout_id) or item
    return render(ctx, item, _charge(ctx, item))
