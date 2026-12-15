"""Checkout path: orders/create → Charge → POST /codi/pn → payment (webhook or poll) → orderMarkAsPaid.

Pure orchestration over injected dependencies (`Deps`), so unit tests, the local e2e run and the Lambda share
the same code. Every step is safe to run twice: the charge FSM writes conditionally on state + version, the
push-intent lease stops a second push (ADR 008), and `ChargeRepository.settle` calls `orderMarkAsPaid` at
most once per order. Spec: docs/features/codi-checkout-payment.md.
"""

from __future__ import annotations

import contextlib
import os
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Protocol

from aws_lambda_powertools import Logger

from ar2p.money import from_centavos, to_centavos
from ar2p.pey import (
    PeyClient,
    PeyError,
    PeyGuardError,
    PeyInvalidState,
    PeyOutcomeUnknown,
    PeyRetryable,
)
from ar2p.phone import mask_phone, normalize_phone
from ar2p_checkout.charges import Charge, ChargeRepository, ConcurrentUpdate, Event, OrderStatus, State
from ar2p_checkout.charges.fsm import EXPIRY_GRACE
from ar2p_checkout.charges.repository import PushClaim
from ar2p_checkout.shop_tokens import ShopNotActiveError
from ar2p_checkout.shopify_admin import Order, ShopifyAdmin
from ar2p_checkout.shops import Shop, ShopNotFound, ShopStore
from ar2p_checkout.ucp import limits

logger = Logger(service="worker", child=True)

# Statuses in which the order still waits for our payment (shopify.dev OrderDisplayFinancialStatus 2026-10).
_OPEN_STATUSES = frozenset({"PENDING", "PARTIALLY_PAID"})
STUCK_PAID_AFTER = timedelta(minutes=2)


SELF_TEST_FREE_CENTAVOS = 1  # what a shop may charge before its $0.01 self-test passes (in prod)


def self_test_blocks(shop: Shop, centavos: int) -> bool:
    """Prod only: no real amount before the shop's $0.01 self-test passed (US-05, merchant-onboarding.md).

    Outside prod there is deliberately no gate: the client is capped at 0.01 MXN (`peyLive`, ADR 010) or
    talks to a Pey double that moves no money (ADR 011)."""
    prod = os.environ.get("STAGE") == "prod"
    return prod and not shop.self_test_passed and centavos > SELF_TEST_FREE_CENTAVOS


def open_payers() -> bool:
    """`-c openPayers=true` on a non-prod live-Pey stack (ADR 015): any payer phone, still 0.01 MXN."""
    return os.environ.get("OPEN_PAYERS") == "1" and os.environ.get("STAGE") != "prod"


# Open payers, storefront path (ADR 015). Narrowest first: a refused phone doesn't spend the shop's budget.
# PHONE_10M is the tier-0 counter too, so a phone gets 3 pushes per 10 min across both paths.
_OPEN_PAYER_LIMITS = (
    (limits.PHONE_10M, "phone"),
    (limits.OPEN_PHONE_DAY, "phone"),
    (limits.OPEN_SHOP_DAY, "shop"),
)


def _open_payer_refusal(deps: Deps, shop: Shop, phone: str) -> str | None:
    """Count this push against the open-payer limits: `rate_limited`, `limit_unavailable` or None (go)."""
    if deps.limiter is None:
        return "limit_unavailable"  # fail closed
    subjects = {"phone": phone, "shop": shop.shop}
    now = deps.now()
    try:
        for lim, subject in _OPEN_PAYER_LIMITS:
            if not deps.limiter.hit(lim, subjects[subject], now):
                return "rate_limited"
    except limits.LimitUnavailable:
        return "limit_unavailable"
    return None


