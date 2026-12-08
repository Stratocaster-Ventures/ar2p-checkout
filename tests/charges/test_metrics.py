from datetime import UTC, datetime, timedelta
from decimal import Decimal

from ar2p_checkout.charges.fsm import Charge, State
from ar2p_checkout.charges.metrics import percentile, summarize, to_markdown

T0 = datetime(2026, 12, 9, 12, tzinfo=UTC)


def charge(n: int, state: State, paid_after: int | None = None, settled_after: int | None = None) -> Charge:
    paid = T0 + timedelta(seconds=paid_after) if paid_after is not None else None
    return Charge(
        charge_id=f"c{n}", shop="s.myshopify.com" if n % 2 else "t.myshopify.com", order_id=str(n),
        amount_centavos=150, created_at=T0, state=state, requested_at=T0, paid_at=paid,
        settled_at=paid + timedelta(seconds=settled_after) if paid and settled_after is not None else None,
    )  # fmt: skip


def test_summary_counts_paid_money_and_seconds() -> None:
    s = summarize([
        charge(1, State.SETTLED, 10, 2), charge(2, State.PAID, 30), charge(3, State.EXPIRED),
        charge(4, State.SETTLED, 20, 4), charge(5, State.FAILED),
    ])  # fmt: skip
    assert (s.total, s.paid, s.shops) == (5, 3, 2)
    assert s.paid_mxn == Decimal("4.50")
    assert s.seconds_to_paid == [10, 20, 30] and s.seconds_to_settled == [2, 4]
    assert s.by_state == {"SETTLED": 2, "PAID": 1, "EXPIRED": 1, "FAILED": 1}


def test_percentile_is_nearest_rank_and_empty_is_none() -> None:
    vs = [float(v) for v in range(1, 11)]
    assert (percentile(vs, 50), percentile(vs, 90), percentile(vs, 100)) == (5, 9, 10)
    assert percentile([7.0], 90) == 7 and percentile([], 50) is None


def test_markdown_without_charges_says_na() -> None:
    md = to_markdown(summarize([]), "dev")
    assert "| Push → paid | n/a |" in md and "| Charges | 0 (0 shops) |" in md


def test_paid_means_money_received_and_refunds_are_not_kept() -> None:
    attention = charge(6, State.NEEDS_ATTENTION, 40)  # paid, then e.g. the order was already closed
    refunded = charge(7, State.REFUNDED_MANUAL, 50)
    mismatch = charge(8, State.NEEDS_ATTENTION, 60)
    mismatch = Charge(**{**mismatch.__dict__, "error": "amount_mismatch"})  # amount received unknown
    s = summarize([charge(1, State.SETTLED, 10, 2), attention, refunded, mismatch, charge(3, State.EXPIRED)])
    assert (s.paid, s.refunded) == (4, 1)
    assert s.paid_mxn == Decimal("3.00")  # 1.50 settled + 1.50 attention; refund kept out, mismatch unknown
    assert s.refunded_mxn == Decimal("1.50")
    assert s.seconds_to_paid == [10, 40, 50, 60]
