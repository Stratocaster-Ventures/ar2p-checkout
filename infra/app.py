import aws_cdk as cdk

from ar2p_checkout_infra.app_stack import CheckoutAppStack

app = cdk.App()
stage = app.node.try_get_context("stage") or "dev"
if stage not in {"dev", "prod"}:
    raise ValueError(f"unknown stage {stage!r}")
CheckoutAppStack(app, f"AR2PCheckoutApp-{stage}", stage=stage)
app.synth()