def guard_refuses(deps: Deps, shop: Shop, centavos: int, phone: str) -> str | None:
    """Why the shop's own client would refuse this push (`pey_not_configured`, `guard_refused`), or None.

    The agent path asks before it turns a draft into an order, so a refused push leaves no unpaid order
    behind (readiness F2). The client's own guards run: the cap and allowlist never get a second copy."""
    phone = normalize_phone(phone)
    try:
        pey = deps.pey_for(shop, payer=phone)
    except ShopNotFound:
        return "pey_not_configured"
    except PeyGuardError:
        return "guard_refused"
    try:
        # shortcut: PeyClient's guards are private; switch when `ar2p` exposes a public dry-run check.
        pey._guard_amount(centavos)
        pey._guard_phone(phone)
    except PeyGuardError:
        return "guard_refused"
    finally:
        pey.close()
    return None


class RetryLater(Exception):
    """Not an error: the work can't happen yet (push in flight, lease held). The SQS message is retried."""


class PeyFor(Protocol):
    """The shop's client; `payer` is the phone it will charge (the allowlist under open payers, ADR 015)."""

    def __call__(self, shop: Shop, payer: str | None = None) -> PeyClient: ...


@dataclass
class Deps:
    repo: ChargeRepository
    shops: ShopStore
    pey_for: PeyFor
    admin_for: Callable[[Shop], ShopifyAdmin]
    schedule_expiry: Callable[[Charge], None]  # one-time check at expires_at + 30 s; failures are tolerated
    needs_attention: Callable[[Charge], None]  # metric `ChargeNeedsAttention` + error log
    now: Callable[[], datetime]
    limiter: limits.Limiter | None = None  # open-payer counters (ADR 015); None refuses under open payers


def _log(charge: Charge, event: str, msg: str, level: str = "info", **extra: Any) -> None:
    getattr(logger, level)(
        msg,
        extra={"event": event, "chargeId": charge.charge_id, "shop": charge.shop, "state": charge.state}
        | extra,
    )


def _pick_phone(order: Order) -> tuple[str | None, str | None]:
    """(normalized phone, None) or (None, error): first valid phone in priority order."""
    for raw in order.phones:
        try:
            return normalize_phone(raw), None
        except (TypeError, ValueError):
            continue
    return None, ("phone_invalid" if order.phones else "phone_missing")


def _transitioned(deps: Deps, before: State, after: Charge) -> None:
    if after.state is State.NEEDS_ATTENTION and before is not State.NEEDS_ATTENTION:
        deps.needs_attention(after)


# ---- orders/create -----------------------------------------------------------------------------------------


def start_charge(deps: Deps, shop_domain: str, order_id: str, payload_gateways: list[str] | None) -> None:
    """Handle `orders/create`: create the order's one Charge and push it, at most once."""
    shop = deps.shops.get(shop_domain)
    if shop.status != "ACTIVE":
        logger.info("Shop not active; order ignored", extra={"event": "order.ignored", "shop": shop_domain})
        return
    if payload_gateways is not None and shop.manual_method_name not in payload_gateways:
        return  # not a CoDi order: no Admin call at all
    order = deps.admin_for(shop).order(order_id)
    ctx = {"event": "order.ignored", "shop": shop_domain, "orderId": order_id}
    if order is None or shop.manual_method_name not in order.gateways:
        logger.info("Order not paid with CoDi", extra=ctx)
        return
    if order.cancelled or order.financial_status not in _OPEN_STATUSES:
        logger.info("Order not awaiting payment", extra=ctx | {"financialStatus": order.financial_status})
        return
    try:
        centavos = to_centavos(order.outstanding, order.currency)
    except (TypeError, ValueError):
        # Non-MXN or out of Pey's range: the Charge model can't hold it. The merchant sees no CoDi request.
        logger.error("Order amount or currency not payable by CoDi", extra=ctx | {"currency": order.currency})
        return

    now = deps.now()
    existing = deps.repo.head(shop.shop, order_id)
    if existing is not None:  # a redelivery: don't spend another numRef
        push_charge(deps, shop, order, existing.charge_id)
        return
    charge = deps.repo.create(
        Charge(
            charge_id=uuid.uuid4().hex,
            shop=shop.shop,
            order_id=order_id,
            amount_centavos=centavos,
            created_at=now,
            num_ref=deps.repo.next_num_ref(shop.shop),
        )
    )  # idempotent per order: a redelivery gets the existing charge back
    push_charge(deps, shop, order, charge.charge_id)


