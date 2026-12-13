"""UCP business endpoint (agent path): one Lambda behind the shared HTTP API, per-shop routes (ADR 009).

The Lambda sends the CoDi push itself during `complete`, so it gets the worker's Pey and scheduler settings
and the same least-privilege grants: Charges (charge FSM), Shops (lookup by key, numRefSeq), Checkouts
(sessions), the schedule writer (expiry timers), and, via the key policy, KMS decrypt of `peyApiKey` and the
Shopify tokens plus encrypt of the tokens: its Admin token comes from `shop_tokens.access_token()`, which
refreshes the 1-hour token and stores the rotation (PR #6).
The platform allowlist (profile URL, issuer, public JWKS) comes from CDK context: public data, not secrets.
Tier 0 (S21, ADR 014): UpdateItem on RateLimits (atomic counters), the cap from `-c tier0MaxCentavos=…`
(default $2,000 MXN), and an alarm when tier-0 pushes spike.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

import aws_cdk as cdk
from aws_cdk import aws_apigatewayv2 as apigw
from aws_cdk import aws_apigatewayv2_integrations as integrations
from aws_cdk import aws_cloudwatch as cloudwatch
from aws_cdk import aws_cloudwatch_actions as cw_actions
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs
from aws_cdk import aws_secretsmanager as secretsmanager

from ar2p_checkout_infra.lambda_code import app_code

if TYPE_CHECKING:
    from ar2p_checkout_infra.app_stack import CheckoutAppStack

PREFIX = "/s/{shopKey}/ucp"
ROUTES: tuple[tuple[str, apigw.HttpMethod], ...] = (
    (f"{PREFIX}/profile", apigw.HttpMethod.GET),
    (f"{PREFIX}/v1/catalog/search", apigw.HttpMethod.POST),
    (f"{PREFIX}/v1/checkout-sessions", apigw.HttpMethod.POST),
    (f"{PREFIX}/v1/checkout-sessions/{{id}}", apigw.HttpMethod.GET),
    (f"{PREFIX}/v1/checkout-sessions/{{id}}", apigw.HttpMethod.PUT),
    (f"{PREFIX}/v1/checkout-sessions/{{id}}/complete", apigw.HttpMethod.POST),
)


def add_ucp_api(
    stack: CheckoutAppStack,
    *,
    api: apigw.HttpApi,
    worker_env: dict[str, str],
    alert_action: cw_actions.SnsAction,
    log_group: Callable[[str], Any],
    client_secret: secretsmanager.ISecret,
) -> lambda_.Function:
    ctx = stack.node.try_get_context
    fn = lambda_.Function(
        stack,
        "UcpApi",
        runtime=lambda_.Runtime.PYTHON_3_12,
        architecture=lambda_.Architecture.ARM_64,
        handler="ar2p_checkout.ucp.api.handler",
        code=app_code(),
        memory_size=512,
        # API Gateway gives an integration 30 s; the Pey create deadline (20 s) fits, the push lease (90 s)
        # outlives a timed-out invocation, so a cut-off push is never resent (ADR 008).
        timeout=cdk.Duration.seconds(29),
        environment=worker_env
        | {
            "CHECKOUTS_TABLE": stack.checkouts.table_name,
            "POWERTOOLS_SERVICE_NAME": "ucp-api",
            "UCP_PLATFORM_PROFILE": ctx("ucp_platform_profile") or "",
            "UCP_PLATFORM_ISSUER": ctx("ucp_platform_issuer") or "",
            "UCP_PLATFORM_JWKS": ctx("ucp_platform_jwks") or '{"keys": []}',
            "RATE_LIMITS_TABLE": stack.rate_limits.table_name,
            "TIER0_MAX_CENTAVOS": str(ctx("tier0MaxCentavos") or 200_000),
        },
        log_group=log_group("UcpApiLogs"),
    )
    stack.charges.grant(fn, "dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:Query")
    stack.shops.grant(fn, "dynamodb:GetItem", "dynamodb:UpdateItem", "dynamodb:Query")  # byShopKey, numRefSeq
    stack.checkouts.grant(fn, "dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem")
    stack.rate_limits.grant(fn, "dynamodb:UpdateItem")  # ADD n, conditional: the only call limits.py makes
    fn.role.add_managed_policy(stack.schedule_writer)  # type: ignore[union-attr]
    client_secret.grant_read(fn)  # the token refresh grant is signed with the app's client secret
    for action, attrs in (
        ("kms:Decrypt", ["peyApiKey", "accessToken", "refreshToken"]),
        ("kms:Encrypt", ["accessToken", "refreshToken"]),
    ):
        stack.secrets_key.add_to_resource_policy(
            iam.PolicyStatement(
                principals=[fn.role],  # type: ignore[list-item]
                actions=[action],
                resources=["*"],  # in a key policy, "*" means this key
                conditions={
                    "ForAllValues:StringEquals": {"kms:EncryptionContextKeys": ["shop", "attr"]},
                    # ForAllValues passes on an empty context; both keys must be present.
                    "Null": {"kms:EncryptionContext:shop": "false", "kms:EncryptionContext:attr": "false"},
                    "StringEquals": {"kms:EncryptionContext:attr": attrs},
                },
            )
        )
    integration = integrations.HttpLambdaIntegration("UcpApiIntegration", fn)
    for path, method in ROUTES:
        api.add_routes(path=path, methods=[method], integration=integration)
    cloudwatch.Alarm(
        stack,
        "UcpApiErrors",
        metric=fn.metric_errors(period=cdk.Duration.minutes(5)),
        threshold=0,
        comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
        evaluation_periods=1,
        treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
    ).add_alarm_action(alert_action)
    # Tier-0 push spike: more than 20 in an hour across the stage (per shop the limit is 30/h). Emitted by
    # checkouts._complete through worker.metrics (service dimension "worker", like ChargeNeedsAttention).
    cloudwatch.Alarm(
        stack,
        "Tier0PushSpike",
        metric=cloudwatch.Metric(
            namespace=f"AR2PCheckout/{worker_env['STAGE']}",
            metric_name="Tier0Pushes",
            dimensions_map={"service": "worker"},
            statistic="Sum",
            period=cdk.Duration.hours(1),
        ),
        threshold=20,
        comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
        evaluation_periods=1,
        treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
    ).add_alarm_action(alert_action)
    # Tier-0 log events (S21), counted by metric filters like the webhook alarms in app_stack._ops_guards:
    # a burst of refusals (someone hammering the limits) and any counter-store failure (tier 0 refuses all).
    for suffix, event, threshold in (
        ("Tier0Refused", "ucp.tier0.refused", 50),
        ("Tier0LimitUnavailable", "ucp.tier0.limit_unavailable", 0),
    ):
        mf = fn.log_group.add_metric_filter(
            f"{suffix}Filter",
            filter_pattern=logs.FilterPattern.string_value("$.event", "=", event),
            metric_namespace=f"AR2PCheckout/{worker_env['STAGE']}",
            metric_name=f"UcpApi{suffix}",
            metric_value="1",
        )
        cloudwatch.Alarm(
            stack,
            f"UcpApi{suffix}",
            metric=mf.metric(statistic="Sum", period=cdk.Duration.minutes(5)),
            threshold=threshold,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
            evaluation_periods=1,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        ).add_alarm_action(alert_action)
    cdk.CfnOutput(stack, "UcpProfileUrlTemplate", value=f"{api.api_endpoint}{PREFIX}/profile")
    return fn
