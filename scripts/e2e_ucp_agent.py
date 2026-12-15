"""Local end-to-end run of the agent path. No AWS account, no live Pey, no real store.

A fake platform client (an ES256 key it "publishes" through config) talks real HTTP to the UCP Lambda's router
behind a tiny server: catalog search → create checkout → complete with a signed purchase authorization →
the CoDi push goes to the Pey simulator (real HTTP, the `ar2p` Pey client) → the simulator's signed webhook →
`POST /pey/webhooks/{shopKey}` (the real Lambda handler) → jobs → worker → `orderMarkAsPaid` on the fake
Admin API → `GET /checkout-sessions/{id}` shows `completed` with the order.

- DynamoDB: DynamoDB Local (`E2E_DDB_URL`, default http://localhost:8000), tables prefixed, deleted at the end.
- Shopify: `tests/ucp/fake_shopify.py`, a stateful Admin GraphQL fake behind httpx.MockTransport.
- SQS: an in-memory queue with redelivery. KMS: identity "decryption" of plaintext test secrets.
- Pey: the `ar2p` simulator (test double), phones `000000000N` as knobs; no real number, no real money.

Run:  make ar2p-link AR2P=…  then  uv run --all-packages --frozen --group ar2p python scripts/e2e_ucp_agent.py
"""

# ruff: noqa: E501 - a test script with wide tables
from __future__ import annotations

import base64
import json
import os
import re
import secrets
import sys
import threading
import time
from collections import Counter
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import boto3
import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric import ec

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [
    str(ROOT),
    str(ROOT / "app"),
    str((ROOT / "vendor/ar2p/../../../tools/pey_sim/src").resolve()),
]

from pey_sim.server import Config, Simulator, make_handler  # noqa: E402

from ar2p.pey import PeyClient  # noqa: E402
from ar2p.webhooks import DynamoDedupeStore  # noqa: E402
from ar2p_checkout import payment, pey_webhooks, worker  # noqa: E402
from ar2p_checkout.charges import ChargeRepository  # noqa: E402
from ar2p_checkout.shops import ShopStore  # noqa: E402
from ar2p_checkout.ucp import api  # noqa: E402
from ar2p_checkout.ucp.auth import Platform, phone_binding  # noqa: E402
from ar2p_checkout.ucp.store import CheckoutStore  # noqa: E402
from tests.ucp.fake_shopify import FakeShopify  # noqa: E402

SHOP, SHOP_KEY = "e2e-demo.myshopify.com", "e2eshopkey000000000002"
CREDS = {"region_name": "us-east-1", "aws_access_key_id": "test", "aws_secret_access_key": "test"}
PLATFORM_PROFILE, ISSUER, KID = "https://platform.test/.well-known/ucp", "https://platform.test", "e2e-1"
ACTION = "dev.ar2p.codi_approval.await_bank_approval"
ROUTES = [
    (m, re.compile("^" + re.sub(r"\{(\w+)\}", r"(?P<\1>[^/]+)", p) + "$"), f"{m} {p}")
    for m, p in (r.split(" ", 1) for r in api.ROUTES)
]


def create_tables(ddb: Any, prefix: str) -> dict[str, str]:
    names = {k: f"{prefix}-{k}" for k in ("Charges", "Shops", "Events", "Checkouts")}
    specs = {
        "Charges": (
            "chargeId",
            {
                "byOrder": ("orderKey", "createdAt"),
                "byTxn": ("peyTransactionId",),
                "byStateDue": ("state", "expiresAt"),
            },
        ),
        "Shops": ("shop", {"byShopKey": ("shopKey",)}),
        "Events": ("eventKey", {}),
        "Checkouts": ("checkoutId", {"byShop": ("shop",)}),
    }
    for k, (pk, gsis) in specs.items():
        attrs = sorted({pk, *(a for ks in gsis.values() for a in ks)})
        kw: dict[str, Any] = {}
        if gsis:
            kw["GlobalSecondaryIndexes"] = [
                {
                    "IndexName": n,
                    "KeySchema": [
                        {"AttributeName": a, "KeyType": t}
                        for a, t in zip(ks, ("HASH", "RANGE")[: len(ks)], strict=True)
                    ],
                    "Projection": {"ProjectionType": "ALL"},
                }
                for n, ks in gsis.items()
            ]
        ddb.create_table(
            TableName=names[k],
            BillingMode="PAY_PER_REQUEST",
            KeySchema=[{"AttributeName": pk, "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": a, "AttributeType": "S"} for a in attrs],
            **kw,
        )
    return names


def serve(handler_cls: type[BaseHTTPRequestHandler]) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


