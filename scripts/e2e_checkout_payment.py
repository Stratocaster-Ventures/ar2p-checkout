"""Local end-to-end run of the CoDi checkout path. No AWS account, no live Pey, no real store.

orders/create job → worker → Pey simulator `POST /codi/pn` (real HTTP, the `ar2p` Pey client) → the simulator's
signed webhook → `POST /pey/webhooks/{shopKey}` (the real Lambda handler behind a tiny HTTP server) → jobs →
worker → respx-mocked Shopify Admin GraphQL `orderMarkAsPaid`.

- DynamoDB: DynamoDB Local (`E2E_DDB_URL`, default http://localhost:8000), tables prefixed, deleted at the end.
- SQS: an in-memory queue with redelivery (RetryLater → back of the queue, max 5 receives, then "DLQ").
- KMS: the shop's secrets are stored as plaintext bytes and "decrypted" by identity (local only).
- Pey: the `ar2p` simulator (test double, `X-Pey-Simulator: true`), run in-process so the "pays late" case can
  use its own pay-and-deliver code. Phones are `000000000N` knobs; no real number, no real money.
- Time: the expiry check runs with the worker's clock moved past `expires_at + 30 s`.

Run:  make ar2p-link AR2P=…  then  uv run --all-packages --frozen --group ar2p python scripts/e2e_checkout_payment.py
"""

# ruff: noqa: E501 - a test script with wide tables and docs
from __future__ import annotations

import base64
import json
import os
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
import respx

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "app"), str((ROOT / "vendor/ar2p/../../../tools/pey_sim/src").resolve())]

from pey_sim.server import Config, Simulator, make_handler  # noqa: E402

from ar2p.pey import PeyClient  # noqa: E402
from ar2p.webhooks import DynamoDedupeStore  # noqa: E402
from ar2p_checkout import payment, pey_webhooks, worker  # noqa: E402
from ar2p_checkout.charges import ChargeRepository, State  # noqa: E402
from ar2p_checkout.shopify_admin import ShopifyAdmin  # noqa: E402
from ar2p_checkout.shops import ShopStore  # noqa: E402

SHOP, SHOP_KEY, METHOD = "e2e-demo.myshopify.com", "e2eshopkey000000000001", "Pagar con CoDi (pey)"
CREDS = {"region_name": "us-east-1", "aws_access_key_id": "test", "aws_secret_access_key": "test"}
ADMIN_URL = f"https://{SHOP}/admin/api/2026-10/graphql.json"
# scenario → (order id, phone knob or None for "no phone", expected final state)
# Settled by the webhook, before any expiry check runs:
BY_WEBHOOK = {"2001", "2002", "2007"}
SCENARIOS = {
    "pays on time": ("2001", "0000000001", State.SETTLED),
    "pays twice (same webhook-id 3x, 1st before create returns)": ("2002", "0000000007", State.SETTLED),
    "pays late (after EXPIRED)": ("2003", "0000000002", State.SETTLED),
    "never pays": ("2004", "0000000002", State.EXPIRED),
    "webhook lost, poll finds PAID": ("2005", "0000000008", State.SETTLED),
    "429 on create": ("2006", "0000000004", State.FAILED),
    "timeout on create (txn created, response stalls)": ("2007", "0000000006", State.SETTLED),
    "no phone on the order": ("2008", None, State.FAILED),
}