def push_charge(deps: Deps, shop: Shop, order: Order, charge_id: str, *, rate_limit: bool = True) -> None:
    """Push the charge's CoDi request, at most once. `rate_limit=False`: the caller already counted this
    attempt (tier 0, `ucp.checkouts`), so the open-payer limits don't count it twice."""
    charge = deps.repo.get(charge_id)
    if charge.state is not State.CREATED:
        return  # already pushed, failed or settled: a replay
    if self_test_blocks(shop, charge.amount_centavos):
        # Before any client, intent or push: the merchant hasn't proven their key with the $0.01 self-test.
        failed = deps.repo.apply(
            charge_id, Event.PUSH_REJECTED, deps.now(), error="self_test_required"
        ).charge
        _log(failed, "charge.failed", "Self-test not passed; real amounts blocked", "warning",
             reason="self_test_required")  # fmt: skip
        return
    if not shop.auto_send:
        _log(charge, "charge.waiting_phone", "autoSend off; waiting for the buyer")
        return
    phone, phone_error = _pick_phone(order)
    if phone is None:
        # No push. FAILED with the reason, so the merchant sees it (ADR 008 §phone; Q-PHONE-FAILED).
        failed = deps.repo.apply(charge_id, Event.PUSH_REJECTED, deps.now(), error=phone_error).charge
        _log(failed, "charge.failed", "No valid phone on the order", "warning", reason=phone_error)
        return
    if rate_limit and open_payers() and (refusal := _open_payer_refusal(deps, shop, phone)):
        # Before any client or push intent: a phone or shop over its open-payer budget gets no push.
        failed = deps.repo.apply(charge_id, Event.PUSH_REJECTED, deps.now(), error=refusal).charge
        _log(failed, "charge.failed", "Open-payer limit refused the push", "warning", reason=refusal,
             phone=mask_phone(phone))  # fmt: skip
        return

    # Build the client first: a config error (missing key, guard) must not leave a push intent behind.
    try:
        pey = deps.pey_for(shop, payer=phone)
    except ShopNotFound:
        # No Pey key saved yet (onboarding step 1). No retry fixes this order: FAILED, visibly. A key saved
        # later works for new orders; this charge stays FAILED (merchant-onboarding.md, edge cases).
        failed = deps.repo.apply(
            charge_id, Event.PUSH_REJECTED, deps.now(), error="pey_not_configured"
        ).charge
        _log(failed, "charge.failed", "Shop has no Pey key", "warning", reason="pey_not_configured")
        return
    claim = deps.repo.claim_push(charge, deps.now())
    if claim is not PushClaim.GO:
        pey.close()
    if claim is PushClaim.IN_FLIGHT:
        raise RetryLater(f"{charge_id}: push in flight elsewhere")
    if claim is PushClaim.UNCERTAIN:
        after = deps.repo.apply(charge_id, Event.PUSH_UNCERTAIN, deps.now()).charge
        _transitioned(deps, charge.state, after)
        return

    ref = order.name.lstrip("#")
    try:
        push = pey.create_push(
            amount=from_centavos(charge.amount_centavos),
            phone=phone,
            concept=f"{shop.display_name} Pedido {ref}",
            num_ref=str(charge.num_ref),
            expiration=shop.expiration_sec,
            metadata={"chargeId": charge.charge_id, "shop": shop.shop, "ref": ref},
        )
    except PeyOutcomeUnknown as e:
        after = deps.repo.apply(charge_id, Event.PUSH_UNCERTAIN, deps.now()).charge
        _log(after, "charge.push_uncertain", "Push outcome unknown; never resent", "error", peyType=e.type)
        _transitioned(deps, charge.state, after)
        return
    except PeyRetryable as e:
        after = deps.repo.apply(charge_id, Event.PUSH_RETRYABLE, deps.now()).charge
        _log(after, "charge.push_retryable", "Pey rejected the push; retry later", "warning", peyType=e.type)
        if after.state is State.CREATED:
            raise RetryLater(f"{charge_id}: Pey {e.status}") from None
        return  # third rejection: FAILED
    except (PeyInvalidState, PeyGuardError, PeyError) as e:
        reason = getattr(e, "type", "guard_refused")
        after = deps.repo.apply(charge_id, Event.PUSH_REJECTED, deps.now(), error=str(reason)).charge
        _log(after, "charge.failed", "Pey refused the push", "error", reason=reason)
        return
    finally:
        pey.close()

    now = deps.now()
    requested = deps.repo.apply(
        charge_id,
        Event.PUSH_ACCEPTED,
        now,
        pey_transaction_id=push.transactionId,
        codi_id=push.codiId or "",  # "" = recovered by lookup after a timeout; Pey gave no codiId
        expires_at=now + timedelta(seconds=shop.expiration_sec),
    ).charge
    _log(requested, "charge.requested", "CoDi push sent", phone=mask_phone(phone))
    try:
        deps.schedule_expiry(requested)
    except Exception:
        # The 5-min sweeper is the backstop; a missing timer only delays the expiry check.
        logger.exception(
            "Expiry schedule failed", extra={"event": "charge.schedule_failed", "chargeId": charge_id}
        )


