"""Property: whatever order and however often the jobs arrive, one push and at most one orderMarkAsPaid."""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import Callable
from dataclasses import replace

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from ar2p_checkout import payment
from ar2p_checkout.charges import State
from tests.payment.conftest import METHOD, SHOP, World

JOBS = ["create", "webhook", "expiry", "sweep", "tick"]


def run(w: World, job: str, order: str = "1001") -> None:
    head = w.repo.head(SHOP, order)
    steps: dict[str, Callable[[], object]] = {
        "create": lambda: payment.start_charge(w.deps, SHOP, order, [METHOD]),
        "webhook": lambda: (
            head and payment.record_payment(w.deps, SHOP, "txn-1", 64900, head.charge_id, "webhook")
        ),
        "expiry": lambda: head and payment.expiry_check(w.deps, head.charge_id),
        "sweep": lambda: payment.sweep(w.deps),
        "tick": lambda: w.clock.advance(seconds=200),
    }
    with contextlib.suppress(payment.RetryLater):  # SQS redelivers it; a later job plays the retry
        steps[job]()


@settings(max_examples=40, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(jobs=st.lists(st.sampled_from(JOBS), min_size=1, max_size=12), paid_on_pey=st.booleans())
def test_any_interleaving_has_one_effect(world: World, jobs: list[str], paid_on_pey: bool) -> None:
    # The fixture is shared across examples: a fresh order each time, and the clock far past older ones.
    order = uuid.uuid4().hex
    world.clock.advance(days=1)
    payment.sweep(world.deps)  # settle leftovers from earlier examples before counting
    world.pey.pushes.clear()
    world.admin.mark_calls = 0
    world.admin.order_ = replace(world.admin.order_, financial_status="PENDING")
    world.pey.status = "PAID" if paid_on_pey else "PENDING"

    for job in jobs:
        run(world, job, order)

    head = world.repo.head(SHOP, order)
    assert len(world.pey.pushes) <= 1
    assert world.admin.mark_calls <= 1
    if head is None:
        assert "create" not in jobs
        return
    assert len(world.pey.pushes) == 1
    assert head.state in {State.REQUESTED, State.EXPIRED, State.PAID, State.SETTLED}
    if world.admin.mark_calls:
        assert head.state is State.SETTLED


@pytest.mark.parametrize("job", ["webhook", "expiry", "sweep"])
def test_jobs_before_any_order_are_harmless(world: World, job: str) -> None:
    run(world, job)
    assert world.pey.pushes == [] and world.admin.mark_calls == 0