class ShopifyMock:
    """Stateful Admin GraphQL double: orders start PENDING; orderMarkAsPaid flips them to PAID and is counted."""

    def __init__(self) -> None:
        self.status: dict[str, str] = {}
        self.phones: dict[str, str | None] = {}
        self.mark_calls: Counter[str] = Counter()
        self.router = respx.MockRouter(assert_all_called=False)
        self.router.post(ADMIN_URL).mock(side_effect=self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["X-Shopify-Access-Token"] == "e2e-token-not-real"
        body = json.loads(request.content)
        if "orderMarkAsPaid" in body["query"]:
            oid = body["variables"]["input"]["id"].rsplit("/", 1)[1]
            self.mark_calls[oid] += 1
            self.status[oid] = "PAID"
            out = {
                "orderMarkAsPaid": {"order": {"id": oid, "displayFinancialStatus": "PAID"}, "userErrors": []}
            }
            return httpx.Response(200, json={"data": out})
        oid = body["variables"]["id"].rsplit("/", 1)[1]
        order = {
            "id": f"gid://shopify/Order/{oid}",
            "name": f"#{oid}",
            "phone": self.phones.get(oid),
            "paymentGatewayNames": [METHOD],
            "displayFinancialStatus": self.status[oid],
            "cancelledAt": None,
            "totalOutstandingSet": {"shopMoney": {"amount": "0.0" if self.status[oid] == "PAID" else "649.00",
                                                  "currencyCode": "MXN"}},
            "shippingAddress": None,
            "billingAddress": None,
            "customer": None,
        }  # fmt: skip
        return httpx.Response(200, json={"data": {"order": order}})


def create_tables(ddb: Any, prefix: str) -> dict[str, str]:
    names = {k: f"{prefix}-{k}" for k in ("Charges", "Shops", "Events")}

    def table(name: str, pk: str, attrs: list[str], gsis: list[tuple[str, list[tuple[str, str]]]]) -> None:
        kw: dict[str, Any] = {}
        if gsis:
            kw["GlobalSecondaryIndexes"] = [
                {"IndexName": n, "KeySchema": [{"AttributeName": a, "KeyType": t} for a, t in ks],
                 "Projection": {"ProjectionType": "ALL"}}
                for n, ks in gsis
            ]  # fmt: skip
        ddb.create_table(
            TableName=name, BillingMode="PAY_PER_REQUEST",
            KeySchema=[{"AttributeName": pk, "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": a, "AttributeType": "S"} for a in [pk, *attrs]], **kw,
        )  # fmt: skip

    table(names["Charges"], "chargeId", ["orderKey", "createdAt", "peyTransactionId", "state", "expiresAt"], [
        ("byOrder", [("orderKey", "HASH"), ("createdAt", "RANGE")]),
        ("byTxn", [("peyTransactionId", "HASH")]),
        ("byStateDue", [("state", "HASH"), ("expiresAt", "RANGE")]),
    ])  # fmt: skip
    table(names["Shops"], "shop", ["shopKey"], [("byShopKey", [("shopKey", "HASH")])])
    table(names["Events"], "eventKey", [], [])
    return names


def serve(handler_cls: type[BaseHTTPRequestHandler]) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def main() -> int:
    ddb_url = os.environ.get("E2E_DDB_URL", "http://localhost:8000")
    ddb = boto3.resource("dynamodb", endpoint_url=ddb_url, **CREDS)
    ddb_client = boto3.client("dynamodb", endpoint_url=ddb_url, **CREDS)  # low-level, like the Lambda
    names = create_tables(ddb, f"feat-codi-checkout-payment-{secrets.token_hex(4)}")
    whsec = "whsec_" + base64.b64encode(os.urandom(24)).decode()
    ddb.Table(names["Shops"]).put_item(Item={
        "shop": SHOP, "shopKey": SHOP_KEY, "status": "ACTIVE", "name": "Demo", "autoSend": True,
        "expirationSec": 360, "numRefSeq": 0, "peyApiKey": b"e2e-key-not-real",
        "peyWebhookSecret": whsec.encode(), "accessToken": b"e2e-token-not-real",
    })  # fmt: skip
    shops = ShopStore(ddb.Table(names["Shops"]), lambda blob, ctx: blob.decode())

    # Jobs queue (stands in for SQS) and the Pey webhook Lambda behind HTTP.
    queue: list[tuple[dict[str, Any], int]] = []
    qlock = threading.Lock()
    webhook_status: Counter[int] = Counter()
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
                "body": base64.b64encode(body).decode(), "isBase64Encoded": True,
                "requestContext": {"http": {"method": "POST"}},
            }  # fmt: skip
            ctx = type("C", (), {"function_name": "pey-webhooks", "memory_limit_in_mb": 256,
                                 "invoked_function_arn": "local", "aws_request_id": "local"})()  # fmt: skip
            status = int(pey_webhooks.handler(event, ctx)["statusCode"])
            webhook_status[status] += 1
            self.send_response(status)
            self.end_headers()

    receiver = serve(PeyWebhookHttp)
    sim = Simulator(Config(
        webhook_url=f"http://127.0.0.1:{receiver.server_port}/pey/webhooks/{SHOP_KEY}",
        webhook_secret=whsec, pay_after=1.0, slow_seconds=5.0,
    ))  # fmt: skip
    sim_server = serve(make_handler(sim))
    sim_url = f"http://127.0.0.1:{sim_server.server_port}"

    shopify = ShopifyMock()
    offset = timedelta(0)
    attention: list[str] = []
    scheduled: list[str] = []
    test_phones = {p for _, p, _ in SCENARIOS.values() if p}
    deps = payment.Deps(
        repo=ChargeRepository(names["Charges"], names["Shops"], dynamodb=ddb),
        shops=shops,
        # Simulator only: the money cap is raised because no money can move; the phone allowlist stays on.
        pey_for=lambda s, payer=None: PeyClient(s.secret("peyApiKey"), base_url=sim_url, stage="dev", timeout=3.0,
                                    max_live_amount=Decimal("1000"), allowed_phones=test_phones),
        admin_for=lambda s: ShopifyAdmin(s.shop, s.secret("accessToken"),
                                         http=httpx.Client(transport=httpx.MockTransport(shopify.router.handler))),
        schedule_expiry=lambda c: scheduled.append(c.charge_id),
        needs_attention=lambda c: attention.append(c.charge_id),
        now=lambda: datetime.now(UTC) + offset,
    )  # fmt: skip

    dlq: list[dict[str, Any]] = []
    receives: Counter[str] = Counter()

    def drain(seconds: float) -> None:
        """Run the worker over the queue for `seconds`; RetryLater goes back with a short 'visibility' delay."""
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            with qlock:
                item = queue.pop(0) if queue else None
            if item is None:
                time.sleep(0.2)
                continue
            msg, n = item
            receives[msg["type"]] += 1
            try:
                worker.dispatch(deps, msg)
            except Exception as e:  # SQS semantics: anything raised is redelivered, 5 receives → DLQ
                if n + 1 >= 5:
                    dlq.append(msg)
                else:
                    print(f"  retry {msg['type']}: {type(e).__name__}: {e}")
                    time.sleep(0.5)
                    with qlock:
                        queue.append((msg, n + 1))

    def order_job(oid: str) -> dict[str, Any]:
        payload = json.dumps({"id": int(oid), "payment_gateway_names": [METHOD]})
        return {"type": "SHOPIFY_WEBHOOK", "topic": "orders/create", "shop": SHOP, "payload": payload}

    print(f"Simulator {sim_url} (TEST DOUBLE), webhooks → :{receiver.server_port}, DynamoDB {ddb_url}")
    for oid, phone, _ in SCENARIOS.values():
        shopify.status[oid], shopify.phones[oid] = "PENDING", phone
        with qlock:
            queue.extend([(order_job(oid), 0), (order_job(oid), 0)])  # Shopify delivered it twice
    drain(25)  # pushes, 429 retries, the slow create, on-time payments

    repo = deps.repo
    charge_of = {oid: repo.head(SHOP, oid) for oid, _, _ in SCENARIOS.values()}
    before_expiry = {oid: c.state if c else None for oid, c in charge_of.items()}

    # Expiry timers fire: move the worker's clock past expires_at + 30 s and deliver EXPIRY_CHECK jobs.
    offset = timedelta(seconds=400)
    for c in charge_of.values():
        if c is not None:
            with qlock:
                queue.append(({"type": "EXPIRY_CHECK", "chargeId": c.charge_id}, 0))
    drain(5)

    # "Pays late": the buyer approves after we marked it EXPIRED; the simulator pays and signs the webhook.
    late = charge_of[SCENARIOS["pays late (after EXPIRED)"][0]]
    assert late is not None and late.pey_transaction_id is not None
    txn = sim.store.mark_paid(late.pey_transaction_id)  # the simulator keeps its state in `sim.store`
    sim._deliver("msg_late_" + secrets.token_hex(4), sim._event(txn, "codi.pn.payment_received"))
    with qlock:
        queue.append(({"type": "SWEEP"}, 0))
    drain(5)

    rows, ok = [], True
    for name, (oid, phone, expected) in SCENARIOS.items():
        c = repo.head(SHOP, oid)
        state = c.state if c else None
        pushes = sum(1 for t in sim.store.newest_first() if t["externalMetadata"].get("ref") == oid)
        good = state is expected and shopify.mark_calls[oid] == (1 if expected is State.SETTLED else 0)
        good = good and pushes <= 1
        if oid in BY_WEBHOOK:
            good = good and before_expiry[oid] is State.SETTLED
        ok &= good
        rows.append(f"| {name} | `{phone or '—'}` | {before_expiry[oid]} | {state} | {pushes} | "
                    f"{shopify.mark_calls[oid]} | "
                    f"{shopify.status[oid]} | {'PASS' if good else 'FAIL'} |")  # fmt: skip
    print("\n| Scenario | Phone knob | Before expiry check | Final charge state | Pey transactions | "
          "orderMarkAsPaid calls | Shopify order | Result |\n|---|---|---|---|---|---|---|---|")  # fmt: skip
    print("\n".join(rows))
    print(f"\nWebhook HTTP statuses: {dict(webhook_status)}; jobs received: {dict(receives)}; DLQ: {len(dlq)}; "
          f"NEEDS_ATTENTION metrics: {len(attention)}; expiry schedules requested: {len(scheduled)}")  # fmt: skip
    events = ddb.Table(names["Events"]).scan()["Items"]
    print(f"Events rows (pey#webhook-id dedupe): {len(events)}, states {Counter(e['state'] for e in events)}")

    for n in names.values():
        ddb.Table(n).delete()
    sim_server.shutdown()
    receiver.shutdown()
    print("\nE2E", "PASSED" if ok and not dlq else "FAILED")
    return 0 if ok and not dlq else 1


if __name__ == "__main__":
    raise SystemExit(main())
