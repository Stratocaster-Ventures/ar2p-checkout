"""DynamoDB persistence for Charges (docs/architecture.md §5, §6, §7).

Every transition is a conditional update on `state` + `version`: of two writers racing from the same read,
exactly one wins and the other gets `ConcurrentUpdate` (re-read and retry; a retried duplicate is a no-op).

Order-level invariants live on one "order head" item in the Charges table, keyed `order#{shop}#{orderId}`:
`headChargeId` (the only charge that may still be pushed: at most one REQUESTED per order) and `settledBy`
(the one charge allowed to mark the order paid).
"""

from __future__ import annotations

import dataclasses
import os
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Any, NamedTuple

import boto3
from botocore.exceptions import ClientError

from ar2p_checkout.charges import fsm
from ar2p_checkout.charges.fsm import Charge, ChargeError, Claim, Decision, Event, OrderStatus, State

NUM_REF_MOD = 10**7
SETTLE_LEASE = timedelta(seconds=60)
# Longer than the Pey client's whole create deadline (20 s) plus a Lambda timeout, so a live push is never
# mistaken for a dead one (ADR 008).
PUSH_LEASE = timedelta(seconds=90)
_DATES = {"created_at", "requested_at", "expires_at", "paid_at", "settled_at"}


class ConcurrentUpdate(ChargeError):
    """Someone else changed the charge (or order head) since we read it. Re-read and retry."""


class ChargeNotFound(ChargeError):
    pass


class PushClaim(StrEnum):
    """Result of `claim_push` (ADR 008)."""

    GO = "GO"  # this worker may call POST /codi/pn for the charge's current attempt
    IN_FLIGHT = "IN_FLIGHT"  # another worker is pushing right now: retry later
    UNCERTAIN = "UNCERTAIN"  # an earlier push of this attempt never recorded its outcome: never push again


class Applied(NamedTuple):
    charge: Charge
    changed: bool  # False: the event was a replay, nothing written


def _camel(name: str) -> str:
    head, *rest = name.split("_")
    return head + "".join(w.title() for w in rest)


_FIELDS = {f.name: _camel(f.name) for f in dataclasses.fields(Charge)}
_ATTRS = {v: k for k, v in _FIELDS.items()}


def _dump(name: str, value: Any) -> Any:
    if isinstance(value, datetime):
        return _utc(value).isoformat()  # one offset, so stored strings sort chronologically (byStateDue)
    return str(value) if name == "state" else value


def _utc(t: datetime) -> datetime:
    if t.tzinfo is None:
        raise ValueError("datetimes must be timezone-aware")
    return t.astimezone(UTC)


def _to_item(c: Charge) -> dict[str, Any]:
    return {_FIELDS[k]: _dump(k, v) for k, v in dataclasses.asdict(c).items() if v is not None}


def _from_item(item: dict[str, Any]) -> Charge:
    kw: dict[str, Any] = {}
    for attr, v in item.items():
        name = _ATTRS.get(attr)
        if name is None:
            continue  # attributes owned by other code (phoneEnc, concept, kind, orderKey…)
        if name in _DATES:
            v = datetime.fromisoformat(v)
        elif name == "state":
            v = State(v)
        elif isinstance(v, Decimal):  # DynamoDB numbers come back as Decimal; ours are all ints
            v = int(v)
        kw[name] = v
    return Charge(**kw)


def _order_key(shop: str, order_id: str) -> str:
    return f"order#{shop}#{order_id}"


def _is_conditional_failure(e: ClientError) -> bool:
    return e.response["Error"]["Code"] in {"ConditionalCheckFailedException", "TransactionCanceledException"}


