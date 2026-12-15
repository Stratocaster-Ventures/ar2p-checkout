"""Tier 0 (S21, ADR 014): an agent with nothing from AR2P (no platform profile, no mandate) completes with a
phone, behind the shop's `agentOpenEnabled` flag, inside the cap and the rate limits.
Fake Shopify and Pey only."""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import boto3
import pytest

from ar2p_checkout.ucp import agent_profile, api, limits
from ar2p_checkout.ucp.common import UcpError
from ar2p_checkout.ucp.limits import Limiter
from tests.charges.conftest import FAKE_CREDS
from tests.ucp.conftest import (
    HANDLER_ID,
    PHONE,
    SHOP,
    SHOP_KEY,
    World,
    assert_checkout,
    checkout_body,
    shop_item,
)
from tests.ucp.test_api import call
from tests.ucp.test_checkouts import expire, settle_by_webhook

PROFILE_URL = "https://some-agent.test/.well-known/ucp"
STRANGER = {"UCP-Agent": f'profile="{PROFILE_URL}"'}
GOOD_PROFILE = {"ucp": {"version": "2026-08-25", "services": {}, "payment_handlers": {}}}


@pytest.fixture(autouse=True)
def _fresh_profile_cache() -> Iterator[None]:
    agent_profile._cache.clear()
    yield
    agent_profile._cache.clear()


def verified(fetched: list[str] | None = None, doc: Any = GOOD_PROFILE) -> Any:
    """The real verifier (cache, validation) over a fake fetch: no DNS, no network."""

    def fetcher(url: str) -> dict[str, Any]:
        if fetched is not None:
            fetched.append(url)
        agent_profile.validate(doc)
        return doc  # type: ignore[no-any-return]

    return lambda url: agent_profile.verify(url, fetcher=fetcher)


def open_shop(w: World, **over: Any) -> None:
    w.shops_table.put_item(Item=shop_item(agentOpenEnabled=True, **over))


def phone_only(phone: str = PHONE) -> dict[str, Any]:
    """What an outside agent sends: the handler's instrument, no `dev.ar2p.spending_mandate`."""
    credential = {"type": "codi_phone", "phone_number": phone}
    instrument = {"id": "pi_1", "handler_id": HANDLER_ID, "type": "codi_phone", "credential": credential}
    return {"payment": {"instruments": [instrument]}}


def anon(w: World, route: str, body: Any = None, cid: str | None = None, **kw: Any) -> tuple[int, Any]:
    return call(w, route, body, headers=None, cid=cid, **kw)


def new_checkout(w: World, **kw: Any) -> dict[str, Any]:
    status, co = anon(w, api.CREATE, checkout_body((w.plate, 1)), **kw)
    assert status == 201, co
    return co  # type: ignore[no-any-return]


def counter(w: World, lim: limits.Limit, subject: str) -> int:
    t = int(w.clock().timestamp())
    window = t // lim.window if lim.window else "all"
    item = w.limits_table.get_item(Key={"key": f"{lim.name}#{w.limiter.subject_key(subject)}#{window}"})
    return int(item.get("Item", {}).get("n", 0))


def fill(w: World, lim: limits.Limit, subject: str) -> None:
    for _ in range(lim.limit):
        assert w.limiter.hit(lim, subject, w.clock())


# ---- the scripted anonymous agent, end to end ---------------------------------------------------------


