from typing import Any

import aws_cdk as cdk
from aws_cdk import aws_apigatewayv2 as apigw
from aws_cdk import aws_apigatewayv2_integrations as integrations
from aws_cdk import aws_cloudwatch as cloudwatch
from aws_cdk import aws_dynamodb as dynamodb
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs
from aws_cdk import aws_secretsmanager as secretsmanager
from aws_cdk import aws_sqs as sqs
from constructs import Construct

from ar2p_checkout_infra.lambda_code import app_code


class CheckoutAppStack(cdk.Stack):
    """AR2P Checkout: app home, webhooks, extension API, UCP API, worker. Resources land per feature PR."""

    def __init__(self, scope: Construct, construct_id: str, *, stage: str, **kwargs: Any) -> None:
        super().__init__(scope, construct_id, **kwargs)
        cdk.Tags.of(self).add("project", "ar2p-checkout")
        cdk.Tags.of(self).add("stage", stage)
        prod = stage == "prod"

        # Dedupe keys for inbound webhooks (`shopify#{X-Shopify-Webhook-Id}`, later `pey#{webhook-id}`).
        events = dynamodb.TableV2(
            self,
            "Events",
            partition_key=dynamodb.Attribute(name="eventKey", type=dynamodb.AttributeType.STRING),
            billing=dynamodb.Billing.on_demand(),
            time_to_live_attribute="ttl",
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(
                point_in_time_recovery_enabled=prod
            ),
            removal_policy=cdk.RemovalPolicy.RETAIN if prod else cdk.RemovalPolicy.DESTROY,
        )

        jobs_dlq = sqs.Queue(
            self,
            "JobsDlq",
            retention_period=cdk.Duration.days(14),
            encryption=sqs.QueueEncryption.SQS_MANAGED,
            enforce_ssl=True,
        )
        jobs = sqs.Queue(
            self,
            "Jobs",
            encryption=sqs.QueueEncryption.SQS_MANAGED,
            enforce_ssl=True,
            dead_letter_queue=sqs.DeadLetterQueue(queue=jobs_dlq, max_receive_count=5),
        )
        # No alarm action yet: wiring a notification target is Jose's call (no outbound comms from the agent).
        cloudwatch.Alarm(
            self,
            "JobsDlqNotEmpty",
            metric=jobs_dlq.metric_approximate_number_of_messages_visible(period=cdk.Duration.minutes(1)),
            threshold=0,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
            evaluation_periods=1,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        )

        client_secret = secretsmanager.Secret.from_secret_name_v2(
            self, "ShopifyClientSecret", f"/{stage}/ar2p-checkout/shopify-client-secret"
        )
        webhooks_fn = lambda_.Function(
            self,
            "ShopifyWebhooks",
            runtime=lambda_.Runtime.PYTHON_3_12,
            architecture=lambda_.Architecture.ARM_64,
            handler="ar2p_checkout.shopify_webhooks.handler",
            code=app_code(),
            memory_size=256,
            timeout=cdk.Duration.seconds(5),  # Shopify gives the whole request 5 s
            # Caps a webhook flood. Prod only: a fresh account's 10-execution quota can't reserve any.
            reserved_concurrent_executions=10 if prod else None,
            environment={
                "EVENTS_TABLE_NAME": events.table_name,
                "JOBS_QUEUE_URL": jobs.queue_url,
                "SHOPIFY_CLIENT_SECRET_NAME": client_secret.secret_name,
                "POWERTOOLS_SERVICE_NAME": "shopify-webhooks",
                "STAGE": stage,
            },
            log_group=logs.LogGroup(
                self,
                "ShopifyWebhooksLogs",
                retention=logs.RetentionDays.TWO_WEEKS,
                removal_policy=cdk.RemovalPolicy.DESTROY,
            ),
        )
        events.grant(webhooks_fn, "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem")
        jobs.grant_send_messages(webhooks_fn)
        client_secret.grant_read(webhooks_fn)

        api = apigw.HttpApi(self, "HttpApi", create_default_stage=False)
        apigw.HttpStage(
            self,
            "DefaultStage",
            http_api=api,
            stage_name="$default",
            auto_deploy=True,
            throttle=apigw.ThrottleSettings(rate_limit=50, burst_limit=100),
        )
        api.add_routes(
            path="/shopify/webhooks",
            methods=[apigw.HttpMethod.POST],
            integration=integrations.HttpLambdaIntegration("ShopifyWebhooksIntegration", webhooks_fn),
        )
        cdk.CfnOutput(self, "ShopifyWebhooksUrl", value=f"{api.api_endpoint}/shopify/webhooks")