# ---- payment (webhook or poll) -----------------------------------------------------------------------------


def record_payment(
    deps: Deps,
    shop_domain: str,
    transaction_id: str,
    amount_centavos: int | None,
    charge_id: str | None,
    via: str,
) -> None:
    """A payment for `transaction_id` was seen. Match it, check the amount, then settle the order."""
    charge = deps.repo.get(charge_id) if charge_id else deps.repo.by_txn(transaction_id)
    ctx = {"event": "payment.unmatched", "shop": shop_domain, "transactionId": transaction_id}
    if charge is None or charge.shop != shop_domain:
        logger.error("Payment matches no charge of this shop", extra=ctx)
        return
    if charge.pey_transaction_id is None and charge.state is State.CREATED:
        if deps.repo.push_in_flight(charge.charge_id, deps.now()):
            # The webhook beat our own create response (sim knob 0007): wait for PUSH_ACCEPTED.
            raise RetryLater(f"{charge.charge_id}: payment before the push was recorded")
    elif charge.pey_transaction_id not in (None, transaction_id):
        ctx["chargeId"] = charge.charge_id
        logger.error("Payment transaction differs from the charge's", extra=ctx)
        return
    applied = deps.repo.record_payment(charge.charge_id, amount_centavos or 0, deps.now())
    if applied.changed:
        _log(applied.charge, "charge.paid", "Payment recorded", paidVia=via)
        _transitioned(deps, charge.state, applied.charge)
    elif applied.charge.state is State.NEEDS_ATTENTION:
        # Money arrived on a charge a human already owns (e.g. PUSH_UNCERTAIN): tell them, write nothing.
        _log(applied.charge, "charge.paid_needs_attention", "Payment on a charge needing attention", "error",
             transactionId=transaction_id, paidVia=via)  # fmt: skip
    if applied.charge.state is State.PAID:
        settle(deps, applied.charge.charge_id)


def settle(deps: Deps, charge_id: str) -> None:
    """PAID → SETTLED via `orderMarkAsPaid` (at most once per order), or NEEDS_ATTENTION."""
    charge = deps.repo.get(charge_id)
    shop = deps.shops.get(charge.shop)
    # Uninstalled mid-flight (app/uninstalled wipes the tokens) or a dead refresh token: the buyer paid but
    # we can't mark the order. NEEDS_ATTENTION hands it to a human and ends retries and sweeps (no DLQ storm).
    admin = None
    if shop.status == "ACTIVE":
        with contextlib.suppress(ShopNotActiveError):
            admin = deps.admin_for(shop)

    def read_status(c: Charge) -> OrderStatus:
        if admin is None:
            logger.error("Paid charge of a shop without a token", extra={"event": "charge.shop_inactive",
                         "chargeId": c.charge_id, "shop": c.shop, "status": shop.status})  # fmt: skip
            return OrderStatus.CANCELLED  # never ours to mark paid now
        order = admin.order(c.order_id)
        if order is None or order.cancelled:
            return OrderStatus.CANCELLED
        if order.financial_status in _OPEN_STATUSES:
            # Edited since we charged (items added/removed): marking paid would settle a different total.
            if centavos_or_none(order.outstanding) != c.amount_centavos:
                extra = {"event": "charge.total_changed", "chargeId": c.charge_id}
                logger.error("Order total changed since the charge", extra=extra)
                return OrderStatus.CANCELLED  # not ours to mark paid: a human decides
            return OrderStatus.OPEN
        # PAID, or REFUNDED/VOIDED/…: not ours to mark; the decision table sends it to a human.
        return OrderStatus.PAID if order.financial_status == "PAID" else OrderStatus.CANCELLED

    try:
        after = deps.repo.settle(
            charge_id,
            deps.now(),
            read_status,
            lambda c: admin.mark_paid(c.order_id),  # type: ignore[union-attr]
        )
    except ConcurrentUpdate as e:
        raise RetryLater(str(e)) from None
    if after.state is State.SETTLED and charge.state is State.PAID:
        _log(after, "charge.settled", "Order marked paid")
    _transitioned(deps, charge.state, after)


