"""Races against DynamoDB Local (:8000, branch-prefixed tables). Skipped cleanly when Local is down."""

import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Any

from ar2p_checkout.charges import Charge, ChargeRepository, ConcurrentUpdate, Event, OrderStatus, State, fsm

from .conftest import SHOP

T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
EXP = T0 + timedelta(seconds=360)
N = 8


def race(fn: Callable[[int], Any], n: int = N) -> list[Any]:
    """Run fn(i) on n threads released together; return results or the exception each raised."""
    gate = threading.Barrier(n)

    def run(i: int) -> Any:
        gate.wait()
        try:
            return fn(i)
        except Exception as e:  # collected and asserted on by the caller
            return e

    with ThreadPoolExecutor(n) as pool:
        return list(pool.map(run, range(n)))


def requested(repo: ChargeRepository, cid: str) -> Charge:
    repo.create(Charge(cid, SHOP, "1001", 64900, created_at=T0))
    return repo.apply(
        cid, Event.PUSH_ACCEPTED, T0, pey_transaction_id="tx", codi_id="k", expires_at=EXP
    ).charge


def test_same_transition_from_same_read_exactly_one_wins(local_repo: ChargeRepository) -> None:
    c = requested(local_repo, "C1")
    paid = fsm.apply(c, Event.PAYMENT_RECEIVED, T0)
    out = race(lambda _i: local_repo._write(c, paid))
    assert sum(r is None for r in out) == 1
    assert all(isinstance(r, ConcurrentUpdate) for r in out if r is not None)
    assert local_repo.get("C1").version == 2


def test_duplicate_webhooks_racing_change_state_once(local_repo: ChargeRepository) -> None:
    requested(local_repo, "C1")
    out = race(lambda _i: local_repo.record_payment("C1", 64900, T0))
    winners = [r for r in out if not isinstance(r, Exception) and r.changed]
    assert len(winners) == 1
    assert all(isinstance(r, ConcurrentUpdate) or not r.changed for r in out if r not in winners)
    got = local_repo.get("C1")
    assert (got.state, got.version) == (State.PAID, 2)


def test_payment_racing_expiry_money_is_never_lost(local_repo: ChargeRepository) -> None:
    requested(local_repo, "C1")
    late = EXP + timedelta(seconds=31)

    def go(i: int) -> Any:
        if i % 2:
            return local_repo.record_payment("C1", 64900, late)
        return local_repo.apply("C1", Event.EXPIRY_CONFIRMED, late)

    race(go)
    # whichever won, a redelivered webhook ends in PAID (EXPIRED → PAID is legal)
    local_repo.record_payment("C1", 64900, late)
    assert local_repo.get("C1").state is State.PAID


def test_concurrent_resends_create_one_successor(local_repo: ChargeRepository) -> None:
    requested(local_repo, "C1")
    out = race(lambda i: local_repo.resend("C1", f"C2-{i}", T0 + timedelta(minutes=2)))
    made = [r for r in out if isinstance(r, Charge)]
    assert len(made) == 1
    assert local_repo.head(SHOP, "1001") == made[0]
    assert local_repo.get("C1").superseded_by == made[0].charge_id


def test_settle_race_two_paid_charges_marks_paid_once(local_repo: ChargeRepository) -> None:
    requested(local_repo, "C1")
    local_repo.resend("C1", "C2", T0 + timedelta(minutes=2))
    local_repo.apply("C2", Event.PUSH_ACCEPTED, T0, pey_transaction_id="tx2", codi_id="k", expires_at=EXP)
    local_repo.record_payment("C1", 64900, T0)  # superseded charge still gets paid
    local_repo.record_payment("C2", 64900, T0)
    marked: list[str] = []
    lock = threading.Lock()

    def mark(c: Charge) -> None:
        with lock:
            marked.append(c.charge_id)

    race(lambda i: local_repo.settle(("C1", "C2")[i % 2], T0, lambda _c: OrderStatus.OPEN, mark))
    states = sorted(local_repo.get(c).state for c in ("C1", "C2"))
    assert len(marked) == 1
    assert states == sorted([State.SETTLED, State.NEEDS_ATTENTION])
    assert local_repo.get(marked[0]).state is State.SETTLED


def test_num_ref_no_duplicates_under_threads(local_repo: ChargeRepository) -> None:
    out = race(lambda _i: [local_repo.next_num_ref(SHOP) for _ in range(40)])
    refs = [n for chunk in out for n in chunk]
    assert len(refs) == N * 40
    assert len(set(refs)) == len(refs)
    assert all(1 <= n < 10**7 for n in refs)


def test_num_ref_wraparound_under_threads_skips_zero(local_repo: ChargeRepository) -> None:
    local_repo._shops.update_item(
        Key={"shop": SHOP}, UpdateExpression="SET numRefSeq = :n", ExpressionAttributeValues={":n": 10**7 - 4}
    )
    refs = [n for chunk in race(lambda _i: [local_repo.next_num_ref(SHOP) for _ in range(2)]) for n in chunk]
    assert sorted(refs) == [*range(1, 14), 9_999_997, 9_999_998, 9_999_999]  # 10^7 % 10^7 == 0 skipped
