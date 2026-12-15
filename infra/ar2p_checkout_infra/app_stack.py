import re
from typing import Any
from urllib.parse import urlparse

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
from aws_cdk import aws_lambda_event_sources as lambda_event_sources
from aws_cdk import aws_logs as logs
from aws_cdk import aws_scheduler as scheduler
from aws_cdk import aws_scheduler_targets as scheduler_targets
from aws_cdk import aws_secretsmanager as secretsmanager
from aws_cdk import aws_sns as sns
from aws_cdk import aws_sqs as sqs
from constructs import Construct

from ar2p_checkout_infra.app_home import AppHome
from ar2p_checkout_infra.lambda_code import app_code
from ar2p_checkout_infra.ucp_api import PREFIX as UCP_PREFIX
from ar2p_checkout_infra.ucp_api import add_ucp_api

# Deploy config a prod stack can't run without (public values only; secrets live in Secrets Manager).
PROD_CONTEXT = ("shopifyClientId", "ucp_platform_profile", "ucp_platform_issuer", "ucp_platform_jwks")
SIM_PHONE = "0000000001"  # the Pey simulator's "pays after N s" placeholder, the only phone a double charges


def pey_live_env(node: Any, stage: str) -> dict[str, str]:
    """Env for a non-prod stage deployed with `-c peyLive=true` (ADR 010).

    The Pey client may then target the live API, and its non-prod guards stay (0.01 MXN cap, only
    `CODI_TEST_PHONE` may be charged). `{}` otherwise; prod never needs it (it is live by stage).
    `codiTestPhone` is passed at deploy time and never committed.

    `-c openPayers=true` (ADR 015, demo only) adds `OPEN_PAYERS=1`: any payer phone, still 0.01 MXN, with
    the open-payer rate limits. Only on such a stack: anywhere else (prod, no peyLive) it fails synth."""
    live = stage != "prod" and str(node.try_get_context("peyLive")).lower() == "true"
    if str(node.try_get_context("openPayers")).lower() == "true" and not live:
        raise ValueError("openPayers=true needs a non-prod stack with -c peyLive=true (ADR 015)")
    if not live:
        return {}
    phone = str(node.try_get_context("codiTestPhone") or "")
    if not re.fullmatch(r"\d{10}", phone):
        raise ValueError(
            "peyLive=true needs -c codiTestPhone=<10 digits>: the only payer phone allowed outside prod"
        )
    if node.try_get_context("pey_base_url"):
        raise ValueError("peyLive=true and pey_base_url are exclusive: live Pey or a Pey double, not both")
    env = {"PEY_LIVE": "1", "CODI_TEST_PHONE": phone}
    if str(node.try_get_context("openPayers")).lower() == "true":
        env["OPEN_PAYERS"] = "1"
    return env


def pey_double_env(node: Any, stage: str) -> dict[str, str]:
    """`-c pey_base_url=https://…`: a non-prod stage talks to a Pey double (ADR 011). The worker then sends
    a fake key, the only phone it may charge is the simulator's placeholder; the cap is Pey's own limit."""
    url = str(node.try_get_context("pey_base_url") or "")
    if stage == "prod" or not url:
        return {}
    parts = urlparse(url)
    if parts.scheme != "https" or (parts.hostname or "").rstrip(".").endswith("pey.mx"):
        raise ValueError("pey_base_url must be an https Pey double, never the live Pey API")
    # A double moves no money and gets a fake key, so the $0.01 live cap would only block demo-priced carts.
    env = {"PEY_BASE_URL": url, "CODI_TEST_PHONE": SIM_PHONE, "PEY_MAX_LIVE_AMOUNT": "1000000"}
    if token := sim_token_arn(node, stage):
        env["PEY_SIM_TOKEN_SECRET_ARN"] = token
    return env


def sim_token_arn(node: Any, stage: str) -> str:
    """`-c peySimTokenSecretArn=…`: the hosted double's bearer token (`ar2p` ADR 010, its stack output
    `PeySimTokenSecretArn`), read at runtime and sent instead of the fake key. Only with `pey_base_url`."""
    arn = str(node.try_get_context("peySimTokenSecretArn") or "")
    if not arn or stage == "prod":
        return ""
    if not node.try_get_context("pey_base_url"):
        raise ValueError("peySimTokenSecretArn needs pey_base_url (the hosted double's PeySimStoreUrl)")
    if not arn.startswith("arn:aws:secretsmanager:"):
        raise ValueError("peySimTokenSecretArn must be a Secrets Manager secret ARN")
    return arn


