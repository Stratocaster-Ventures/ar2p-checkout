"""Local end-to-end run of the Shopify webhook Lambda over real HTTP. No AWS account, no Shopify.

- DynamoDB: DynamoDB Local on localhost:8000 (`make up`), table prefixed with the branch name, then deleted.
- SQS + Secrets Manager: an in-process moto server (stand-in; needs `moto[server]`).
- The handler is served by a tiny HTTP server that builds an API Gateway HTTP API v2.0 event per request.

Run:  uv run --all-packages --with "moto[server]" python scripts/e2e_shopify_webhooks.py
"""

# ruff: noqa: S106 - dummy local credentials and a secret *name*, nothing real
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import socket
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import boto3
import httpx
from moto.server import ThreadedMotoServer

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def main() -> int:
    branch = subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"],  # noqa: S607
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    table = f"{branch.replace('/', '-')}-Events"
    moto_port, app_port = free_port(), free_port()
    moto = ThreadedMotoServer(port=moto_port, verbose=False)
    moto.start()
    os.environ.update(
        AWS_DEFAULT_REGION="us-east-1",
        AWS_ACCESS_KEY_ID="local",
        AWS_SECRET_ACCESS_KEY="local",
        AWS_ENDPOINT_URL_DYNAMODB="http://localhost:8000",
        AWS_ENDPOINT_URL_SQS=f"http://127.0.0.1:{moto_port}",
        AWS_ENDPOINT_URL_SECRETS_MANAGER=f"http://127.0.0.1:{moto_port}",
        SHOPIFY_CLIENT_SECRET_NAME="/local/ar2p-checkout/shopify-client-secret",
        EVENTS_TABLE_NAME=table,
    )
    for svc in ("dynamodb", "sqs", "secretsmanager"):  # refuse to run against real AWS (not an assert: -O)
        if "amazonaws.com" in boto3.client(svc).meta.endpoint_url:
            sys.exit(f"refusing to run: {svc} endpoint resolves to real AWS")
    client_secret = secrets.token_hex(16)  # generated per run, never printed
    boto3.client("secretsmanager").create_secret(
        Name=os.environ["SHOPIFY_CLIENT_SECRET_NAME"], SecretString=client_secret
    )
    sqs = boto3.client("sqs")
    queue_url = sqs.create_queue(QueueName="jobs")["QueueUrl"]
    os.environ["JOBS_QUEUE_URL"] = queue_url
    ddb = boto3.client("dynamodb")
    ddb.create_table(
        TableName=table,
        KeySchema=[{"AttributeName": "eventKey", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "eventKey", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )

    from ar2p_checkout.shopify_webhooks import handler  # after env is set

    class Ctx:
        function_name, memory_limit_in_mb, aws_request_id = "shopify-webhooks", 256, "local"
        invoked_function_arn = "arn:aws:lambda:us-east-1:000000000000:function:shopify-webhooks"

    class Api(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            raw = self.rfile.read(int(self.headers.get("content-length", 0)))
            event = {
                "version": "2.0",
                "rawPath": self.path,
                "headers": {k.lower(): v for k, v in self.headers.items()},
                "requestContext": {"http": {"method": "POST", "path": self.path}},
                # API Gateway base64-encodes when it can't treat the body as text; exercise that path.
                "body": base64.b64encode(raw).decode(),
                "isBase64Encoded": True,
            }
            resp = handler(event, Ctx())
            self.send_response(resp["statusCode"])
            self.end_headers()

        def log_message(self, *_: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", app_port), Api)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{app_port}/shopify/webhooks"

    def post(topic: str, webhook_id: str, body: bytes, *, signed: bool = True, tamper: bool = False) -> int:
        digest = hmac.new(client_secret.encode(), body, hashlib.sha256).digest()
        headers = {
            "Content-Type": "application/json",
            "X-Shopify-Topic": topic,
            "X-Shopify-Shop-Domain": "ar2p-dev.myshopify.com",
            "X-Shopify-Webhook-Id": webhook_id,
            "X-Shopify-API-Version": "2026-10",
        }
        if signed:
            headers["X-Shopify-Hmac-Sha256"] = base64.b64encode(digest).decode()
        return httpx.post(url, content=body + (b" " if tamper else b""), headers=headers).status_code

    order = json.dumps({"id": 1, "name": "#1001", "note": "Envío"}, ensure_ascii=False).encode()
    try:
        results = {
            "orders/create signed": post("orders/create", "wh-1", order),
            "same delivery again (duplicate)": post("orders/create", "wh-1", order),
            "unsigned": post("orders/create", "wh-2", order, signed=False),
            "tampered body": post("orders/create", "wh-3", order, tamper=True),
            "customers/redact (GDPR)": post("customers/redact", "wh-4", b'{"shop_id":1}'),
            "products/update (unknown topic)": post("products/update", "wh-5", b"{}"),
        }
        msgs = sqs.receive_message(QueueUrl=queue_url, MaxNumberOfMessages=10)["Messages"]
        dedupe_keys = sorted(i["eventKey"]["S"] for i in ddb.scan(TableName=table)["Items"])
        print(json.dumps({"table": table, "responses": results}, indent=2, ensure_ascii=False))
        print("queued:", [(m["topic"], m["webhookId"]) for m in (json.loads(x["Body"]) for x in msgs)])
        print("dedupe keys:", dedupe_keys)
        ok = (
            list(results.values()) == [200, 200, 401, 401, 200, 200]
            and len(msgs) == 2
            and dedupe_keys == ["shopify#wh-1", "shopify#wh-4"]
        )
        print("RESULT:", "PASS" if ok else "FAIL")
        return 0 if ok else 1
    finally:
        server.shutdown()
        ddb.delete_table(TableName=table)
        moto.stop()


if __name__ == "__main__":
    raise SystemExit(main())
