import aws_cdk as cdk
from aws_cdk.assertions import Template

from ar2p_checkout_infra.app_stack import CheckoutAppStack


def test_stack_synthesizes() -> None:
    app = cdk.App()
    stack = CheckoutAppStack(app, "AR2PCheckoutApp-test", stage="dev")
    Template.from_stack(stack)  # raises if synthesis fails
