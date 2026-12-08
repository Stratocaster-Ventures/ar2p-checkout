"""Charge metrics for the submission and the operator: counts by state and seconds from push to paid.

Pure functions over `Charge` objects; `scripts/metrics_export.py` feeds them a read-only table scan.
Nothing here reads phones or any other PII (the scan's projection leaves them out).
"""

from __future__ import annotations

import statistics
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal

from ar2p_checkout.charges.fsm import Charge, State

PAID_STATES = {State.PAID, State.SETTLED, State.REFUNDED_MANUAL}


@dataclass(frozen=True)
class Summary:
    total: int
    by_state: dict[str, int]
    paid: int
    paid_mxn: Decimal
    seconds_to_paid: list[float]  # requested_at → paid_at, sorted
    seconds_to_settled: list[float]  # paid_at → settled_at, sorted
    shops: int


def summarize(charges: Iterable[Charge]) -> Summary:
    cs = list(charges)
    paid = [c for c in cs if c.state in PAID_STATES]
    to_paid = sorted(
        (c.paid_at - c.requested_at).total_seconds() for c in paid if c.paid_at and c.requested_at
    )
    to_settled = sorted((c.settled_at - c.paid_at).total_seconds() for c in cs if c.settled_at and c.paid_at)
    return Summary(
        total=len(cs),
        by_state=dict(Counter(c.state.value for c in cs).most_common()),
        paid=len(paid),
        paid_mxn=sum((Decimal(c.amount_centavos) / 100 for c in paid), Decimal("0.00")),
        seconds_to_paid=to_paid,
        seconds_to_settled=to_settled,
        shops=len({c.shop for c in cs}),
    )


def percentile(sorted_values: list[float], p: float) -> float | None:
    """Nearest-rank percentile (no interpolation), so every value reported was really observed."""
    if not sorted_values:
        return None
    rank = max(1, -(-len(sorted_values) * p // 100))  # ceil(n * p / 100)
    return sorted_values[int(rank) - 1]


def to_markdown(s: Summary, label: str) -> str:
    def secs(vs: list[float]) -> str:
        if not vs:
            return "n/a"
        p50, p90 = percentile(vs, 50), percentile(vs, 90)
        return f"p50 {p50:.0f} s · p90 {p90:.0f} s · mean {statistics.fmean(vs):.0f} s · n={len(vs)}"

    rows = [
        f"## CoDi charges: {label}",
        "",
        "| Metric | Value |",
        "|---|---|",
        f"| Charges | {s.total} ({s.shops} shop{'s' if s.shops != 1 else ''}) |",
        f"| Paid | {s.paid} · ${s.paid_mxn:.2f} MXN |",
        f"| Push → paid | {secs(s.seconds_to_paid)} |",
        f"| Paid → order marked paid | {secs(s.seconds_to_settled)} |",
        f"| By state | {', '.join(f'{k} {v}' for k, v in s.by_state.items()) or 'none'} |",
    ]
    return "\n".join(rows) + "\n"
