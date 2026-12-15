"""Open payers (ADR 015): on a demo stack with `OPEN_PAYERS=1`, the storefront pushes to the buyer's own
phone, still at 0.01 MXN, behind per-phone and per-shop limits. Off (the default), only `CODI_TEST_PHONE`
pays. Fake Shopify; the real `worker.pey_client` with its guards; no request leaves the process (respx)."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import boto3
import pytest
import respx

from ar2p.pey import PeyGuardError
from ar2p_checkout import payment, worker
from ar2p_checkout.charges import Charge, State
from ar2p_checkout.shops import shop_from_item
from ar2p_checkout.ucp.limits import Limiter
from tests.charges.conftest import FAKE_CREDS
from tests.payment.conftest import METHOD, SHOP, World, plain_decrypt, shop_item

TEST_PHONE = "0000000001"  # the team's allowlisted phone (CODI_TEST_PHONE)
JUDGE = "0000000007"  # any other buyer's phone
PEY = "https://pey.test"


def _client_allows(phone: str, payer: str | None = None) -> bool:
    client = worker.pey_client(shop_from_item(shop_item(), plain_decrypt), payer=payer)
    try:
        client._guard_phone(phone)
    except PeyGuardError:
        return False
    finally:
        client.close()
    return True


@pytest.fixture
def stage(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    monkeypatch.setenv("STAGE", "dev")
    monkeypatch.setenv("PEY_BASE_URL", PEY)  # never the live API from a test
    monkeypatch.setenv("CODI_TEST_PHONE", TEST_PHONE)
    monkeypatch.setenv("PEY_MAX_LIVE_AMOUNT", "0.01")
    monkeypatch.delenv("OPEN_PAYERS", raising=False)
    return monkeypatch


def test_pey_client_allowlist_follows_the_flag_the_payer_and_the_stage(stage: pytest.MonkeyPatch) -> None:
    assert _client_allows(TEST_PHONE, payer=JUDGE) and not _client_allows(JUDGE, payer=JUDGE)  # flag off
    stage.setenv("OPEN_PAYERS", "1")
    assert _client_allows(JUDGE, payer=JUDGE)
    assert not _client_allows(TEST_PHONE, payer=JUDGE)  # only the phone this client was built for
    assert _client_allows(TEST_PHONE) and not _client_allows(JUDGE)  # no payer: the test phone, as before
    stage.setenv("STAGE", "prod")
    stage.delenv("PEY_BASE_URL")
    client = worker.pey_client(shop_from_item(shop_item(), plain_decrypt), payer=JUDGE)
    assert client._allowed_phones is None  # prod: no allowlist at all, OPEN_PAYERS changes nothing
    client.close()
    assert not payment.open_payers()


@pytest.fixture
def open_world(world: World, stage: pytest.MonkeyPatch) -> World:
    """Open payers on, a $0.01 order from `JUDGE`, the real client, real counters (moto)."""
    stage.setenv("OPEN_PAYERS", "1")
    ddb = boto3.resource("dynamodb", **FAKE_CREDS)
    table = ddb.create_table(
        TableName="pay-RateLimits",
        KeySchema=[{"AttributeName": "key", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "key", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )
    world.deps.limiter = Limiter(table, b"test-pepper-not-real")
    world.deps.pey_for = worker.pey_client
    world.admin.order_ = replace(world.admin.order_, outstanding="0.01", phones=(JUDGE,))
    return world


def _order(w: World, n: int) -> Any:
    payment.start_charge(w.deps, SHOP, str(n), [METHOD])
    return w.repo.head(SHOP, str(n))


def test_a_judge_pays_from_their_own_phone(open_world: World) -> None:
    with respx.mock(base_url=PEY, assert_all_called=True) as pey:
        route = pey.post("/codi/pn").respond(200, json={"transactionId": "t1", "codiId": "c1"})
        charge = _order(open_world, 1)
    assert charge.state is State.REQUESTED
    assert route.call_count == 1 and b'"0000000007"' in route.calls[0].request.content


def test_the_fourth_push_in_ten_minutes_and_the_sixth_in_a_day_are_refused(
    open_world: World, caplog: pytest.LogCaptureFixture
) -> None:
    w = open_world
    with respx.mock(base_url=PEY) as pey:
        route = pey.post("/codi/pn").respond(200, json={"transactionId": "t1", "codiId": "c1"})
        assert [_order(w, n).state for n in range(1, 5)] == [State.REQUESTED] * 3 + [State.FAILED]
        assert w.repo.head(SHOP, "4").error == "rate_limited" and route.call_count == 3  # no 4th push
        w.clock.advance(minutes=11)  # a new 10-min window, same day
        assert [_order(w, n).state for n in range(5, 8)] == [State.REQUESTED] * 2 + [State.FAILED]
        assert route.call_count == 5
    [log] = [r for r in caplog.records if getattr(r, "reason", None) == "rate_limited"][:1]
    assert log.levelname == "WARNING" and log.event == "charge.failed"  # type: ignore[attr-defined]
    assert JUDGE not in str([vars(r) for r in caplog.records]).replace("00******07", "")  # masked only


@pytest.mark.parametrize("broken", ["no_limiter", "store_down"])
def test_without_counters_the_push_is_refused(open_world: World, broken: str) -> None:
    if broken == "no_limiter":
        open_world.deps.limiter = None
    else:
        missing = boto3.resource("dynamodb", **FAKE_CREDS).Table("no-such-table")
        open_world.deps.limiter = Limiter(missing, b"test-pepper-not-real")
    with respx.mock(base_url=PEY, assert_all_mocked=True):  # a request would fail the test
        charge = _order(open_world, 1)
    assert charge.state is State.FAILED and charge.error == "limit_unavailable"


def test_flag_off_still_refuses_any_phone_but_the_test_phone(
    open_world: World, stage: pytest.MonkeyPatch
) -> None:
    stage.delenv("OPEN_PAYERS")
    open_world.deps.limiter = None  # off: no counters consulted
    with respx.mock(base_url=PEY, assert_all_mocked=True):  # a request would fail the test
        charge = _order(open_world, 1)
    assert charge.state is State.FAILED and charge.error == "guard_refused"


def test_a_caller_that_already_counted_is_not_counted_again(open_world: World) -> None:
    """Tier 0 (`ucp.checkouts`) counts its own limits, then calls `push_charge(rate_limit=False)`."""
    w = open_world
    charge = w.repo.create(Charge(charge_id="c-open", shop=SHOP, order_id="9", amount_centavos=1,
                                  created_at=w.clock(), num_ref=w.repo.next_num_ref(SHOP)))  # fmt: skip
    with respx.mock(base_url=PEY) as pey:
        pey.post("/codi/pn").respond(200, json={"transactionId": "t1", "codiId": "c1"})
        shop = w.deps.shops.get(SHOP)
        payment.push_charge(w.deps, shop, w.admin.order_, charge.charge_id, rate_limit=False)
    assert w.repo.get(charge.charge_id).state is State.REQUESTED
    assert w.deps.limiter is not None and not w.deps.limiter._table.scan()["Items"]  # nothing counted
