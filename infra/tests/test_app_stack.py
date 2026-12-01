from typing import Any

import aws_cdk as cdk
import pytest
from aws_cdk.assertions import Match, Template

from ar2p_checkout_infra.app_stack import CheckoutAppStack


def synth(stage: str) -> Template:
    # Skip asset bundling (uv + network) in unit tests; `make synth` bundles for real.
    app = cdk.App(context={"aws:cdk:bundling-stacks": []})
    return Template.from_stack(CheckoutAppStack(app, f"AR2PCheckoutApp-{stage}", stage=stage))


@pytest.fixture(scope="module")
def dev() -> Template:
    return synth("dev")


@pytest.fixture(scope="module")
def prod() -> Template:
    return synth("prod")


def _as_list(v: Any) -> list[Any]:
    return v if isinstance(v, list) else [v]


def test_no_iam_wildcards(dev: Template, prod: Template) -> None:
    for template in (dev, prod):
        for policy in template.find_resources("AWS::IAM::Policy").values():
            for stmt in policy["Properties"]["PolicyDocument"]["Statement"]:
                for action in _as_list(stmt["Action"]):
                    assert action != "*" and not action.endswith(":*"), action
                for resource in _as_list(stmt["Resource"]):
                    assert resource != "*", stmt


def test_events_table_on_demand_with_ttl(dev: Template) -> None:
    dev.has_resource_properties(
        "AWS::DynamoDB::GlobalTable",
        {
            "KeySchema": [{"AttributeName": "eventKey", "KeyType": "HASH"}],
            "BillingMode": "PAY_PER_REQUEST",
            "TimeToLiveSpecification": {"AttributeName": "ttl", "Enabled": True},
        },
    )


def test_pitr_and_retain_on_prod_only(dev: Template, prod: Template) -> None:
    prod.has_resource(
        "AWS::DynamoDB::GlobalTable",
        {
            "DeletionPolicy": "Retain",
            "Properties": Match.object_like(
                {
                    "Replicas": [
                        Match.object_like(
                            {"PointInTimeRecoverySpecification": {"PointInTimeRecoveryEnabled": True}}
                        )
                    ]
                }
            ),
        },
    )
    dev.has_resource_properties(
        "AWS::DynamoDB::GlobalTable",
        {
            "Replicas": [
                Match.object_like({"PointInTimeRecoverySpecification": {"PointInTimeRecoveryEnabled": False}})
            ]
        },
    )


def test_jobs_queue_has_dlq_and_alarm(dev: Template) -> None:
    dev.has_resource_properties(
        "AWS::SQS::Queue",
        {"RedrivePolicy": {"deadLetterTargetArn": Match.any_value(), "maxReceiveCount": 5}},
    )
    dev.resource_count_is("AWS::CloudWatch::Alarm", 1)


def test_webhook_lambda_shape(dev: Template, prod: Template) -> None:
    dev.has_resource_properties(
        "AWS::Lambda::Function",
        {
            "Runtime": "python3.12",
            "Architectures": ["arm64"],
            "Handler": "ar2p_checkout.shopify_webhooks.handler",
            "Environment": {
                "Variables": Match.object_like(
                    {"SHOPIFY_CLIENT_SECRET_NAME": "/dev/ar2p-checkout/shopify-client-secret"}
                )
            },
        },
    )
    prod.has_resource_properties("AWS::Lambda::Function", {"ReservedConcurrentExecutions": 10})


def test_no_secret_value_in_template(dev: Template) -> None:
    dev.resource_count_is("AWS::SecretsManager::Secret", 0)  # referenced by name, never created or embedded


def test_public_route_is_post_and_throttled(dev: Template) -> None:
    dev.has_resource_properties("AWS::ApiGatewayV2::Route", {"RouteKey": "POST /shopify/webhooks"})
    dev.has_resource_properties(
        "AWS::ApiGatewayV2::Stage",
        {"DefaultRouteSettings": {"ThrottlingRateLimit": 50, "ThrottlingBurstLimit": 100}},
    )
