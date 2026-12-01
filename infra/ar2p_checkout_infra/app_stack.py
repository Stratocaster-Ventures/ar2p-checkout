from typing import Any

import aws_cdk as cdk
from constructs import Construct


class CheckoutAppStack(cdk.Stack):
    """AR2P Checkout: app home, webhooks, extension API, UCP API, worker. Resources land per feature PR."""

    def __init__(self, scope: Construct, construct_id: str, *, stage: str, **kwargs: Any) -> None:
        super().__init__(scope, construct_id, **kwargs)
        cdk.Tags.of(self).add("project", "ar2p-checkout")
        cdk.Tags.of(self).add("stage", stage)