class ChargeRepository:
    def __init__(
        self, charges_table: str | None = None, shops_table: str | None = None, dynamodb: Any = None
    ) -> None:
        # Local runs point boto3 at DynamoDB Local with AWS_ENDPOINT_URL_DYNAMODB; no custom endpoint knob.
        ddb = dynamodb or boto3.resource("dynamodb")
        self._charges = ddb.Table(charges_table or os.environ["CHARGES_TABLE"])
        self._shops = ddb.Table(shops_table or os.environ["SHOPS_TABLE"])
        self._client = ddb.meta.client

    # ---- reads -------------------------------------------------------------------------------------------

    def get(self, charge_id: str) -> Charge:
        item = self._charges.get_item(Key={"chargeId": charge_id}, ConsistentRead=True).get("Item")
        if item is None or "state" not in item:
            raise ChargeNotFound(charge_id)
        return _from_item(item)

    def _head_item(self, shop: str, order_id: str) -> dict[str, Any] | None:
        key = {"chargeId": _order_key(shop, order_id)}
        item: dict[str, Any] | None = self._charges.get_item(Key=key, ConsistentRead=True).get("Item")
        return item

    def head(self, shop: str, order_id: str) -> Charge | None:
        """The order's current charge (the latest one created), or None if the order has none."""
        item = self._head_item(shop, order_id)
        return self.get(item["headChargeId"]) if item else None

    # ---- writes ------------------------------------------------------------------------------------------

    def create(self, charge: Charge) -> Charge:
        """Store the order's first charge. Idempotent per shop+order: a repeat returns the existing head."""
        if charge.state is not State.CREATED or charge.version != 0:
            raise ValueError("create() takes a fresh CREATED charge")
        item = {**_to_item(charge), "orderKey": f"{charge.shop}#{charge.order_id}"}
        try:
            self._client.transact_write_items(
                TransactItems=[
                    {
                        "Put": {
                            "TableName": self._charges.name,
                            "Item": {
                                "chargeId": _order_key(charge.shop, charge.order_id),
                                "headChargeId": charge.charge_id,
                            },
                            "ConditionExpression": "attribute_not_exists(chargeId)",
                        }
                    },
                    {
                        "Put": {
                            "TableName": self._charges.name,
                            "Item": item,
                            "ConditionExpression": "attribute_not_exists(chargeId)",
                        }
                    },
                ]
            )
        except ClientError as e:
            if not _is_conditional_failure(e):
                raise
            existing = self.head(charge.shop, charge.order_id)
            if existing is None:
                raise ConcurrentUpdate(charge.charge_id) from e
            return existing
        return charge

    def _update(self, old: Charge, new: Charge) -> dict[str, Any]:
        """Conditional UpdateItem of the changed fields, guarded on old state + version."""
        before, after = _to_item(old), _to_item(new)
        changed = {k: v for k, v in after.items() if before.get(k) != v}
        removed = [k for k in before if k not in after]
        names = {f"#{k}": k for k in [*changed, *removed, "state", "version"]}
        values = {f":{k}": v for k, v in changed.items()} | {
            ":old_state": before["state"],
            ":old_version": before["version"],
        }
        expr = "SET " + ", ".join(f"#{k} = :{k}" for k in changed)
        if removed:
            expr += " REMOVE " + ", ".join(f"#{k}" for k in removed)
        return {
            "Key": {"chargeId": old.charge_id},
            "UpdateExpression": expr,
            "ConditionExpression": "#state = :old_state AND #version = :old_version",
            "ExpressionAttributeNames": names,
            "ExpressionAttributeValues": values,
        }

    def _write(self, old: Charge, new: Charge) -> None:
        try:
            self._charges.update_item(**self._update(old, new))
        except ClientError as e:
            if _is_conditional_failure(e):
                raise ConcurrentUpdate(old.charge_id) from e
            raise

    def apply(self, charge_id: str, event: Event, now: datetime, **fields: Any) -> Applied:
        """Read, run the FSM, persist. A replay writes nothing. May raise ForbiddenTransition."""
        return self._persist(self.get(charge_id), lambda c: event, now, fields)

    def record_payment(self, charge_id: str, amount_centavos: int, now: datetime) -> Applied:
        """Webhook or poll said PAID. Amount mismatch → NEEDS_ATTENTION; duplicates are no-ops."""
        return self._persist(self.get(charge_id), lambda c: fsm.payment_event(c, amount_centavos), now, {})

    def _persist(
        self, old: Charge, event_for: Callable[[Charge], Event], now: datetime, fields: dict[str, Any]
    ) -> Applied:
        new = fsm.apply(old, event_for(old), now, **fields)
        if new is old:
            return Applied(old, False)
        self._write(old, new)
        return Applied(new, True)

    def resend(self, old_charge_id: str, new_charge_id: str, now: datetime) -> Charge:
        """Replace the order's head charge with a new CREATED one, atomically (§5 resend rules)."""
        old = self.get(old_charge_id)
        old2, new = fsm.resend(old, new_charge_id, now)
        # A new push needs its own numRef (always sent; banks reject charges without one, §6).
        new = dataclasses.replace(new, num_ref=self.next_num_ref(old.shop))
        upd = self._update(old, old2)
        head_key = {"chargeId": _order_key(old.shop, old.order_id)}
        new_item = {**_to_item(new), "orderKey": f"{new.shop}#{new.order_id}"}
        try:
            self._client.transact_write_items(
                TransactItems=[
                    {"Update": {"TableName": self._charges.name, **upd}},
                    {
                        "Update": {
                            "TableName": self._charges.name,
                            "Key": head_key,
                            "UpdateExpression": "SET headChargeId = :new",
                            "ConditionExpression": "headChargeId = :old",
                            "ExpressionAttributeValues": {":new": new_charge_id, ":old": old_charge_id},
                        }
                    },
                    {
                        "Put": {
                            "TableName": self._charges.name,
                            "Item": new_item,
                            "ConditionExpression": "attribute_not_exists(chargeId)",
                        }
                    },
                ]
            )
        except ClientError as e:
            if _is_conditional_failure(e):
                raise ConcurrentUpdate(old_charge_id) from e
            raise
        return new

    def _claim(self, charge: Charge, now: datetime) -> Claim:
        """Take the order's settlement slot, leased so two workers on one charge can't both mark paid.

        shortcut: a mark-paid call slower than SETTLE_LEASE lets a second worker retry it after re-reading the
        order; upgrade to a heartbeat lease if Admin calls ever get that slow.
        """
        key = {"chargeId": _order_key(charge.shop, charge.order_id)}
        try:
            out = self._charges.update_item(
                Key=key,
                # lease as epoch seconds (a number), so the comparison is numeric, not lexicographic
                UpdateExpression="SET settledBy = :me, settleLeaseUntil = :until",
                ConditionExpression=(
                    "attribute_not_exists(settledBy) OR (settledBy = :me AND settleLeaseUntil < :now)"
                ),
                ExpressionAttributeValues={
                    ":me": charge.charge_id,
                    ":now": int(_utc(now).timestamp()),
                    ":until": int((_utc(now) + SETTLE_LEASE).timestamp()),
                },
                ReturnValues="ALL_OLD",
            )
            # MINE only if an earlier attempt of ours got as far as calling mark_paid; otherwise the order's
            # current status is not our doing, so judge it as a fresh claim
            attempted = out.get("Attributes", {}).get("markAttemptedBy") == charge.charge_id
            return Claim.MINE if attempted else Claim.NEW
        except ClientError as e:
            if not _is_conditional_failure(e):
                raise
        item = self._head_item(charge.shop, charge.order_id) or {}
        if item.get("settledBy") == charge.charge_id:
            raise ConcurrentUpdate(f"{charge.charge_id}: another worker is settling it")
        return Claim.OTHER

    def settle(
        self,
        charge_id: str,
        now: datetime,
        read_order_status: Callable[[Charge], OrderStatus],
        mark_paid: Callable[[Charge], None],
    ) -> Charge:
        """PAID → SETTLED (calling `mark_paid` at most once per order) or → NEEDS_ATTENTION.

        Safe to call repeatedly: once past PAID it returns the charge untouched. A concurrent call on the
        same charge raises ConcurrentUpdate. If `mark_paid` raises, the charge stays PAID holding the order's
        claim, and a call after SETTLE_LEASE retries it (re-reading the order first).
        """
        charge = self.get(charge_id)
        if charge.state in (State.SETTLED, State.NEEDS_ATTENTION, State.REFUNDED_MANUAL):
            return charge
        if charge.state is not State.PAID:
            raise fsm.ForbiddenTransition(charge.state, Event.ORDER_MARKED_PAID)
        claim = self._claim(charge, now)  # before reading the order: only the lease holder reads and marks it
        decision = fsm.settlement_decision(claim, read_order_status(charge))
        if decision is Decision.MARK_PAID:
            self._charges.update_item(
                Key={"chargeId": _order_key(charge.shop, charge.order_id)},
                UpdateExpression="SET markAttemptedBy = :me",
                ConditionExpression="settledBy = :me",
                ExpressionAttributeValues={":me": charge.charge_id},
            )
            mark_paid(charge)
        event = (
            Event.ORDER_ALREADY_CLOSED if decision is Decision.NEEDS_ATTENTION else Event.ORDER_MARKED_PAID
        )
        return self.apply(charge_id, event, now).charge

    def claim_push(self, charge: Charge, now: datetime) -> PushClaim:
        """Record the intent to push `charge.attempt` before calling Pey, with a lease (ADR 008).

        `pushAttempt` is the attempt number a worker started pushing. A clean 429/503 bumps `attempt`, so the
        next attempt claims afresh. The same attempt claimed again after the lease means a worker died between
        Pey and our write: the push may exist, so the answer is UNCERTAIN, never a second push.
        """
        until = int((_utc(now) + PUSH_LEASE).timestamp())
        try:
            self._charges.update_item(
                Key={"chargeId": charge.charge_id},
                UpdateExpression="SET pushAttempt = :a, pushLeaseUntil = :until",
                ConditionExpression=(
                    "#state = :created AND #version = :v AND "
                    "(attribute_not_exists(pushAttempt) OR pushAttempt < :a)"
                ),
                ExpressionAttributeNames={"#state": "state", "#version": "version"},
                ExpressionAttributeValues={
                    ":a": charge.attempt,
                    ":until": until,
                    ":created": State.CREATED.value,
                    ":v": charge.version,
                },
                ReturnValuesOnConditionCheckFailure="ALL_OLD",
            )
        except ClientError as e:
            if not _is_conditional_failure(e):
                raise
            old = e.response.get("Item") or {}
            if old.get("state", {}).get("S") != State.CREATED.value or str(
                old.get("version", {}).get("N")
            ) != str(charge.version):
                raise ConcurrentUpdate(charge.charge_id) from e
            lease = int(old.get("pushLeaseUntil", {}).get("N", "0"))
            return PushClaim.IN_FLIGHT if lease >= int(_utc(now).timestamp()) else PushClaim.UNCERTAIN
        return PushClaim.GO

    def push_in_flight(self, charge_id: str, now: datetime) -> bool:
        """True while a worker's push-intent lease on this charge's current attempt is live (ADR 008).

        A clean 429/503 bumps `attempt` past `pushAttempt`: that push is over, whatever the lease says.
        """
        item = self._charges.get_item(Key={"chargeId": charge_id}, ConsistentRead=True).get("Item") or {}
        if "pushAttempt" not in item or int(item["pushAttempt"]) < int(item.get("attempt", 0)):
            return False
        return int(item.get("pushLeaseUntil", 0)) >= int(_utc(now).timestamp())

    def by_txn(self, transaction_id: str) -> Charge | None:
        """The charge holding a Pey `transactionId` (GSI `byTxn`, eventually consistent)."""
        out = self._charges.query(
            IndexName="byTxn",
            KeyConditionExpression="peyTransactionId = :t",
            ExpressionAttributeValues={":t": transaction_id},
            Limit=1,
        )
        items = out.get("Items", [])
        return self.get(str(items[0]["chargeId"])) if items else None

    def due(self, state: State, before: datetime, limit: int = 100) -> list[Charge]:
        """Charges in `state` whose `expiresAt` is before `before` (sparse GSI `byStateDue`, oldest first)."""
        out = self._charges.query(
            IndexName="byStateDue",
            KeyConditionExpression="#s = :s AND expiresAt < :t",
            ExpressionAttributeNames={"#s": "state"},
            ExpressionAttributeValues={":s": state.value, ":t": _utc(before).isoformat()},
            Limit=limit,
        )
        return [_from_item(i) for i in out.get("Items", [])]

    def next_num_ref(self, shop: str) -> int:
        """Per-shop numRef: atomic counter `Shops.numRefSeq`, mod 10^7, never 0 (§6). The shop must exist."""
        while True:
            out = self._shops.update_item(
                Key={"shop": shop},
                UpdateExpression="ADD numRefSeq :one",
                ConditionExpression="attribute_exists(shop)",
                ExpressionAttributeValues={":one": 1},
                ReturnValues="UPDATED_NEW",
            )
            n = int(out["Attributes"]["numRefSeq"]) % NUM_REF_MOD
            if n:
                return n
