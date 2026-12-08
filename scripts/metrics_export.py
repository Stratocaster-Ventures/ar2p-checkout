"""Export CoDi charge metrics (counts by state, seconds from push to paid) as Markdown. Read-only.

One paginated `Scan` of the Charges table. The projection names only non-PII charge fields, so phones
(`phoneEnc`) and anything else never leave DynamoDB. Prints to stdout; nothing is written anywhere.

Run:  AWS_PROFILE=ar2p AWS_REGION=us-east-2 uv run --all-packages python scripts/metrics_export.py --stage dev
      (or --table <Charges table name>)
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import boto3
from boto3.dynamodb.types import TypeDeserializer

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from ar2p_checkout.charges.metrics import summarize, to_markdown
from ar2p_checkout.charges.repository import _from_item

FIELDS = ("chargeId", "shop", "orderId", "amountCentavos", "createdAt", "state", "requestedAt", "paidAt",
          "settledAt", "error")  # fmt: skip


def charges_table(stage: str) -> str:
    cfn = boto3.client("cloudformation")
    pages = cfn.get_paginator("list_stack_resources").paginate(StackName=f"AR2PCheckoutApp-{stage}")
    for page in pages:
        for r in page["StackResourceSummaries"]:
            logical, kind = r["LogicalResourceId"], r["ResourceType"]
            if logical.startswith("Charges") and kind.startswith("AWS::DynamoDB::"):
                return str(r["PhysicalResourceId"])
    sys.exit(f"no Charges table in AR2PCheckoutApp-{stage}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    group = ap.add_mutually_exclusive_group(required=True)
    group.add_argument("--stage")
    group.add_argument("--table")
    args = ap.parse_args()
    table = args.table or charges_table(args.stage)
    names = {f"#{i}": f for i, f in enumerate(FIELDS)}
    pages = (
        boto3.client("dynamodb")
        .get_paginator("scan")
        .paginate(
            TableName=table,
            ProjectionExpression=", ".join(names),
            ExpressionAttributeNames=names,
            FilterExpression="attribute_exists(#5)",  # charges only; order head items have no state
        )
    )
    deser = TypeDeserializer()
    items = [{k: deser.deserialize(v) for k, v in it.items()} for p in pages for it in p["Items"]]
    print(to_markdown(summarize(_from_item(i) for i in items), args.stage or table))


if __name__ == "__main__":
    main()