CTX = type(
    "C",
    (),
    {
        "function_name": "local",
        "memory_limit_in_mb": 256,
        "invoked_function_arn": "local",
        "aws_request_id": "local",
    },
)()


class PlatformClient:
    """The AR2P MCP side, reduced to what the business sees: UCP-Agent, an ES256 key, signed authorizations."""

    def __init__(self, base: str) -> None:
        self.key = ec.generate_private_key(ec.SECP256R1())
        jwk = jwt.algorithms.ECAlgorithm.to_jwk(self.key.public_key(), as_dict=True)
        self.jwks = json.dumps({"keys": [jwk | {"kid": KID, "alg": "ES256"}]})
        self.http = httpx.Client(
            base_url=base, headers={"UCP-Agent": f'profile="{PLATFORM_PROFILE}"'}, timeout=30
        )
        self.n = 0

    def authorization(self, checkout_id: str, amount: int, phone: str, mandate: str = "mdt_01JE2E") -> str:
        self.n += 1
        now = int(time.time())
        claims = {
            "iss": ISSUER,
            "aud": "codi_push_e2e_demo",
            "sub": mandate,
            "jti": f"pa_e2e_{self.n}",
            "iat": now,
            "exp": now + 600,
            "checkout": {"type": "dev.ucp.shopping.checkout", "id": checkout_id},
            "amount": amount,
            "currency": "MXN",
            "phone_binding": phone_binding(mandate, phone),
            "mandate_limits": {"per_purchase": 500_000},
            "mandate_expires_at": "2027-02-28T23:59:59-06:00",
        }
        return jwt.encode(claims, self.key, algorithm="ES256", headers={"kid": KID})

    def complete(self, cid: str, amount: int, phone: str, auth_amount: int | None = None) -> dict[str, Any]:
        body = {
            "payment": {
                "instruments": [
                    {
                        "id": "pi_1",
                        "handler_id": "codi_push_e2e_demo",
                        "type": "codi_phone",
                        "credential": {"type": "codi_phone", "phone_number": phone},
                    }
                ]
            },
            "dev.ar2p.spending_mandate": {
                "authorization": self.authorization(cid, auth_amount or amount, phone)
            },
        }
        r = self.http.post(f"/s/{SHOP_KEY}/ucp/v1/checkout-sessions/{cid}/complete", json=body)
        assert r.status_code == 200, r.text
        return dict(r.json())

    def checkout(self, variant: str, qty: int = 1) -> dict[str, Any]:
        body = {
            "line_items": [{"item": {"id": variant, "price": 1}, "quantity": qty}],  # price is ignored
            "fulfillment": {
                "methods": [
                    {
                        "type": "shipping",
                        "destinations": [
                            {
                                "street_address": "Calle Falsa 123",
                                "address_locality": "Ciudad de México",
                                "address_region": "CMX",
                                "postal_code": "01000",
                                "address_country": "MX",
                            }
                        ],
                    }
                ]
            },
        }
        r = self.http.post(f"/s/{SHOP_KEY}/ucp/v1/checkout-sessions", json=body)
        assert r.status_code == 201, r.text
        return dict(r.json())

    def get(self, cid: str) -> dict[str, Any]:
        return dict(self.http.get(f"/s/{SHOP_KEY}/ucp/v1/checkout-sessions/{cid}").json())


def total(co: dict[str, Any]) -> int:
    return int(next(t["amount"] for t in co["totals"] if t["type"] == "total"))