def grant_sim_token(node: Any, stage: str, fn: lambda_.IFunction) -> None:
    if arn := sim_token_arn(node, stage):
        fn.add_to_role_policy(iam.PolicyStatement(actions=["secretsmanager:GetSecretValue"], resources=[arn]))


class CheckoutAppStack(cdk.Stack):
    """AR2P Checkout: app home, webhooks, extension API, UCP API, worker. Resources land per feature PR."""

    def __init__(self, scope: Construct, construct_id: str, *, stage: str, **kwargs: Any) -> None:
        super().__init__(scope, construct_id, **kwargs)
        cdk.Tags.of(self).add("project", "ar2p-checkout")
        cdk.Tags.of(self).add("stage", stage)
        # Provenance: scripts/deploy_clean.sh passes both deployed origin/main SHAs.
        for ctx, tag in (("gitSha", "commit"), ("ar2pSha", "ar2pCommit")):
            if sha := self.node.try_get_context(ctx):
                cdk.Tags.of(self).add(tag, str(sha))
        prod = stage == "prod"
        if prod:  # a prod stack without these answers 500 (app home) or refuses every agent (UCP): fail synth
            missing = [k for k in PROD_CONTEXT if not str(self.node.try_get_context(k) or "").strip()]
            if missing:
                raise ValueError(f"prod needs -c {'=… -c '.join(missing)}=… (docs/reference/shopify.md §2)")

        def table(
            construct_id: str,
            pk: str,
            *,
            ttl: str | None = None,
            gsis: dict[str, tuple[str, ...]] | None = None,
        ) -> dynamodb.TableV2:
            """On-demand; PITR + RETAIN on prod only (docs/architecture.md §7, §8). Keys are strings."""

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
        # Tier-0 counters (S21, ADR 014): `key` = `{limit}#{hmac(subject)}#{window}`, `n`, TTL `expiresAt`.
        # Short-lived abuse counters, rebuilt by traffic: PITR/RETAIN follow the stage like every table.
        self.rate_limits = table("RateLimits", "key", ttl="expiresAt")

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
            # ≥ 6 x the worker timeout (60 s), as AWS recommends for Lambda event sources.
            visibility_timeout=cdk.Duration.seconds(360),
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

        def _log_group(construct_id: str) -> logs.LogGroup:
            return logs.LogGroup(
                self,
                construct_id,
                retention=logs.RetentionDays.TWO_WEEKS,
                # Forensic logs outlive a prod stack delete; dev cleans up after itself.
                removal_policy=cdk.RemovalPolicy.RETAIN if prod else cdk.RemovalPolicy.DESTROY,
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
            # No reserved concurrency: the account's whole quota is 10 and AWS refuses a reservation that
            # leaves fewer than 10 unreserved, so prod's deploy failed. Restore after a quota raise (C14).
            environment={
                "EVENTS_TABLE_NAME": events.table_name,
                "JOBS_QUEUE_URL": jobs.queue_url,
                "SHOPIFY_CLIENT_SECRET_NAME": client_secret.secret_name,
                "SHOPS_TABLE_NAME": self.shops.table_name,
                "POWERTOOLS_SERVICE_NAME": "shopify-webhooks",
                "STAGE": stage,
            },
            log_group=_log_group("ShopifyWebhooksLogs"),
        )
        events.grant(webhooks_fn, "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem")
        jobs.grant_send_messages(webhooks_fn)
        client_secret.grant_read(webhooks_fn)
        self.shops.grant(webhooks_fn, "dynamodb:UpdateItem")  # app/uninstalled: REMOVE only, so no KMS

        api = apigw.HttpApi(self, "HttpApi", create_default_stage=False)
        http_stage = apigw.HttpStage(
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

        # Thank-you block backend (thank-you-extension.md): read-only; a session token can't trigger a push.
        ext_fn = lambda_.Function(
            self,
            "ExtApi",
            runtime=lambda_.Runtime.PYTHON_3_12,
            architecture=lambda_.Architecture.ARM_64,
            handler="ar2p_checkout.ext_api.handler",
            code=app_code(),
            memory_size=256,
            timeout=cdk.Duration.seconds(5),
            environment={
                "CHARGES_TABLE": self.charges.table_name,
                "SHOPS_TABLE": self.shops.table_name,
                "SHOPIFY_CLIENT_ID": self.node.try_get_context("shopifyClientId") or "",
                "SHOPIFY_CLIENT_SECRET_NAME": client_secret.secret_name,
                "POWERTOOLS_SERVICE_NAME": "ext-api",
                "STAGE": stage,
            },
            log_group=_log_group("ExtApiLogs"),
        )
        self.charges.grant(ext_fn, "dynamodb:GetItem")  # the order record and its head charge, nothing else
        client_secret.grant_read(ext_fn)  # verifies the extension session token (HS256, the app secret)
        api.add_routes(
            path="/ext/charges",
            methods=[apigw.HttpMethod.GET, apigw.HttpMethod.OPTIONS],
            integration=integrations.HttpLambdaIntegration("ExtApiIntegration", ext_fn),
        )
        cdk.CfnOutput(self, "ExtApiUrl", value=f"{api.api_endpoint}/ext/charges")

        app_home = AppHome(
            self,
            "AppHome",
            stage=stage,
            api=api,
            shops=self.shops,
            secrets_key=self.secrets_key,
            client_secret=client_secret,
            # The same Pey env as the worker: the $0.01 self-test sends with `worker.pey_client` (US-05).
            extra_env=({} if prod else {"PEY_MAX_LIVE_AMOUNT": "0.01"})
            | pey_live_env(self.node, stage)
            | pey_double_env(self.node, stage),
        )

        worker_env = self._checkout_payment(
            stage=stage,
            api=api,
            jobs=jobs,
            events=events,
            alert_action=alert_action,
            log_group=_log_group,
            client_secret=client_secret,
        )
        grant_sim_token(self.node, stage, app_home.function)
        ucp_fn = add_ucp_api(
            self,
            api=api,
            worker_env=worker_env,
            alert_action=alert_action,
            log_group=_log_group,
            client_secret=client_secret,
        )
        grant_sim_token(self.node, stage, ucp_fn)
        self._ops_guards(stage, api, http_stage, alert_action)

    def _ops_guards(
        self,
        stage: str,
        api: apigw.HttpApi,
        http_stage: apigw.HttpStage,
        alert_action: cw_actions.SnsAction,
    ) -> None:
        """Readiness review S3/S5: own throttles for webhooks and draft creation, plus the missing alarms."""
        cfn_stage = http_stage.node.default_child
        assert isinstance(cfn_stage, apigw.CfnStage)
        hook = {"ThrottlingRateLimit": 100, "ThrottlingBurstLimit": 200}
        cfn_stage.add_property_override(
            "RouteSettings",
            {
                # Explicit, higher limits for Shopify and Pey deliveries than the public routes' default.
                "POST /shopify/webhooks": hook,
                "POST /pey/webhooks/{shopKey}": hook,
                # Each call creates a Shopify draft order (reserves stock, spends the Admin API budget).
                f"POST {UCP_PREFIX}/v1/checkout-sessions": {
                    "ThrottlingRateLimit": 5,
                    "ThrottlingBurstLimit": 10,
                },
            },
        )
        http_stage.node.add_dependency(api)  # routes (children of the API) exist before the stage names them

        def alarm(name: str, metric: cloudwatch.IMetric, threshold: int = 0) -> None:
            cloudwatch.Alarm(
                self,
                name,
                metric=metric,
                threshold=threshold,
                comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
                evaluation_periods=1,
                treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
            ).add_alarm_action(alert_action)

        five_min = cdk.Duration.minutes(5)
        fns = {
            "ShopifyWebhooks": self.node.find_child("ShopifyWebhooks"),
            "PeyWebhooks": self.node.find_child("PeyWebhooks"),
            "ExtApi": self.node.find_child("ExtApi"),
            "AppHome": self.node.find_child("AppHome").node.find_child("Function"),
        }
        for name, fn in fns.items():
            assert isinstance(fn, lambda_.Function), name
            alarm(f"{name}Errors", fn.metric_errors(period=five_min))
        # The handlers catch enqueue failures and answer 500 (the sender retries), so Lambda Errors can't see
        # them. One bad signature is likely a scanner; a burst means a rotated secret or an attack.
        for name in ("ShopifyWebhooks", "PeyWebhooks"):
            fn = fns[name]
            assert isinstance(fn, lambda_.Function)
            for suffix, event, threshold in (
                ("EnqueueFailed", "webhook.enqueue_failed", 0),
                ("SignatureInvalid", "webhook.signature_invalid", 5),
            ):
                mf = fn.log_group.add_metric_filter(
                    f"{suffix}Filter",
                    filter_pattern=logs.FilterPattern.string_value("$.event", "=", event),
                    metric_namespace=f"AR2PCheckout/{stage}",
                    metric_name=f"{name}{suffix}",
                    metric_value="1",
                )
                alarm(f"{name}{suffix}", mf.metric(statistic="Sum", period=five_min), threshold)

    def _checkout_payment(
        self,
        *,
        stage: str,
        api: apigw.HttpApi,
        jobs: sqs.Queue,
        events: dynamodb.TableV2,
        alert_action: cw_actions.SnsAction,
        log_group: Any,
        client_secret: secretsmanager.ISecret,
    ) -> dict[str, str]:
        """Worker (SQS consumer) and Pey webhook endpoint: the CoDi checkout path (codi-checkout-payment).

        Returns the worker's environment, which the UCP Lambda reuses (it sends pushes too)."""
        prod = stage == "prod"
        worker_env = {
            "CHARGES_TABLE": self.charges.table_name,
            "SHOPS_TABLE": self.shops.table_name,
            "CHECKOUTS_TABLE": self.checkouts.table_name,  # compliance redacts (gdpr.py)
            # shop_tokens.access_token(): refreshes the 1-hour Admin token (#6) and stores the rotation.
            "SHOPS_TABLE_NAME": self.shops.table_name,
            "SECRETS_KEY_ID": self.secrets_key.key_arn,
            "SHOPIFY_CLIENT_SECRET_NAME": client_secret.secret_name,
            "SHOPIFY_CLIENT_ID": self.node.try_get_context("shopifyClientId") or "",
            "STAGE": stage,
            "SCHEDULE_GROUP": self.schedule_group.schedule_group_name,
            "SCHEDULER_ROLE_ARN": self.scheduler_role.role_arn,
            "JOBS_QUEUE_ARN": jobs.queue_arn,
            "POWERTOOLS_SERVICE_NAME": "worker",  # the `service` dimension of ChargeNeedsAttention
            "POWERTOOLS_METRICS_NAMESPACE": f"AR2PCheckout/{stage}",
        }
        # Outside prod: live Pey only by opt-in (ADR 010, cap 0.01 MXN, CLAUDE.md §0.2); a Pey double only
        # via `-c pey_base_url=…` (ADR 011: fake key, simulator phone, Pey's own limit); else fail closed.
        if not prod:
            worker_env["PEY_MAX_LIVE_AMOUNT"] = "0.01"
        worker_env |= pey_live_env(self.node, stage)  # opt-in live Pey outside prod (ADR 010)
        worker_env |= pey_double_env(self.node, stage)  # the simulator behind a tunnel (ADR 011)
        if open_payers := "OPEN_PAYERS" in worker_env:  # open-payer counters (ADR 015)
            worker_env["RATE_LIMITS_TABLE"] = self.rate_limits.table_name
        worker_fn = lambda_.Function(
            self,
            "Worker",
            runtime=lambda_.Runtime.PYTHON_3_12,
            architecture=lambda_.Architecture.ARM_64,
            handler="ar2p_checkout.worker.handler",
            code=app_code(),
            memory_size=512,
            timeout=cdk.Duration.seconds(60),  # Pey create deadline 20 s < this < push lease 90 s (ADR 008)
            environment=worker_env,
            log_group=log_group("WorkerLogs"),
        )
        grant_sim_token(self.node, stage, worker_fn)
        worker_fn.add_event_source(
            # One record per invocation: a push must never share the 60 s budget with other work (ADR 008).
            lambda_event_sources.SqsEventSource(jobs, batch_size=1, report_batch_item_failures=True)
        )
        worker_fn.role.add_managed_policy(self.schedule_writer)  # type: ignore[union-attr]
        self.charges.grant(
            worker_fn,
            "dynamodb:GetItem",
            "dynamodb:PutItem",
            "dynamodb:UpdateItem",
            "dynamodb:Query",
            # shop/redact: a filtered Scan (no by-shop index on Charges) and one DeleteItem per row
            "dynamodb:Scan",
            "dynamodb:DeleteItem",
        )
        # numRefSeq, token refresh; DeleteItem: shop/redact
        self.shops.grant(worker_fn, "dynamodb:GetItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem")
        # Compliance only: find a shop's checkouts (GSI byShop), strip PII (UpdateItem), delete (shop/redact).
        self.checkouts.grant(worker_fn, "dynamodb:Query", "dynamodb:UpdateItem", "dynamodb:DeleteItem")
        client_secret.grant_read(worker_fn)  # the refresh grant is signed with the app's client secret
        if open_payers:  # the pepper comes from client_secret (read above)
            self.rate_limits.grant(worker_fn, "dynamodb:UpdateItem")  # ADD n, conditional: all limits.py does

        pey_fn = lambda_.Function(
            self,
            "PeyWebhooks",
            runtime=lambda_.Runtime.PYTHON_3_12,
            architecture=lambda_.Architecture.ARM_64,
            handler="ar2p_checkout.pey_webhooks.handler",
            code=app_code(),
            memory_size=256,
            timeout=cdk.Duration.seconds(10),
            # See ShopifyWebhooks: no reserved concurrency until the account quota is raised.
            environment={
                "SHOPS_TABLE": self.shops.table_name,
                "EVENTS_TABLE_NAME": events.table_name,
                "JOBS_QUEUE_URL": jobs.queue_url,
                "POWERTOOLS_SERVICE_NAME": "pey-webhooks",
                "STAGE": stage,
            },
            log_group=log_group("PeyWebhooksLogs"),
        )
        self.shops.grant(pey_fn, "dynamodb:GetItem", "dynamodb:Query")  # Query: GSI byShopKey
        events.grant(
            pey_fn, "dynamodb:PutItem", "dynamodb:GetItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem"
        )
        jobs.grant_send_messages(pey_fn)
        api.add_routes(
            path="/pey/webhooks/{shopKey}",
            methods=[apigw.HttpMethod.POST],
            integration=integrations.HttpLambdaIntegration("PeyWebhooksIntegration", pey_fn),
        )

        # Only the attributes each function needs, only on ciphertexts bound to a shop by encryption context
        # {shop, attr} (shops.py, shop_tokens.py). The key policy must name the role (data-infra). The worker
        # also encrypts: refreshing the 1-hour Admin token rotates both tokens (shop_tokens.access_token).
        grants = (
            (worker_fn, "kms:Decrypt", ["peyApiKey", "accessToken", "refreshToken"]),
            (worker_fn, "kms:Encrypt", ["accessToken", "refreshToken"]),
            (pey_fn, "kms:Decrypt", ["peyWebhookSecret"]),
        )
        for fn, action, attrs in grants:
            self.secrets_key.add_to_resource_policy(
                iam.PolicyStatement(
                    principals=[fn.role],  # type: ignore[list-item]
                    actions=[action],
                    resources=["*"],  # in a key policy, "*" means this key
                    conditions={
                        "ForAllValues:StringEquals": {"kms:EncryptionContextKeys": ["shop", "attr"]},
                        # ForAllValues passes on an empty context; both keys must be present.
                        "Null": {
                            "kms:EncryptionContext:shop": "false",
                            "kms:EncryptionContext:attr": "false",
                        },
                        "StringEquals": {"kms:EncryptionContext:attr": attrs},
                    },
                )
            )

        cloudwatch.Alarm(
            self,
            "WorkerErrors",
            metric=worker_fn.metric_errors(period=cdk.Duration.minutes(5)),
            threshold=0,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
            evaluation_periods=1,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        ).add_alarm_action(alert_action)
        # The sweeper retries on its next tick, so its failures are a metric, not Lambda errors.
        cloudwatch.Alarm(
            self,
            "SweepFailures",
            metric=cloudwatch.Metric(
                namespace=f"AR2PCheckout/{stage}",
                metric_name="SweepFailures",
                dimensions_map={"service": "worker"},
                statistic="Sum",
                period=cdk.Duration.minutes(15),
            ),
            threshold=0,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
            evaluation_periods=1,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        ).add_alarm_action(alert_action)
        # A compliance job a human must finish: a customer data request, or one we couldn't apply (gdpr.py).
        cloudwatch.Alarm(
            self,
            "GdprNeedsHuman",
            metric=cloudwatch.Metric(
                namespace=f"AR2PCheckout/{stage}",
                metric_name="GdprNeedsHuman",
                dimensions_map={"service": "worker"},
                statistic="Sum",
                period=cdk.Duration.minutes(5),
            ),
            threshold=0,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
            evaluation_periods=1,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        ).add_alarm_action(alert_action)
        cdk.CfnOutput(self, "PeyWebhooksUrlTemplate", value=f"{api.api_endpoint}/pey/webhooks/{{shopKey}}")
        return worker_env