@pytest.mark.parametrize("headers", [None, STRANGER], ids=["anonymous", "verified-profile"])
def test_agent_profile_search_create_complete_push_webhook_paid(
    world: World, headers: dict[str, str] | None, caplog: pytest.LogCaptureFixture
) -> None:
    open_shop(world)
    fetched: list[str] = []
    go = lambda route, body=None, cid=None: call(world, route, body, headers=headers, cid=cid,  # noqa: E731
                                                  verify_profile=verified(fetched))  # fmt: skip

    status, prof = call(world, api.PROFILE, headers=None)
    handler = prof["ucp"]["payment_handlers"]["dev.ar2p.codi_push"][0]
    assert status == 200 and handler["id"] == HANDLER_ID

    status, found = go(api.SEARCH, {"query": "taza"})
    assert status == 200 and found["products"]
    status, co = go(api.CREATE, checkout_body((world.plate, 1), address=True))
    assert status == 201 and co["status"] == "ready_for_complete"

    status, done = go(api.COMPLETE, phone_only(), co["id"])
    assert status == 200 and done["status"] == "complete_in_progress", done
    assert_checkout(done)
    [push] = world.pey.pushes
    assert push["phone"] == PHONE and push["concept"].startswith("Demo Pedido")
    [info] = [
        m for m in done["messages"] if m["type"] == "info"
    ]  # no codi_approval negotiated: say it plainly
    assert info["code"] == "await_bank_approval" and "app bancaria" in info["content"]

    polled = go(api.GET, cid=co["id"])[1]
    assert polled["status"] == "complete_in_progress"
    settle_by_webhook(world, co)
    got = go(api.GET, cid=co["id"])[1]
    assert got["status"] == "completed" and got["order"]["id"] and "messages" not in got

    assert fetched == ([PROFILE_URL] if headers else [])  # fetched once, then cached
    fields = [str(vars(r)) for r in caplog.records]
    events = {getattr(r, "event", None) for r in caplog.records}
    assert {"ucp.tier0.request", "ucp.tier0.push"} <= events
    assert not [f for f in fields if PHONE in f.replace("00******00", "")]  # only the masked phone is logged
    hosts = {getattr(r, "agentHost", None) for r in caplog.records} - {None}
    assert hosts == {"some-agent.test" if headers else "anonymous"}


