"""The UCP Lambda pushes through worker.deps(), so its ChargeNeedsAttention must reach the worker's alarm."""

import json
from typing import Any

import pytest

from ar2p_checkout import worker
from ar2p_checkout.charges import Charge
from ar2p_checkout.ucp import api


class Ctx:
    function_name, memory_limit_in_mb, aws_request_id = "ucp", 256, "r1"
    invoked_function_arn = "arn:aws:lambda:us-east-1:000000000000:function:ucp"

    def get_remaining_time_in_millis(self) -> int:
        return 10_000


def test_an_uncertain_push_during_complete_is_flushed_under_service_worker(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # The namespace is read from the Lambda's env at import; tests import before setting it.
    monkeypatch.setattr(worker.metrics.provider, "namespace", "AR2PCheckout/test")
    monkeypatch.setenv("POWERTOOLS_SERVICE_NAME", "ucp-api")  # the UCP Lambda's own service name
    charge = Charge.__new__(Charge)
    object.__setattr__(charge, "charge_id", "c1")
    object.__setattr__(charge, "shop", "demo.myshopify.com")
    object.__setattr__(charge, "error", "pey_outcome_unknown")

    def complete_hits_an_uncertain_push(*_: Any) -> dict[str, Any]:
        worker._needs_attention(charge)  # what payment.push_charge calls on PeyOutcomeUnknown
        return {"statusCode": 200, "headers": {}, "body": "{}"}

    for dep in ("deps", "store", "platform"):
        monkeypatch.setattr(worker if dep == "deps" else api, dep, lambda: None)
    monkeypatch.setattr(api, "route", complete_hits_an_uncertain_push)
    api.handler({"rawPath": "/x", "requestContext": {"http": {"method": "POST"}}}, Ctx())

    emf = [json.loads(line) for line in capsys.readouterr().out.splitlines() if '"_aws"' in line]
    (blob,) = [b for b in emf if "ChargeNeedsAttention" in b]
    assert blob["ChargeNeedsAttention"] == [1.0] or blob["ChargeNeedsAttention"] == 1.0
    assert blob["service"] == "worker"  # the alarm's dimension (app_stack.py ChargeNeedsAttention)
