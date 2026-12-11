"""DynamoDB fixtures: moto (always) and DynamoDB Local on :8000 (skipped cleanly when it isn't running)."""

import os
import uuid
from collections.abc import Iterator
from typing import Any

import boto3
import pytest
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from moto import mock_aws

from ar2p_checkout.charges import ChargeRepository

SHOP = "demo.myshopify.com"
FAKE_CREDS = {"region_name": "us-east-1", "aws_access_key_id": "test", "aws_secret_access_key": "test"}
LOCAL_URL = "http://localhost:8000"
BRANCH_PREFIX = "feat-charge-fsm"


@pytest.fixture(autouse=True)
def _no_real_aws(monkeypatch: pytest.MonkeyPatch) -> None:
    """Dummy creds only; refuse any endpoint override that points at real AWS."""
    for k, v in os.environ.items():
        if k.startswith("AWS_ENDPOINT_URL") and "amazonaws.com" in v:
            pytest.fail(f"{k} points at real AWS")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "test")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test")
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    monkeypatch.delenv("AWS_SESSION_TOKEN", raising=False)


def create_tables(ddb: Any, prefix: str) -> tuple[str, str]:
    """Charges and Shops as in docs/architecture.md §7, GSIs included so key-type mistakes fail the write."""
    charges, shops = f"{prefix}-Charges", f"{prefix}-Shops"
    s = "S"
    ddb.create_table(
        TableName=charges,
        BillingMode="PAY_PER_REQUEST",
        KeySchema=[{"AttributeName": "chargeId", "KeyType": "HASH"}],
        AttributeDefinitions=[
            {"AttributeName": n, "AttributeType": s}
            for n in ("chargeId", "orderKey", "createdAt", "peyTransactionId", "state", "expiresAt")
        ],
        GlobalSecondaryIndexes=[
            {
                "IndexName": name,
                "KeySchema": [{"AttributeName": a, "KeyType": t} for a, t in keys],
                "Projection": {"ProjectionType": "ALL"},
            }
            for name, keys in [
                ("byOrder", [("orderKey", "HASH"), ("createdAt", "RANGE")]),
                ("byTxn", [("peyTransactionId", "HASH")]),
                ("byStateDue", [("state", "HASH"), ("expiresAt", "RANGE")]),
            ]
        ],
    )
    ddb.create_table(
        TableName=shops,
        BillingMode="PAY_PER_REQUEST",
        KeySchema=[{"AttributeName": "shop", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "shop", "AttributeType": s}],
    )
    ddb.Table(shops).put_item(Item={"shop": SHOP, "status": "ACTIVE"})
    return charges, shops


@pytest.fixture
def moto_repo() -> Iterator[ChargeRepository]:
    with mock_aws():
        ddb = boto3.resource("dynamodb", **FAKE_CREDS)
        charges, shops = create_tables(ddb, "moto")
        yield ChargeRepository(charges, shops, dynamodb=ddb)


@pytest.fixture
def local_ddb() -> Iterator[Any]:
    ddb = boto3.resource(
        "dynamodb",
        endpoint_url=LOCAL_URL,
        config=Config(
            connect_timeout=1, read_timeout=10, retries={"max_attempts": 0}, max_pool_connections=32
        ),
        **FAKE_CREDS,
    )
    try:
        ddb.meta.client.list_tables(Limit=1)
    except (BotoCoreError, ClientError) as e:
        if os.environ.get("CI"):
            pytest.fail(f"DynamoDB Local must run in CI (service on {LOCAL_URL}): {type(e).__name__}")
        pytest.skip(f"DynamoDB Local not reachable at {LOCAL_URL}: {type(e).__name__}")
    prefix = f"{BRANCH_PREFIX}-{uuid.uuid4().hex[:8]}"
    names = create_tables(ddb, prefix)
    yield ddb, names
    for n in names:
        ddb.Table(n).delete()


@pytest.fixture
def local_repo(local_ddb: Any) -> ChargeRepository:
    ddb, (charges, shops) = local_ddb
    return ChargeRepository(charges, shops, dynamodb=ddb)