def test_open_payers_do_not_count_a_tier_0_push_twice(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """ADR 015: with open payers on, `push_charge` would count PHONE_10M again; tier 0 already did."""
    monkeypatch.setenv("STAGE", "dev")
    monkeypatch.setenv("OPEN_PAYERS", "1")
    world.ctx.deps.limiter = world.limiter
    open_shop(world)
    out = anon(world, api.COMPLETE, phone_only(), new_checkout(world)["id"])[1]
    assert out["status"] == "complete_in_progress" and len(world.pey.pushes) == 1
    assert counter(world, limits.PHONE_10M, PHONE) == 1 and counter(world, limits.OPEN_PHONE_DAY, PHONE) == 0


def test_without_the_shop_flag_strangers_still_get_403(world: World) -> None:
    for headers in (None, STRANGER):
        status, body = call(world, api.CREATE, checkout_body((world.mug, 1)), headers=headers)
        assert (status, body["code"]) == (403, "agent_not_allowed") and not world.shopify.calls
    assert not world.limits_table.scan()[
        "Items"
    ]  # nothing counted, nothing fetched (call's default verifier)


# ---- idempotent complete -------------------------------------------------------------------------------


def test_repeated_complete_sends_one_push_places_one_order_and_counts_once(world: World) -> None:
    open_shop(world)
    co = new_checkout(world)
    first = anon(world, api.COMPLETE, phone_only(), co["id"])[1]
    for _ in range(4):
        assert anon(world, api.COMPLETE, phone_only(), co["id"])[1] == first
    assert len(world.pey.pushes) == 1 and world.shopify.calls["DraftComplete"] == 1
    assert counter(world, limits.CHECKOUT_TOTAL, co["id"]) == 1
    assert counter(world, limits.PHONE_10M, PHONE) == 1


# ---- the cap -------------------------------------------------------------------------------------------


def test_open_tier_caps_the_amount_and_sends_nothing_above_it(world: World) -> None:
    open_shop(world)
    _, co = anon(world, api.CREATE, checkout_body((world.mug, 5)))  # 5 x $649 + $99 > $2,000
    _, out = anon(world, api.COMPLETE, phone_only(), co["id"])
    [refusal] = out["messages"]
    assert refusal["code"] == "payment_failed" and "reglas de gasto" in refusal["content"]
    assert not world.pey.pushes and world.shopify.calls["DraftComplete"] == 0
    assert counter(world, limits.PHONE_10M, PHONE) == 0  # a capped total spends no rate budget


@pytest.mark.parametrize(
    ("cap", "pushed"), [("21950", True), ("21949", False)]
)  # plate $120.50 + $99 shipping
def test_cap_is_inclusive_and_configurable(world: World, monkeypatch: pytest.MonkeyPatch, cap: str,
                                           pushed: bool) -> None:  # fmt: skip
    monkeypatch.setenv("TIER0_MAX_CENTAVOS", cap)
    open_shop(world)
    out = anon(world, api.COMPLETE, phone_only(), new_checkout(world)["id"])[1]
    assert (out["status"] == "complete_in_progress") is pushed and bool(world.pey.pushes) is pushed


# ---- rate limits: each refusal is recoverable, in Spanish, and leaves no order and no push ------------


def assert_limited(world: World, out: dict[str, Any], what: str, pushes: int = 0) -> None:
    refusal = out["messages"][0]  # the refusal first; the checkout's own status message may follow
    assert (refusal["code"], refusal["severity"]) == ("rate_limited", "recoverable"), out["messages"]
    assert what in refusal["content"] and "intenta más tarde" in refusal["content"]
    assert len(world.pey.pushes) == pushes


def test_three_pushes_per_checkout_in_total(world: World) -> None:
    world.pey.status = "PENDING"
    open_shop(world)
    co = new_checkout(world)
    for _ in range(3):  # the first request and two resends after expiry
        assert anon(world, api.COMPLETE, phone_only(), co["id"])[1]["status"] == "complete_in_progress"
        expire(world, co)
    out = anon(world, api.COMPLETE, phone_only(), co["id"])[1]
    refusal = out["messages"][0]
    assert (refusal["code"], refusal["severity"]) == ("rate_limited", "unrecoverable")  # no window resets it
    assert "crea un nuevo checkout" in refusal["content"] and len(world.pey.pushes) == 3


def test_three_pushes_per_phone_in_ten_minutes_across_checkouts(world: World) -> None:
    open_shop(world)
    world.clock.t = world.clock.t.replace(minute=0, second=0)  # start of a 10-minute window
    for _ in range(3):
        anon(world, api.COMPLETE, phone_only(), new_checkout(world)["id"])
    fourth = new_checkout(world)
    out = anon(world, api.COMPLETE, phone_only(), fourth["id"])[1]
    assert_limited(world, out, "celular", pushes=3)
    assert world.shopify.calls["DraftComplete"] == 3  # the refused one placed no order
    world.clock.advance(minutes=10)
    assert anon(world, api.COMPLETE, phone_only(), fourth["id"])[1]["status"] == "complete_in_progress"


def test_ten_pushes_per_phone_per_day_across_shops(world: World) -> None:
    open_shop(world)
    fill(world, limits.PHONE_DAY, PHONE)  # e.g. ten pushes from other shops earlier today
    out = anon(world, api.COMPLETE, phone_only(), new_checkout(world)["id"])[1]
    assert_limited(world, out, "celular")
    assert world.shopify.calls["DraftComplete"] == 0


def test_thirty_pushes_per_shop_per_hour(world: World) -> None:
    open_shop(world)
    fill(world, limits.SHOP_HOUR, SHOP)
    out = anon(world, api.COMPLETE, phone_only(), new_checkout(world)["id"])[1]
    assert_limited(world, out, "tienda")


def test_twenty_creates_per_source_ip_in_ten_minutes_and_forwarded_for_is_ignored(world: World) -> None:
    open_shop(world)
    world.clock.t = world.clock.t.replace(minute=0, second=0)
    for _ in range(20):
        new_checkout(world)
    spoof = {"X-Forwarded-For": "198.51.100.1"}
    status, body = call(world, api.CREATE, checkout_body((world.plate, 1)), headers=spoof)
    assert (status, body["code"]) == (429, "rate_limited") and "10 minutos" in body["content"]
    assert raw(world, api.CREATE, checkout_body((world.plate, 1)), None)["headers"]["Retry-After"] == "600"
    assert world.shopify.calls["DraftCreate"] == 20
    assert new_checkout(world, ip="198.51.100.1")["status"] == "ready_for_complete"  # a different caller
    assert anon(world, api.SEARCH, {"query": "taza"})[0] == 200  # only creates are counted per IP


def raw(
    w: World, route: str, body: Any, headers: dict[str, str] | None, ip: str = "203.0.113.7"
) -> dict[str, Any]:
    """The full Lambda response (status, headers, body), for Retry-After."""
    event = {
        "routeKey": route,
        "pathParameters": {"shopKey": SHOP_KEY},
        "headers": headers or {},
        "requestContext": {"domainName": "api.test", "http": {"sourceIp": ip}},
        "body": json.dumps(body),
    }
    return api.route(event, w.ctx.deps, w.ctx.store, w.ctx.platform, "sandbox", lim=w.limiter,
                     verify_profile=verified())  # fmt: skip


def test_sixty_requests_per_claimed_profile_and_ip_per_hour_get_polling_excluded(world: World) -> None:
    open_shop(world)
    co = new_checkout(world)
    fill(world, limits.PROFILE_HOUR, f"{PROFILE_URL}|203.0.113.7")
    out = raw(world, api.SEARCH, {"query": "taza"}, STRANGER)
    body = json.loads(out["body"])
    assert (out["statusCode"], body["code"]) == (429, "rate_limited") and "una hora" in body["content"]
    assert out["headers"]["Retry-After"] == "3600"  # matches "intenta en una hora"
    assert call(world, api.GET, headers=STRANGER, cid=co["id"], verify_profile=verified())[0] == 200
    assert anon(world, api.SEARCH, {"query": "taza"})[0] == 200  # the limit is the profile's, not everyone's


def test_naming_someone_elses_profile_cannot_lock_it_out(world: World) -> None:
    """The limit is per (profile, source IP): a griefer spending a profile's budget only spends their own."""
    open_shop(world)
    fill(world, limits.PROFILE_HOUR, f"{PROFILE_URL}|198.51.100.66")  # the griefer's IP
    status, _ = call(world, api.SEARCH, {"query": "taza"}, headers=STRANGER, verify_profile=verified())
    assert status == 200  # the real agent, from its own IP


def test_an_unverified_profile_spends_no_budget(world: World) -> None:
    open_shop(world)

    def bad(url: str) -> None:
        raise UcpError(424, "profile_unreachable", "x")

    for _ in range(3):
        assert call(world, api.SEARCH, {"query": "taza"}, headers=STRANGER, verify_profile=bad)[0] == 424
    assert counter(world, limits.PROFILE_HOUR, f"{PROFILE_URL}|203.0.113.7") == 0


def test_phones_are_never_stored_raw_in_counter_keys(world: World) -> None:
    open_shop(world)
    anon(world, api.COMPLETE, phone_only(), new_checkout(world)["id"])
    keys = " ".join(i["key"] for i in world.limits_table.scan()["Items"])
    assert PHONE not in keys and "phone10m#" in keys and "203.0.113.7" not in keys


# ---- fail closed ---------------------------------------------------------------------------------------


def test_counter_store_failure_refuses_create_and_complete(world: World) -> None:
    open_shop(world)
    co = new_checkout(world)
    world.limiter = Limiter(_missing_table(), b"test-pepper-not-real")  # the AWS call fails: fail closed
    status, body = anon(world, api.CREATE, checkout_body((world.plate, 1)))
    assert (status, body["code"]) == (503, "upstream_unavailable")
    out = anon(world, api.COMPLETE, phone_only(), co["id"])[1]
    [refusal] = out["messages"]
    assert refusal["code"] == "payment_failed" and refusal["severity"] == "recoverable"
    assert not world.pey.pushes and world.shopify.calls["DraftComplete"] == 0


def _missing_table() -> Any:
    return boto3.resource("dynamodb", **FAKE_CREDS).Table("no-such-table")


def test_no_limiter_configured_refuses_tier_0(world: World) -> None:
    open_shop(world)
    world.limiter = None  # type: ignore[assignment]
    status, body = anon(world, api.SEARCH, {"query": "taza"})
    assert (status, body["code"]) == (503, "upstream_unavailable") and not world.shopify.calls


# ---- the claimed profile -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("error", "status"),
    [
        (UcpError(424, "profile_unreachable", "x"), 424),
        (UcpError(422, "profile_malformed", "x"), 422),
        (UcpError(400, "invalid_profile_url", "x"), 400),
    ],
)
def test_a_bad_profile_is_refused_with_the_spec_code_and_cached(world: World, error: UcpError,
                                                                status: int) -> None:  # fmt: skip
    open_shop(world)
    calls: list[str] = []

    def fetcher(url: str) -> dict[str, Any]:
        calls.append(url)
        raise error

    check = lambda url: agent_profile.verify(url, fetcher=fetcher)  # noqa: E731
    for _ in range(2):
        got, body = call(
            world, api.CREATE, checkout_body((world.plate, 1)), headers=STRANGER, verify_profile=check
        )
        assert (got, body["code"]) == (status, error.code)
    assert calls == [PROFILE_URL] and not world.shopify.calls  # the failure is cached; Shopify never called