def main() -> int:
    ddb_url = os.environ.get("E2E_DDB_URL", "http://localhost:8000")
    ddb = boto3.resource("dynamodb", endpoint_url=ddb_url, **CREDS)
    ddb_client = boto3.client("dynamodb", endpoint_url=ddb_url, **CREDS)
    names = create_tables(ddb, f"feat-ucp-business-endpoint-{secrets.token_hex(4)}")
    whsec = "whsec_" + base64.b64encode(os.urandom(24)).decode()
    ddb.Table(names["Shops"]).put_item(
        Item={
            "shop": SHOP,
            "shopKey": SHOP_KEY,
            "status": "ACTIVE",
            "name": "Demo",
            "autoSend": False,
            "expirationSec": 360,
            "numRefSeq": 0,
            "peyApiKey": b"e2e-key-not-real",
            "peyWebhookSecret": whsec.encode(),
            "accessToken": b"test-token-not-real",
            "agentSalesEnabled": True,
            "agentShippingFlat": "99.00",
        }
    )
    shops = ShopStore(ddb.Table(names["Shops"]), lambda blob, ctx: blob.decode())

    queue: list[tuple[dict[str, Any], int]] = []
    qlock = threading.Lock()
    pey_webhooks._shops = lambda: shops  # type: ignore[assignment]
    pey_webhooks._dedupe = lambda: DynamoDedupeStore(ddb_client, names["Events"])  # type: ignore[assignment]

    class FakeSqs:
        def send_message(self, QueueUrl: str, MessageBody: str) -> None:
            with qlock:
                queue.append((json.loads(MessageBody), 0))

    pey_webhooks._sqs = lambda: FakeSqs()  # type: ignore[assignment]
    os.environ["JOBS_QUEUE_URL"] = "local://jobs"

    class PeyWebhookHttp(BaseHTTPRequestHandler):
        def log_message(self, *a: Any) -> None:
            pass

        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers["content-length"]))
            event = {
                "pathParameters": {"shopKey": self.path.rsplit("/", 1)[1]},
                "headers": dict(self.headers.items()),
                "body": base64.b64encode(body).decode(),
                "isBase64Encoded": True,
            }
            status = int(pey_webhooks.handler(event, CTX)["statusCode"])
            self.send_response(status)
            self.end_headers()

    receiver = serve(PeyWebhookHttp)
    sim = Simulator(
        Config(
            webhook_url=f"http://127.0.0.1:{receiver.server_port}/pey/webhooks/{SHOP_KEY}",
            webhook_secret=whsec,
            pay_after=1.0,
            slow_seconds=5.0,
        )
    )
    sim_server = serve(make_handler(sim))
    sim_url = f"http://127.0.0.1:{sim_server.server_port}"

    shopify = FakeShopify(SHOP)
    mug = shopify.add(101, "Chica", "649.00")
    offset = timedelta(0)
    phones = {"0000000001", "0000000002", "0000000004", "0000000007"}
    deps = payment.Deps(
        repo=ChargeRepository(names["Charges"], names["Shops"], dynamodb=ddb),
        shops=shops,
        # Simulator only: the money cap is raised because no money can move; the phone allowlist stays on.
        pey_for=lambda s, payer=None: PeyClient(
            s.secret("peyApiKey"),
            base_url=sim_url,
            stage="dev",
            timeout=3.0,
            max_live_amount=Decimal("10000"),
            allowed_phones=phones,
        ),
        admin_for=lambda s: shopify.admin(),
        schedule_expiry=lambda c: None,
        needs_attention=lambda c: None,
        now=lambda: datetime.now(UTC) + offset,
    )
    checkout_store = CheckoutStore(ddb.Table(names["Checkouts"]))
    platform_holder: dict[str, Platform] = {}

    class UcpHttp(BaseHTTPRequestHandler):
        """Turns HTTP into the HTTP API v2 events API Gateway would send, and runs the real router."""

        def log_message(self, *a: Any) -> None:
            pass

        def _handle(self, method: str) -> None:
            length = int(self.headers.get("content-length") or 0)
            body = self.rfile.read(length).decode() if length else None
            for m, rx, key in ROUTES:
                match = rx.match(self.path)
                if m == method and match:
                    event = {
                        "routeKey": key,
                        "pathParameters": match.groupdict(),
                        "headers": dict(self.headers.items()),
                        "body": body,
                        "requestContext": {"domainName": f"127.0.0.1:{self.server.server_port}"},
                    }
                    out = api.route(event, deps, checkout_store, platform_holder.get("p"), "sandbox")
                    break
            else:
                out = {"statusCode": 404, "body": "{}"}
            self.send_response(out["statusCode"])
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(out["body"].encode())

        def do_GET(self) -> None:
            self._handle("GET")

        def do_POST(self) -> None:
            self._handle("POST")

        def do_PUT(self) -> None:
            self._handle("PUT")

    ucp_server = serve(UcpHttp)
    client = PlatformClient(f"http://127.0.0.1:{ucp_server.server_port}")
    platform_holder["p"] = Platform.from_config(PLATFORM_PROFILE, ISSUER, client.jwks)

    def drain(seconds: float) -> None:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            with qlock:
                item = queue.pop(0) if queue else None
            if item is None:
                time.sleep(0.2)
                continue
            msg, n = item
            try:
                worker.dispatch(deps, msg)
            except Exception as e:
                if n + 1 < 5:
                    print(f"  retry {msg['type']}: {type(e).__name__}")
                    time.sleep(0.5)
                    with qlock:
                        queue.append((msg, n + 1))

    def pushes_for(cid: str) -> int:
        item = checkout_store.get(cid) or {}
        return sum(
            1 for t in sim.transactions.values() if t["externalMetadata"].get("ref") == item.get("orderId")
        )

    print(f"UCP :{ucp_server.server_port}, simulator {sim_url} (TEST DOUBLE), DynamoDB {ddb_url}")
    rows: list[tuple[str, str, str, int, int, int, bool]] = []

    def row(name: str, cid: str | None, expected: str, got: str, extra_ok: bool = True) -> None:
        item = checkout_store.get(cid) if cid else None
        oid = (item or {}).get("orderId")
        marks = 1 if oid and shopify.orders.get(oid, {}).get("status") == "PAID" else 0
        rows.append(
            (
                name,
                expected,
                got,
                pushes_for(cid) if cid else 0,
                len([o for o in [oid] if o]),
                marks,
                got == expected and extra_ok,
            )
        )

    # 0. catalog search, and a stranger agent
    found = client.http.post(f"/s/{SHOP_KEY}/ucp/v1/catalog/search", json={"query": "taza"}).json()
    stranger = client.http.post(
        f"/s/{SHOP_KEY}/ucp/v1/catalog/search",
        json={"query": "taza"},
        headers={"UCP-Agent": 'profile="https://evil.test/.well-known/ucp"'},
    ).status_code
    rows.append(
        (
            "catalog search (allowlisted agent / stranger)",
            "1 product / 403",
            f"{len(found['products'])} product / {stranger}",
            0,
            0,
            0,
            len(found["products"]) == 1 and stranger == 403,
        )
    )

    # 1. pays on time; complete sent twice
    a = client.checkout(mug, 2)
    first = client.complete(a["id"], total(a), "0000000001")
    again = client.complete(a["id"], total(a), "0000000001")
    same_action = first.get("actions") == again.get("actions") and ACTION in first.get("actions", {})
    # 2. bad authorization (agent tries to pay less): refused, no order, no push
    b = client.checkout(mug, 1)
    refused = client.complete(b["id"], total(b), "0000000001", auth_amount=total(b) - 100)
    # 3. Pey 429 on every create: recoverable, complete again, until the third rejection
    c = client.checkout(mug, 1)
    c1 = client.complete(c["id"], total(c), "0000000004")
    # 4. duplicate webhooks (same webhook-id three times, the first before our create returns)
    d = client.checkout(mug, 1)
    client.complete(d["id"], total(d), "0000000007")
    # 5. never pays → expired → resend with a new authorization
    e = client.checkout(mug, 1)
    client.complete(e["id"], total(e), "0000000002")

    drain(8)  # webhooks → PEY_PAID jobs → settle
    paid = client.get(a["id"])
    row(
        "pays on time (complete x2 → same Action)",
        a["id"],
        "completed",
        paid["status"],
        same_action and paid.get("order") is not None,
    )
    row(
        "authorization for a lower amount",
        b["id"],
        "ready_for_complete",
        refused["status"],
        "AUTH_WRONG_AMOUNT" in refused.get("messages", [{}])[0].get("content", ""),
    )
    row("Pey 429 on create (1st complete)", c["id"], "incomplete", c1["status"])
    row("duplicate webhooks", d["id"], "completed", client.get(d["id"])["status"])

    offset = timedelta(seconds=400)  # the expiry timer fires
    item = checkout_store.get(e["id"]) or {}
    charge = deps.repo.head(SHOP, item["orderId"])
    assert charge is not None
    with qlock:
        queue.append(({"type": "EXPIRY_CHECK", "chargeId": charge.charge_id}, 0))
    drain(2)
    expired = client.get(e["id"])
    row(
        "never pays → expired",
        e["id"],
        "incomplete",
        expired["status"],
        expired.get("messages", [{}])[0].get("code") == "codi_request_expired",
    )
    resent = client.complete(e["id"], total(e), "0000000002")
    row(
        "resend after expiry (new authorization)",
        e["id"],
        "complete_in_progress",
        resent["status"],
        pushes_for(e["id"]) == 2,
    )

    print(
        "\n| Scenario | Expected status | Final status | Pey pushes | Shopify orders | Order paid | Result |\n|---|---|---|---|---|---|---|"
    )
    for name, exp, got, pushes, orders, marks, ok in rows:
        print(f"| {name} | `{exp}` | `{got}` | {pushes} | {orders} | {marks} | {'PASS' if ok else 'FAIL'} |")
    print(f"\nShopify calls: {dict(shopify.calls)}; Pey transactions: {len(sim.transactions)}")
    events = ddb.Table(names["Events"]).scan()["Items"]
    print(
        f"Events rows (pey#webhook-id dedupe): {len(events)}, states {Counter(e_['state'] for e_ in events)}"
    )

    for n in names.values():
        ddb.Table(n).delete()
    for s in (ucp_server, sim_server, receiver):
        s.shutdown()
    ok = all(r[-1] for r in rows)
    print("\nE2E", "PASSED" if ok else "FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
