from typing import Any

import aws_cdk as cdk
from aws_cdk import aws_apigatewayv2 as apigw
from aws_cdk import aws_apigatewayv2_integrations as integrations
from aws_cdk import aws_budgets as budgets
from aws_cdk import aws_cloudwatch as cloudwatch
from aws_cdk import aws_cloudwatch_actions as cw_actions
from aws_cdk import aws_dynamodb as dynamodb
from aws_cdk import aws_iam as iam
from aws_cdk import aws_kms as kms
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs
from aws_cdk import aws_scheduler as scheduler
from aws_cdk import aws_scheduler_targets as scheduler_targets
from aws_cdk import aws_secretsmanager as secretsmanager
from aws_cdk import aws_sns as sns
from aws_cdk import aws_sqs as sqs
from constructs import Construct

from ar2p_checkout_infra.app_home import AppHome
from ar2p_checkout_infra.lambda_code import app_code


class CheckoutAppStack(cdk.Stack):
    """AR2P Checkout: app home, webhooks, extension API, UCP API, worker. Resources land per feature PR."""

    def __init__(self, scope: Construct, construct_id: str, *, stage: str, **kwargs: Any) -> None:
        super().__init__(scope, construct_id, **kwargs)
        cdk.Tags.of(self).add("project", "ar2p-checkout")
        cdk.Tags.of(self).add("stage", stage)
        prod = stage == "prod"

        def table(
            construct_id: str,
            pk: str,
            *,
            ttl: str | None = None,
            gsis: dict[str, tuple[str, ...]] | None = None,
        ) -> dynamodb.TableV2:
            """On-demand; PITR + RETAIN on prod only (ARCHITECTURE.md §7, §8). Key attributes are strings."""

            def attr(name: str) -> dynamodb.Attribute:
                return dynamodb.Attribute(name=name, type=dynamodb.AttributeType.STRING)

            return dynamodb.TableV2(
                self,
                construct_id,
                partition_key=attr(pk),
                billing=dynamodb.Billing.on_demand(),
                time_to_live_attribute=ttl,
                point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(
                    point_in_time_recovery_enabled=prod
                ),
                removal_policy=cdk.RemovalPolicy.RETAIN if prod else cdk.RemovalPolicy.DESTROY,
                global_secondary_indexes=[
                    dynamodb.GlobalSecondaryIndexPropsV2(
                        index_name=name,
                        partition_key=attr(keys[0]),
                        sort_key=attr(keys[1]) if len(keys) > 1 else None,
                    )
                    for name, keys in (gsis or {}).items()
                ],
            )

        # Dedupe keys for inbound webhooks (`shopify#{X-Shopify-Webhook-Id}`, later `pey#{webhook-id}`).
        events = table("Events", "eventKey", ttl="ttl")
        # §7.1. Per-shop secrets are attributes envelope-encrypted with `secrets_key` (not a table setting).
        self.shops = table("Shops", "shop", gsis={"byShopKey": ("shopKey",)})
        # Names match the charge FSM (PR #3): `orderKey` = `{shop}#{orderId}`; createdAt/expiresAt are
        # ISO-8601 UTC strings. The per-order `order#…` item has no `state`, so it stays out of `byStateDue`.
        self.charges = table(
            "Charges",
            "chargeId",
            gsis={
                "byOrder": ("orderKey", "createdAt"),
                "byTxn": ("peyTransactionId",),
                "byStateDue": ("state", "expiresAt"),
            },
        )
        # TTL is a separate `ttl` (epoch seconds) the app sets to expiresAt + 7 days, like Events, so a
        # pending charge or late payment never loses its checkout when the UCP session itself expires.
        self.checkouts = table("Checkouts", "checkoutId", ttl="ttl", gsis={"byShop": ("shop",)})

        # One CMK per stage for envelope encryption of per-shop secrets (§3). The account root may only
        # administer it, not use it, so the key policy plus KMS grants decide who decrypts (`kms:Create*`
        # includes CreateGrant, so an IAM admin can still grant decrypt). To grant a Lambda later, add a
        # key-policy statement naming its role (`secrets_key.add_to_resource_policy`):
        # `secrets_key.grant_*` alone only writes an IAM policy, which this key policy does not honor.
        self.secrets_key = kms.Key(
            self,
            "SecretsKey",
            alias=f"alias/ar2p-checkout-{stage}-secrets",
            description="AR2P Checkout per-shop secrets (envelope encryption)",
            enable_key_rotation=True,
            policy=iam.PolicyDocument(),
            admins=[iam.AccountRootPrincipal()],
            pending_window=cdk.Duration.days(7),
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
        # Alarms notify this topic. No subscription on purpose: Jose subscribes his email after deploy.
        alerts = sns.Topic(self, "Alerts", topic_name=f"ar2p-checkout-{stage}-alerts", enforce_ssl=True)
        alert_action = cw_actions.SnsAction(alerts)
        dlq_alarm = cloudwatch.Alarm(
            self,
            "JobsDlqNotEmpty",
            metric=jobs_dlq.metric_approximate_number_of_messages_visible(period=cdk.Duration.minutes(1)),
            threshold=0,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
            evaluation_periods=1,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        )
        dlq_alarm.add_alarm_action(alert_action)
        # §9 / TESTING §6 "alarm on NEEDS_ATTENTION > 0". Contract for the worker (not built yet): every
        # transition into NEEDS_ATTENTION emits Powertools metric `ChargeNeedsAttention` (Count, value 1) in
        # namespace `AR2PCheckout/{stage}` with POWERTOOLS_SERVICE_NAME=worker (Powertools' `service`
        # dimension).
        needs_attention_alarm = cloudwatch.Alarm(
            self,
            "ChargeNeedsAttention",
            metric=cloudwatch.Metric(
                namespace=f"AR2PCheckout/{stage}",
                metric_name="ChargeNeedsAttention",
                dimensions_map={"service": "worker"},
                statistic="Sum",
                period=cdk.Duration.minutes(5),
            ),
            threshold=0,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
            evaluation_periods=1,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        )
        needs_attention_alarm.add_alarm_action(alert_action)

        # §5 expiry timers: the worker creates one-time schedules in this group, passing `scheduler_role`,
        # which may only send to the jobs queue. The worker attaches `schedule_writer` (no worker yet).
        self.schedule_group = scheduler.ScheduleGroup(
            self, "ScheduleGroup", schedule_group_name=f"ar2p-checkout-{stage}"
        )
        self.scheduler_role = iam.Role(
            self,
            "SchedulerRole",
            assumed_by=iam.ServicePrincipal(
                "scheduler.amazonaws.com", conditions={"StringEquals": {"aws:SourceAccount": self.account}}
            ),
        )
        # SendMessage only (grant_send_messages adds GetQueueAttributes/GetQueueUrl, unused by Scheduler).
        self.scheduler_role.add_to_policy(
            iam.PolicyStatement(actions=["sqs:SendMessage"], resources=[jobs.queue_arn])
        )
        self.schedule_writer = iam.ManagedPolicy(
            self,
            "ScheduleWriter",
            description="Create/delete one-time expiry schedules on the jobs queue (attach to the worker)",
            statements=[
                iam.PolicyStatement(
                    actions=["scheduler:CreateSchedule", "scheduler:GetSchedule", "scheduler:DeleteSchedule"],
                    resources=[
                        self.format_arn(
                            service="scheduler",
                            resource="schedule",
                            resource_name=f"{self.schedule_group.schedule_group_name}/*",
                        )
                    ],
                ),
                iam.PolicyStatement(
                    actions=["iam:PassRole"],
                    resources=[self.scheduler_role.role_arn],
                    conditions={"StringEquals": {"iam:PassedToService": "scheduler.amazonaws.com"}},
                ),
            ],
        )
        # §5 backstop: every 5 min the worker sweeps REQUESTED charges past due (byStateDue).
        scheduler.Schedule(
            self,
            "Sweeper",
            schedule_group=self.schedule_group,
            schedule=scheduler.ScheduleExpression.rate(cdk.Duration.minutes(5)),
            target=scheduler_targets.SqsSendMessage(
                jobs,
                role=self.scheduler_role,
                input=scheduler.ScheduleTargetInput.from_object({"type": "SWEEP"}),
                retry_attempts=0,  # the next tick is the retry
            ),
            description="Enqueue a SWEEP job for overdue REQUESTED charges",
        )

        if prod:
            # §8: $20/month budget, account-wide, so only the prod stack creates it.
            alerts.add_to_resource_policy(
                iam.PolicyStatement(
                    principals=[iam.ServicePrincipal("budgets.amazonaws.com")],
                    actions=["sns:Publish"],
                    resources=[alerts.topic_arn],
                    conditions={"StringEquals": {"aws:SourceAccount": self.account}},
                )
            )
            budget = budgets.CfnBudget(
                self,
                "MonthlyBudget",
                budget=budgets.CfnBudget.BudgetDataProperty(
                    budget_name="ar2p-monthly",
                    budget_type="COST",
                    time_unit="MONTHLY",
                    budget_limit=budgets.CfnBudget.SpendProperty(amount=20, unit="USD"),
                ),
                notifications_with_subscribers=[
                    budgets.CfnBudget.NotificationWithSubscribersProperty(
                        notification=budgets.CfnBudget.NotificationProperty(
                            notification_type=kind,
                            comparison_operator="GREATER_THAN",
                            threshold=threshold,
                            threshold_type="PERCENTAGE",
                        ),
                        subscribers=[
                            budgets.CfnBudget.SubscriberProperty(
                                subscription_type="SNS", address=alerts.topic_arn
                            )
                        ],
                    )
                    for kind, threshold in (("ACTUAL", 80), ("FORECASTED", 100))
                ],
            )
            # The first prod deploy must not create the budget before budgets.amazonaws.com may publish.
            budget.node.add_dependency(alerts.node.find_child("Policy"))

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
                "SHOPS_TABLE_NAME": self.shops.table_name,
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
        self.shops.grant(webhooks_fn, "dynamodb:UpdateItem")  # app/uninstalled: REMOVE only, so no KMS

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
        AppHome(
            self,
            "AppHome",
            stage=stage,
            api=api,
            shops=self.shops,
            secrets_key=self.secrets_key,
            client_secret=client_secret,
        )
