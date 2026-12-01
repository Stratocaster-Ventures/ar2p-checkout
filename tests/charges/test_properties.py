"""Property: no sequence of duplicate / out-of-order / racing-in-time events settles an order twice.

Runs the real ChargeRepository on moto, so the order head, claims and conditional writes are all exercised.
"""

from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Any

import boto3
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from moto import mock_aws

from ar2p_checkout.charges import Charge, ChargeError, ChargeRepository, Event, OrderStatus, State

from .conftest import FAKE_CREDS, SHOP, create_tables

T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
AMOUNT = 64900

idx = st.integers(0, 3)
action = st.one_of(
    st.tuples(st.just("push"), idx),
    st.tuples(st.just("push_retry"), idx),
    st.tuples(st.just("pay"), idx, st.booleans()),
    st.tuples(st.just("expire"), idx),
    st.tuples(st.just("resend")),
    st.tuples(st.just("settle"), idx),
    st.tuples(st.just("tick"), st.sampled_from([1, 30, 61, 400])),
    st.tuples(st.just("merchant"), st.sampled_from([OrderStatus.PAID, OrderStatus.CANCELLED])),
)


class Shopify:
    def __init__(self) -> None:
        self.status = OrderStatus.OPEN
        self.mark_paid_calls: list[str] = []

    def read(self, _c: Charge) -> OrderStatus:
        return self.status

    def mark_paid(self, c: Charge) -> None:
        self.mark_paid_calls.append(c.charge_id)
        self.status = OrderStatus.PAID


@settings(max_examples=100, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(st.lists(action, min_size=1, max_size=40))
def test_never_two_settled_never_two_mark_paid(actions: list[tuple[Any, ...]]) -> None:
    with mock_aws():
        ddb = boto3.resource("dynamodb", **FAKE_CREDS)
        repo = ChargeRepository(*create_tables(ddb, "prop"), dynamodb=ddb)
        shop = Shopify()
        ids = ["C0"]
        repo.create(Charge("C0", SHOP, "1001", AMOUNT, created_at=T0))
        now = T0
        merchant_paid = False

        for act in actions:
            kind = act[0]
            cid = ids[act[1] % len(ids)] if len(act) > 1 and isinstance(act[1], int) else ids[-1]
            try:
                if kind == "push":
                    exp = now + timedelta(seconds=360)
                    repo.apply(
                        cid,
                        Event.PUSH_ACCEPTED,
                        now,
                        pey_transaction_id=f"tx-{cid}",
                        codi_id="k",
                        expires_at=exp,
                    )
                elif kind == "push_retry":
                    repo.apply(cid, Event.PUSH_RETRYABLE, now)
                elif kind == "pay":
                    repo.record_payment(cid, AMOUNT if act[2] else AMOUNT + 1, now)
                elif kind == "expire":
                    repo.apply(cid, Event.EXPIRY_CONFIRMED, now)
                elif kind == "resend":
                    new_id = f"C{len(ids)}"
                    repo.resend(ids[-1], new_id, now)
                    ids.append(new_id)
                elif kind == "settle":
                    repo.settle(cid, now, shop.read, shop.mark_paid)
                elif kind == "tick":
                    now += timedelta(seconds=act[1])
                elif kind == "merchant" and shop.status is OrderStatus.OPEN:
                    shop.status = act[1]
                    merchant_paid = True
            except ChargeError:
                pass  # refused event: forbidden, too early, resend not allowed

            charges = [repo.get(i) for i in ids]
            states = Counter(c.state for c in charges)
            assert states[State.SETTLED] <= 1
            assert states[State.REQUESTED] <= 1, "at most one REQUESTED per order"
            assert len(shop.mark_paid_calls) <= 1
            if merchant_paid and not shop.mark_paid_calls:
                assert states[State.SETTLED] == 0, "never settle an order someone else closed"
            for c in charges:
                if c.state is State.SETTLED:
                    assert shop.mark_paid_calls == [c.charge_id]
