"""The tier-0 profile fetch (UCP 2026-08-25 "Fetching") and the rate-limit counters. respx for HTTP, a fake
resolver for DNS (stdlib, not ours), moto for DynamoDB; never the network."""

from __future__ import annotations

import socket
import time
from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import httpx
import pytest
import respx

from ar2p_checkout.ucp import agent_profile as ap
from ar2p_checkout.ucp import limits
from ar2p_checkout.ucp.common import UcpError
from tests.payment.conftest import T0
from tests.ucp.conftest import World

URL = "https://agent.test/.well-known/ucp"
PUBLIC = "93.184.216.34"  # documentation-style public address; nothing is ever connected
GOOD = {"ucp": {"version": "2026-08-25", "services": {}, "payment_handlers": {}}}


@pytest.fixture(autouse=True)
def _clean() -> Iterator[None]:
    ap._cache.clear()
    yield
    ap._cache.clear()


def resolve_to(monkeypatch: pytest.MonkeyPatch, *ips: str) -> None:
    def fake(host: str, port: int, **kw: Any) -> list[Any]:
        return [(socket.AF_INET6 if ":" in ip else socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))
                for ip in ips]  # fmt: skip

    monkeypatch.setattr(socket, "getaddrinfo", fake)


def code(fn: Any, *args: Any) -> str:
    with pytest.raises(UcpError) as e:
        fn(*args)
    return e.value.code


@pytest.mark.parametrize(
    "url",
    [
        "http://agent.test/p",  # not https
        "https://agent.test:8443/p",  # another port
        "https://10.0.0.1/p",  # IP literal
        "https://user:pw@agent.test/p",  # userinfo
        "https://agent.test/p#frag",
        "not a url",
    ],
)
def test_bad_urls_are_invalid_profile_url(url: str) -> None:
    assert code(ap.check_url, url) == "invalid_profile_url"


@pytest.mark.parametrize(
    "ips",
    [
        ("127.0.0.1",),
        ("10.1.2.3",),
        ("169.254.169.254",),
        ("::1",),
        ("::ffff:10.0.0.1",),
        (PUBLIC, "192.168.0.1"),
    ],
)
def test_hosts_resolving_to_special_use_addresses_are_refused(monkeypatch: pytest.MonkeyPatch,
                                                              ips: tuple[str, ...]) -> None:  # fmt: skip
    resolve_to(monkeypatch, *ips)
    with respx.mock(assert_all_called=False) as router:
        assert code(ap.fetch, URL) == "invalid_profile_url"
        assert not router.calls  # refused before any connection


@respx.mock
def test_good_profile_is_fetched_from_the_checked_ip_with_the_host_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolve_to(monkeypatch, PUBLIC)
    route = respx.get(f"https://{PUBLIC}/.well-known/ucp").mock(return_value=httpx.Response(200, json=GOOD))
    assert ap.fetch(URL) == GOOD
    assert route.calls.last.request.headers["host"] == "agent.test"  # TLS and Host stay on the name


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        # no redirects followed
        (httpx.Response(302, headers={"location": "https://10.0.0.1/x"}), "profile_unreachable"),
        (httpx.Response(500), "profile_unreachable"),
        (httpx.Response(200, content=b"not json"), "profile_malformed"),
        (httpx.Response(200, content=b"x" * (ap.MAX_BYTES + 1)), "profile_malformed"),
        (httpx.Response(200, json={"ucp": {"version": "2026-08-25", "services": {}}}), "profile_malformed"),
        (httpx.Response(200, json={"ucp": {"version": "latest", "services": {}, "payment_handlers": {}}}),
         "profile_malformed"),
        # a compressed body could expand past the cap: refused either way
        (httpx.Response(200, headers={"content-encoding": "gzip"}, stream=httpx.ByteStream(b"{}")),
         "profile_unreachable"),
    ],
)  # fmt: skip
def test_unreachable_or_malformed_profiles(monkeypatch: pytest.MonkeyPatch, response: httpx.Response,
                                           expected: str) -> None:  # fmt: skip
    resolve_to(monkeypatch, PUBLIC)
    with respx.mock:
        respx.get(f"https://{PUBLIC}/.well-known/ucp").mock(return_value=response)
        assert code(ap.fetch, URL) == expected