# ---- expiry timer, sweeper ---------------------------------------------------------------------------------


def expiry_check(deps: Deps, charge_id: str) -> None:
    """At expires_at + 30 s: poll Pey once. PAID → settle; still PENDING → EXPIRED."""
    charge = deps.repo.get(charge_id)
    if charge.state is State.PAID:
        settle(deps, charge_id)  # a settle that failed earlier
        return
    if charge.state is not State.REQUESTED or charge.pey_transaction_id is None:
        return  # paid, expired or superseded already: nothing to do
    now = deps.now()
    if charge.expires_at is None or now < charge.expires_at + EXPIRY_GRACE:
        raise RetryLater(f"{charge_id}: expiry check before expires_at + 30 s")
    shop = deps.shops.get(charge.shop)
    try:
        pey = deps.pey_for(shop) if shop.status == "ACTIVE" else None
    except ShopNotFound:  # reinstalled, but the Pey key isn't set up again yet
        pey = None
    if pey is None:
        # Uninstalled mid-flight: no Pey key, so no poll, and the uninstall also removed the webhook secret,
        # so a payment can't reach us. EXPIRED stops the timer and the sweeper; the buyer may have paid, so a
        # human checks Pey (ChargeNeedsAttention metric, same alarm).
        applied = deps.repo.apply(charge_id, Event.EXPIRY_CONFIRMED, now, error="shop_uninstalled")
        if applied.changed:
            _log(applied.charge, "charge.expired", "Shop without a Pey key; expired unconfirmed", "error")
            deps.needs_attention(applied.charge)
        return
    try:
        txn = pey.get_transaction(charge.pey_transaction_id)
    finally:
        pey.close()
    if txn.status == "PAID":
        record_payment(deps, charge.shop, txn.id, centavos_or_none(txn.amount), charge_id, via="poll")
        return
    applied = deps.repo.apply(charge_id, Event.EXPIRY_CONFIRMED, now)
    if applied.changed:
        _log(applied.charge, "charge.expired", "Push expired unpaid")


def sweep(deps: Deps) -> int:
    """5-min backstop: expiry checks for lost timers, settles charges stuck in PAID. Returns failures."""
    now = deps.now()
    failures = 0
    work = [(c, expiry_check) for c in deps.repo.due(State.REQUESTED, now - EXPIRY_GRACE)]
    stuck = [c for c in deps.repo.due(State.PAID, now + timedelta(days=365)) if _stuck(c, now)]
    work += [(c, settle) for c in stuck]
    for c, step in work:
        try:
            step(deps, c.charge_id)
        except Exception:
            failures += 1
            logger.exception("Sweep step failed", extra={"event": "sweep.failed", "chargeId": c.charge_id})
    return failures


def centavos_or_none(amount: Any) -> int | None:
    """None for anything that isn't a valid MXN amount: the FSM then sees a mismatch (NEEDS_ATTENTION)."""
    try:
        return int(to_centavos(amount))
    except (TypeError, ValueError):
        return None


def _stuck(c: Charge, now: datetime) -> bool:
    return c.paid_at is not None and now - c.paid_at > STUCK_PAID_AFTER