def test_a_malformed_profile_document_is_refused(world: World) -> None:
    open_shop(world)
    check = verified(doc={"ucp": {"version": "2026-08-25", "services": {}}})  # no payment_handlers
    status, body = call(world, api.SEARCH, {"query": "taza"}, headers=STRANGER, verify_profile=check)
    assert (status, body["code"]) == (422, "profile_malformed")


def test_a_ucp_agent_header_without_a_profile_is_refused(world: World) -> None:
    open_shop(world)
    status, body = call(world, api.SEARCH, {"query": "taza"}, headers={"UCP-Agent": "garbage"})
    assert (status, body["code"]) == (400, "invalid_profile_url")


def test_a_verified_profile_still_gets_only_tier_0(world: World) -> None:
    open_shop(world)
    _, co = call(
        world, api.CREATE, checkout_body((world.mug, 5)), headers=STRANGER, verify_profile=verified()
    )
    out = call(world, api.COMPLETE, phone_only(), headers=STRANGER, cid=co["id"], verify_profile=verified())[
        1
    ]
    assert "reglas de gasto" in out["messages"][0]["content"] and not world.pey.pushes


# ---- a checkout belongs to the tier that created it ---------------------------------------------------


def test_a_checkout_created_under_the_platform_header_cannot_be_completed_as_tier_0(world: World) -> None:
    """The platform header is only a claim until complete's JWS: naming it skips the tier-0 IP limit at
    create,
    so its checkouts must not be usable by tier 0."""
    open_shop(world)
    _, co = call(world, api.CREATE, checkout_body((world.plate, 1)))  # the platform's profile URL, no JWS yet
    for route, body in ((api.COMPLETE, phone_only()), (api.UPDATE, checkout_body((world.plate, 2)))):
        status, out = anon(world, route, body, co["id"])
        assert (status, out["code"]) == (404, "not_found")
    assert not world.pey.pushes and world.shopify.calls["DraftComplete"] == 0