def test_network_error_is_unreachable(monkeypatch: pytest.MonkeyPatch) -> None:
    resolve_to(monkeypatch, PUBLIC)
    with respx.mock:
        respx.get(f"https://{PUBLIC}/.well-known/ucp").mock(side_effect=httpx.ConnectTimeout("slow"))
        assert code(ap.fetch, URL) == "profile_unreachable"


def test_the_whole_fetch_has_a_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ap, "DEADLINE", 0.05)
    started = time.monotonic()
    assert code(ap.verify, URL, lambda url: time.sleep(1)) == "profile_unreachable"  # e.g. a hung DNS lookup
    assert time.monotonic() - started < 0.5


class _Drip(httpx.SyncByteStream):
    """A server that sends one byte every 20 ms: each read is fast, the whole body never arrives in time."""

    def __iter__(self) -> Iterator[bytes]:
        for _ in range(1000):
            time.sleep(0.02)
            yield b" "


def test_a_slow_drip_body_is_cut_at_the_deadline_inside_the_fetch(monkeypatch: pytest.MonkeyPatch) -> None:
    """The deadline is enforced in fetch itself (not only by verify's wait), so a pool thread is freed too."""
    monkeypatch.setattr(ap, "DEADLINE", 0.2)
    resolve_to(monkeypatch, PUBLIC)
    started = time.monotonic()
    with respx.mock:
        respx.get(f"https://{PUBLIC}/.well-known/ucp").mock(return_value=httpx.Response(200, stream=_Drip()))
        assert code(ap.fetch, URL) == "profile_unreachable"
    assert time.monotonic() - started < 1.0  # ~0.2 s, not the 20 s the drip would take


def test_dns_time_counts_against_the_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ap, "DEADLINE", 0.05)

    def slow_dns(host: str, port: int, **kw: Any) -> list[Any]:
        time.sleep(0.1)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC, port))]

    monkeypatch.setattr(socket, "getaddrinfo", slow_dns)
    with respx.mock(assert_all_called=False) as router:
        assert code(ap.fetch, URL) == "profile_unreachable"
        assert not router.calls  # no connection started once the budget was gone


def test_success_and_failure_are_cached_then_refetched() -> None:
    now = [0.0]
    calls: list[str] = []

    def fetcher(url: str) -> dict[str, Any]:
        calls.append(url)
        if len(calls) == 1:
            raise UcpError(424, "profile_unreachable", "x")
        return GOOD

    for _ in range(2):  # the failure is cached for FAIL_TTL
        assert code(ap.verify, URL, fetcher, lambda: now[0]) == "profile_unreachable"
    now[0] += ap.FAIL_TTL + 1
    ap.verify(URL, fetcher, lambda: now[0])
    ap.verify(URL, fetcher, lambda: now[0])  # and the success for OK_TTL
    assert len(calls) == 2


def test_unexpected_fetch_errors_are_unreachable_never_a_500() -> None:
    def boom(url: str) -> dict[str, Any]:
        raise RuntimeError("bug")

    assert code(ap.verify, URL, boom) == "profile_unreachable"


# ---- counters ------------------------------------------------------------------------------------------


def test_counter_allows_the_limit_then_refuses_until_the_next_window(world: World) -> None:
    lim = limits.Limit("t", 3, 600)
    start = T0.replace(minute=0, second=0)
    assert [world.limiter.hit(lim, "s", start) for _ in range(4)] == [True, True, True, False]
    assert world.limiter.hit(lim, "other", start)  # per subject
    assert world.limiter.hit(lim, "s", start + timedelta(minutes=10))
    [item] = [i for i in world.limits_table.scan()["Items"] if i["n"] == 3]
    assert int(item["expiresAt"]) > int((start + timedelta(minutes=10)).timestamp())  # TTL past the window


def test_lifetime_counter_ignores_windows(world: World) -> None:
    for days in range(3):
        assert world.limiter.hit(limits.CHECKOUT_TOTAL, "chk_1", T0 + timedelta(days=days))
    assert not world.limiter.hit(limits.CHECKOUT_TOTAL, "chk_1", T0 + timedelta(days=5))


def test_subject_keys_depend_on_the_pepper(world: World) -> None:
    other = limits.Limiter(world.limits_table, b"another-pepper")
    assert other.subject_key("0000000000") != world.limiter.subject_key("0000000000")
    assert "0000000000" not in world.limiter.subject_key("0000000000")
