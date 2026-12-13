"""Verify a tier-0 agent's claimed `UCP-Agent` profile (UCP 2026-08-25 overview, "Fetching"; S21, ADR 014).

The spec: a business MUST fetch and validate a platform profile it receives, unless cached; reject non-HTTPS
URLs, follow no redirects, refuse special-use IPs (checking the resolved address against DNS rebinding), bound
the body (no lower than 128 KiB), and if the profile can't be fetched or fails validation, MUST reject the
request: `invalid_profile_url` (400), `profile_unreachable` (424), `profile_malformed` (422).

A verified profile never raises the tier: it is a rate-limit key and a log field, nothing more. An agent that
sends no `UCP-Agent` header at all is anonymous (our policy; the spec only says platforms MUST send one).
"""

from __future__ import annotations

import ipaddress
import json
import re
import socket
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from typing import Any
from urllib.parse import urlsplit

import httpx

from ar2p_checkout.ucp.common import UcpError

MAX_BYTES = 128 * 1024  # the spec's floor for the bound
DEADLINE = 3.0  # seconds for the whole fetch, DNS included (getaddrinfo has no timeout of its own)
OK_TTL, FAIL_TTL = 300, 60  # per-instance cache; the spec's TTL floor is 60 s
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
# IPv6 ranges that embed an IPv4 address: `is_global` judges the v6 prefix, so a private v4 inside would pass.
_EMBEDS_V4 = tuple(
    ipaddress.ip_network(n) for n in ("64:ff9b::/96", "64:ff9b:1::/48", "::/96", "::ffff:0:0/96")
)
_POOL = ThreadPoolExecutor(
    max_workers=4, thread_name_prefix="ucp-profile"
)  # hung fetches can't pile up past 4

_cache: dict[str, tuple[float, UcpError | None]] = {}


def _bad_url() -> UcpError:
    return UcpError(400, "invalid_profile_url", "El perfil UCP del agente no es una URL https válida.")


def _unreachable() -> UcpError:
    return UcpError(424, "profile_unreachable", "No pudimos leer el perfil UCP del agente.")


def _malformed() -> UcpError:
    return UcpError(422, "profile_malformed", "El perfil UCP del agente no es válido.")


def _public_ip(host: str) -> str:
    """Resolve `host`; refuse if ANY answer isn't globally routable (a mixed answer is refused whole)."""
    try:
        infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    except OSError:
        raise _bad_url() from None  # "unresolvable" is invalid_profile_url in the spec's table
    ips = [ipaddress.ip_address(str(i[4][0]).split("%")[0]) for i in infos]
    if not ips or not all(ip.is_global and not any(ip in n for n in _EMBEDS_V4) for ip in ips):
        raise _bad_url()
    return str(ips[0])


def check_url(url: str) -> tuple[str, str]:
    """(hostname, path?query) of an acceptable profile URL: https on 443, a DNS name, no userinfo/fragment."""
    p = urlsplit(url)
    if p.scheme != "https" or not p.hostname or p.username or p.password or p.fragment:
        raise _bad_url()
    try:
        port = p.port
    except ValueError:
        raise _bad_url() from None
    if port not in (None, 443):
        raise _bad_url()
    try:
        ipaddress.ip_address(p.hostname)
    except ValueError:
        return p.hostname, (p.path or "/") + (f"?{p.query}" if p.query else "")
    raise _bad_url()  # IP literals: a profile lives on a named origin


def fetch(url: str) -> dict[str, Any]:
    """GET the profile: the connection goes to the IP we checked (Host + SNI keep TLS on the name), so a DNS
    answer that changes between check and connect can't reach an internal address. Raw bytes are capped.

    One budget of DEADLINE seconds covers DNS, connect and every read: httpx's timeout is per read, so a
    server that drips a byte at a time would otherwise hold this (pool) thread far past `verify`'s wait.
    shortcut: a getaddrinfo that hangs can't be interrupted from Python; the 4-thread pool bounds it."""
    deadline = time.monotonic() + DEADLINE
    host, path = check_url(url)
    ip = _public_ip(host)
    left = deadline - time.monotonic()
    if left <= 0:
        raise _unreachable()
    target = f"https://{f'[{ip}]' if ':' in ip else ip}{path}"
    body = b""
    try:
        with (
            httpx.Client(timeout=left, follow_redirects=False) as c,
            c.stream(
                "GET",
                target,
                headers={"Host": host, "Accept": "application/json", "Accept-Encoding": "identity"},
                extensions={"sni_hostname": host},
            ) as r,
        ):
            if r.status_code != 200:  # 3xx included: the spec forbids following redirects
                raise _unreachable()
            if r.headers.get("content-encoding", "identity").lower() != "identity":
                raise _malformed()  # a compressed body could expand past the cap
            for chunk in r.iter_raw():
                body += chunk
                if len(body) > MAX_BYTES:
                    raise _malformed()
                if time.monotonic() > deadline:
                    raise _unreachable()
    except httpx.HTTPError:
        raise _unreachable() from None
    try:
        doc = json.loads(body)
    except ValueError:
        raise _malformed() from None
    validate(doc)
    return doc  # type: ignore[no-any-return]


def validate(doc: Any) -> None:
    """The platform profile's required shape (profile.json#platform_schema, ucp.json): `ucp.version` (a date),
    `ucp.services` and `ucp.payment_handlers` (objects, present even when empty), optional `keys[]`.
    shortcut: structural check, not the full JSON Schema (jsonschema isn't a runtime dependency)."""
    ucp = doc.get("ucp") if isinstance(doc, dict) else None
    ok = (
        isinstance(ucp, dict)
        and isinstance(ucp.get("version"), str)
        and _DATE.fullmatch(ucp["version"]) is not None
        and isinstance(ucp.get("services"), dict)
        and isinstance(ucp.get("payment_handlers"), dict)
        and isinstance(doc.get("keys", []), list)
    )
    if not ok:
        raise _malformed()


def verify(
    url: str, fetcher: Callable[[str], dict[str, Any]] = fetch, clock: Callable[[], float] = time.monotonic
) -> None:
    """Raise the spec's UcpError if the profile at `url` can't be fetched or validated. Cached both ways."""
    now = clock()
    hit = _cache.get(url)
    if hit and hit[0] > now:
        if hit[1] is not None:
            raise UcpError(hit[1].status, hit[1].code, hit[1].content)  # a fresh error, not the cached one
        return
    err: UcpError | None = None
    try:
        _POOL.submit(fetcher, url).result(timeout=DEADLINE)  # an abandoned thread finishes on its own
    except UcpError as e:
        err = e
    except FutureTimeout:
        err = _unreachable()
    except Exception:  # any other failure is an unreadable profile, never a 500
        err = _unreachable()
    if len(_cache) > 1000:  # per-instance memory bound against agents that vary the URL
        _cache.clear()
    _cache[url] = (now + (FAIL_TTL if err else OK_TTL), err)
    if err is not None:
        raise err