def test_a_tier_0_checkout_cannot_be_completed_by_the_platform(world: World) -> None:
    open_shop(world)
    co = new_checkout(world)
    total = co["totals"][-1]["amount"]
    status, out = call(world, api.COMPLETE, world.signer.complete_body(co["id"], total), cid=co["id"])
    assert (status, out["code"]) == (404, "not_found") and not world.pey.pushes


def test_an_open_shop_advertises_the_tier_0_cap(world: World) -> None:
    platform_max = call(world, api.PROFILE, headers=None)[1]["ucp"]["payment_handlers"]["dev.ar2p.codi_push"][
        0
    ]
    open_shop(world)
    prof = call(world, api.PROFILE, headers=None)[1]
    handler = prof["ucp"]["payment_handlers"]["dev.ar2p.codi_push"][0]
    assert platform_max["config"]["max_amount"] == 100_000_000 and handler["config"]["max_amount"] == 200_000
    co = new_checkout(world)
    assert co["ucp"]["payment_handlers"]["dev.ar2p.codi_push"][0]["config"]["max_amount"] == 200_000


# ---- the platform tier is unchanged --------------------------------------------------------------------


def test_the_platform_tier_still_needs_its_mandate_on_an_open_shop(world: World) -> None:
    open_shop(world)
    _, co = call(world, api.CREATE, checkout_body((world.mug, 1)))
    _, out = call(world, api.COMPLETE, phone_only(), cid=co["id"])  # AGENT header, no JWS
    assert "AUTH_MISSING" in out["messages"][0]["content"] and not world.pey.pushes


def test_the_platform_path_counts_nothing_and_fetches_nothing(world: World) -> None:
    open_shop(world)
    _, co = call(
        world, api.CREATE, checkout_body((world.mug, 1))
    )  # call's default verifier fails on any fetch
    total = co["totals"][-1]["amount"]
    _, out = call(world, api.COMPLETE, world.signer.complete_body(co["id"], total), cid=co["id"])
    assert out["status"] == "complete_in_progress" and len(world.pey.pushes) == 1
    assert not [m for m in out.get("messages", []) if m["type"] == "info"]
    assert not world.limits_table.scan()["Items"]
