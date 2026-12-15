import json
from typing import Any

import aws_cdk as cdk
import pytest
from aws_cdk.assertions import Match, Template

from ar2p_checkout_infra.app_stack import CheckoutAppStack

PROD = {  # public deploy config prod requires (PROD_CONTEXT)
    "shopifyClientId": "test-client-id",
    "ucp_platform_profile": "https://platform.example.test/.well-known/ucp",
    "ucp_platform_issuer": "https://platform.example.test",
    "ucp_platform_jwks": '{"keys": []}',
}


def synth(stage: str, **context: Any) -> Template:
    # Skip asset bundling (uv + network) in unit tests; `make synth` bundles for real.
    base = PROD if stage == "prod" else {}
    app = cdk.App(context={"aws:cdk:bundling-stacks": [], **base, **context})
    return Template.from_stack(CheckoutAppStack(app, f"AR2PCheckoutApp-{stage}", stage=stage))


@pytest.fixture(scope="module")
def dev() -> Template:
    return synth("dev")


@pytest.fixture(scope="module")
def prod() -> Template:
    return synth("prod")


def _as_list(v: Any) -> list[Any]:
    return v if isinstance(v, list) else [v]


def _identity_statements(template: Template) -> list[dict[str, Any]]:
    """Statements of every identity policy: inline, managed, and inline on roles."""
    docs = [p["Properties"]["PolicyDocument"] for p in template.find_resources("AWS::IAM::Policy").values()]
    docs += [
        p["Properties"]["PolicyDocument"] for p in template.find_resources("AWS::IAM::ManagedPolicy").values()
    ]
    for role in template.find_resources("AWS::IAM::Role").values():
        docs += [p["PolicyDocument"] for p in role["Properties"].get("Policies", [])]
    return [stmt for doc in docs for stmt in doc["Statement"]]


def test_no_iam_wildcards(dev: Template, prod: Template) -> None:
    # Resource policies (KMS key policy, SQS/SNS SSL-only denies) are exempt: AWS requires `Resource: "*"`.
    for template in (dev, prod):
        statements = _identity_statements(template)
        assert statements
        for stmt in statements:
            for action in _as_list(stmt["Action"]):
                assert "*" not in action, action
            for resource in _as_list(stmt["Resource"]):
                assert resource != "*", stmt


def _table(template: Template, logical_prefix: str) -> dict[str, Any]:
    tables = template.find_resources("AWS::DynamoDB::GlobalTable")
    (table,) = [v for k, v in tables.items() if k.startswith(logical_prefix)]
    return dict(table)


def _keys(key_schema: list[dict[str, str]]) -> tuple[str, ...]:
    return tuple(k["AttributeName"] for k in sorted(key_schema, key=lambda k: k["KeyType"]))  # HASH < RANGE


@pytest.mark.parametrize(
    ("logical", "pk", "gsis", "ttl"),
    [
        ("Events", "eventKey", {}, "ttl"),
        ("Shops", "shop", {"byShopKey": ("shopKey",)}, None),
        # Names must match the charge FSM's repository (ar2p-checkout PR #3).
        (
            "Charges",
            "chargeId",
            {
                "byOrder": ("orderKey", "createdAt"),
                "byTxn": ("peyTransactionId",),
                "byStateDue": ("state", "expiresAt"),
            },
            None,
        ),
        ("Checkouts", "checkoutId", {"byShop": ("shop",)}, "ttl"),
        ("RateLimits", "key", {}, "expiresAt"),  # tier-0 counters (S21)
    ],
)
def test_table_keys_and_gsis(
    dev: Template, logical: str, pk: str, gsis: dict[str, tuple[str, ...]], ttl: str | None
) -> None:
    props = _table(dev, logical)["Properties"]
    assert _keys(props["KeySchema"]) == (pk,)
    assert props["BillingMode"] == "PAY_PER_REQUEST"
    assert {g["IndexName"]: _keys(g["KeySchema"]) for g in props.get("GlobalSecondaryIndexes", [])} == gsis
    assert all(a["AttributeType"] == "S" for a in props["AttributeDefinitions"])
    assert props.get("TimeToLiveSpecification") == ({"AttributeName": ttl, "Enabled": True} if ttl else None)


def test_pitr_and_retain_on_prod_only(dev: Template, prod: Template) -> None:
    for template, on, policy in ((prod, True, "Retain"), (dev, False, "Delete")):
        tables = template.find_resources("AWS::DynamoDB::GlobalTable")
        assert len(tables) == 5
        for table in tables.values():
            assert table["DeletionPolicy"] == policy
            (replica,) = table["Properties"]["Replicas"]
            assert replica["PointInTimeRecoverySpecification"] == {"PointInTimeRecoveryEnabled": on}
        log_groups = template.find_resources("AWS::Logs::LogGroup")
        assert log_groups
        for group in log_groups.values():
            assert group["DeletionPolicy"] == policy


def test_secrets_key_grants_each_role_only_its_attributes(dev: Template, prod: Template) -> None:
    dev.has_resource_properties("AWS::KMS::Alias", {"AliasName": "alias/ar2p-checkout-dev-secrets"})
    for template, policy in ((prod, "Retain"), (dev, "Delete")):
        (key,) = template.find_resources("AWS::KMS::Key").values()
        assert key["DeletionPolicy"] == policy
        assert key["Properties"]["EnableKeyRotation"] is True
        admin, *users = key["Properties"]["KeyPolicy"]["Statement"]
        # Root only administers the key; crypto ops need an explicit key-policy grant per Lambda.
        crypto = {"kms:*", "kms:Decrypt", "kms:Encrypt", "kms:GenerateDataKey", "kms:GenerateDataKey*"}
        assert not crypto & set(admin["Action"])
        roles = {
            _role_logical_id(template, prefix): name
            for prefix, name in (
                ("AppHomeFunction", "AppHome"),
                ("WorkerServiceRole", "Worker"),
                ("PeyWebhooksServiceRole", "PeyWebhooks"),
                ("UcpApiServiceRole", "UcpApi"),
            )
        }
        grants: dict[tuple[str, str], list[str]] = {}
        for stmt in users:
            role = roles[stmt["Principal"]["AWS"]["Fn::GetAtt"][0]]
            cond = stmt["Condition"]
            # Exactly the {shop, attr} context, both keys present (ForAllValues alone passes on an empty one).
            assert cond["ForAllValues:StringEquals"] == {"kms:EncryptionContextKeys": ["shop", "attr"]}
            assert cond["Null"] == {
                "kms:EncryptionContext:shop": "false",
                "kms:EncryptionContext:attr": "false",
            }
            assert set(cond) == {"ForAllValues:StringEquals", "Null", "StringEquals"}
            for action in _as_list(stmt["Action"]):
                assert (role, action) not in grants
                grants[(role, action)] = cond["StringEquals"]["kms:EncryptionContext:attr"]
        # Least privilege: who may encrypt or decrypt which secret attribute.
        assert grants == {
            # Onboarding stores both Pey secrets; app home reads back only the key (the self-test), never the
            # webhook secret.
            ("AppHome", "kms:Encrypt"): ["accessToken", "refreshToken", "peyApiKey", "peyWebhookSecret"],
            ("AppHome", "kms:Decrypt"): ["accessToken", "refreshToken", "peyApiKey"],  # self-test (US-05)
            # refreshToken + Encrypt: shop_tokens.access_token() refreshes the 1-hour token and stores it.
            ("Worker", "kms:Decrypt"): ["peyApiKey", "accessToken", "refreshToken"],
            ("Worker", "kms:Encrypt"): ["accessToken", "refreshToken"],
            ("PeyWebhooks", "kms:Decrypt"): ["peyWebhookSecret"],
            # UCP pushes (Pey key) and reads the Admin token through the same refresh as the worker.
            ("UcpApi", "kms:Decrypt"): ["peyApiKey", "accessToken", "refreshToken"],
            ("UcpApi", "kms:Encrypt"): ["accessToken", "refreshToken"],
        }
        # No identity policy grants KMS: the key policy is the only door.
        kms = [
            s
            for s in _identity_statements(template)
            if any(a.startswith("kms:") for a in _as_list(s["Action"]))
        ]
        assert not kms


def _role_logical_id(template: Template, prefix: str) -> str:
    (logical,) = [k for k in template.find_resources("AWS::IAM::Role") if k.startswith(prefix)]
    return logical


def test_scheduler_role_can_only_send_to_jobs_queue(dev: Template) -> None:
    role = _role_logical_id(dev, "SchedulerRole")
    statements = [
        stmt
        for policy in dev.find_resources("AWS::IAM::Policy").values()
        if {"Ref": role} in policy["Properties"]["Roles"]
        for stmt in policy["Properties"]["PolicyDocument"]["Statement"]
    ]
    (jobs,) = [k for k in dev.find_resources("AWS::SQS::Queue") if k.startswith("Jobs") and "Dlq" not in k]
    assert statements == [
        {"Action": "sqs:SendMessage", "Effect": "Allow", "Resource": {"Fn::GetAtt": [jobs, "Arn"]}}
    ]
    trust = dev.find_resources("AWS::IAM::Role")[role]["Properties"]["AssumeRolePolicyDocument"]["Statement"]
    assert trust == [
        {
            "Action": "sts:AssumeRole",
            "Effect": "Allow",
            "Principal": {"Service": "scheduler.amazonaws.com"},
            "Condition": {"StringEquals": {"aws:SourceAccount": {"Ref": "AWS::AccountId"}}},
        }
    ]


def test_schedule_writer_passes_only_the_scheduler_role(dev: Template) -> None:
    role = _role_logical_id(dev, "SchedulerRole")
    (policy,) = dev.find_resources("AWS::IAM::ManagedPolicy").values()
    by_action = {
        a: s for s in policy["Properties"]["PolicyDocument"]["Statement"] for a in _as_list(s["Action"])
    }
    assert set(by_action) == {
        "iam:PassRole",
        "scheduler:CreateSchedule",
        "scheduler:GetSchedule",
        "scheduler:DeleteSchedule",
    }
    assert by_action["iam:PassRole"]["Resource"] == {"Fn::GetAtt": [role, "Arn"]}
    assert by_action["iam:PassRole"]["Condition"] == {
        "StringEquals": {"iam:PassedToService": "scheduler.amazonaws.com"}
    }
    assert ":schedule/ar2p-checkout-dev/*" in json.dumps(by_action["scheduler:CreateSchedule"]["Resource"])


def test_sweeper_enqueues_sweep_every_5_minutes(dev: Template) -> None:
    dev.has_resource_properties("AWS::Scheduler::ScheduleGroup", {"Name": "ar2p-checkout-dev"})
    dev.has_resource_properties(
        "AWS::Scheduler::Schedule",
        {
            "GroupName": "ar2p-checkout-dev",
            "ScheduleExpression": "rate(5 minutes)",
            "Target": Match.object_like({"Input": '{"type":"SWEEP"}', "RoleArn": Match.any_value()}),
        },
    )


def test_alarms_notify_alerts_topic(dev: Template, prod: Template) -> None:
    for template in (dev, prod):
        (topic,) = template.find_resources("AWS::SNS::Topic")
        template.resource_count_is("AWS::SNS::Subscription", 0)  # Jose subscribes after deploy
        alarms = template.find_resources("AWS::CloudWatch::Alarm").values()
        # DLQ, ChargeNeedsAttention, sweeps, GdprNeedsHuman, errors on 6 functions, 2 x (enqueue, signature),
        # and the three tier-0 alarms: push spike, refusals, limit store down (S21)
        assert len(alarms) == 17
        for alarm in alarms:
            assert alarm["Properties"]["AlarmActions"] == [{"Ref": topic}]
    dev.has_resource_properties(
        "AWS::CloudWatch::Alarm",
        {
            "Namespace": "AR2PCheckout/dev",
            "MetricName": "ChargeNeedsAttention",
            "Dimensions": [{"Name": "service", "Value": "worker"}],
            "Statistic": "Sum",
            "Threshold": 0,
            "ComparisonOperator": "GreaterThanThreshold",
        },
    )


def test_budget_on_prod_only(dev: Template, prod: Template) -> None:
    dev.resource_count_is("AWS::Budgets::Budget", 0)
    (policy,) = prod.find_resources("AWS::SNS::TopicPolicy")
    prod.has_resource("AWS::Budgets::Budget", {"DependsOn": [policy]})
    prod.has_resource_properties(
        "AWS::Budgets::Budget", {"Budget": Match.object_like({"BudgetLimit": {"Amount": 20, "Unit": "USD"}})}
    )


def test_jobs_queue_has_dlq(dev: Template) -> None:
    dev.has_resource_properties(
        "AWS::SQS::Queue",
        {"RedrivePolicy": {"deadLetterTargetArn": Match.any_value(), "maxReceiveCount": 5}},
    )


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
    # No reservations: the account quota (10) refuses them, and prod's first deploy would roll back.
    for f in prod.find_resources("AWS::Lambda::Function").values():
        assert "ReservedConcurrentExecutions" not in f["Properties"]


def test_no_secret_value_in_template(dev: Template) -> None:
    dev.resource_count_is("AWS::SecretsManager::Secret", 0)  # referenced by name, never created or embedded


def test_public_route_is_post_and_throttled(dev: Template) -> None:
    dev.has_resource_properties("AWS::ApiGatewayV2::Route", {"RouteKey": "POST /shopify/webhooks"})
    dev.has_resource_properties(
        "AWS::ApiGatewayV2::Stage",
        {"DefaultRouteSettings": {"ThrottlingRateLimit": 50, "ThrottlingBurstLimit": 100}},
    )


def test_worker_consumes_jobs_with_partial_batch_failures(dev: Template) -> None:
    dev.has_resource_properties(
        "AWS::Lambda::Function",
        {
            "Handler": "ar2p_checkout.worker.handler",
            "Timeout": 60,
            "Environment": {
                "Variables": Match.object_like(
                    {
                        "POWERTOOLS_SERVICE_NAME": "worker",
                        "POWERTOOLS_METRICS_NAMESPACE": "AR2PCheckout/dev",
                        "PEY_MAX_LIVE_AMOUNT": "0.01",
                        # shop_tokens.access_token() (token refresh) reads these.
                        "SHOPS_TABLE_NAME": Match.any_value(),
                        "SECRETS_KEY_ID": Match.any_value(),
                        "SHOPIFY_CLIENT_SECRET_NAME": Match.any_value(),
                        "SHOPIFY_CLIENT_ID": Match.any_value(),
                    }
                )
            },
        },
    )
    dev.has_resource_properties(
        "AWS::Lambda::EventSourceMapping",
        {"BatchSize": 1, "FunctionResponseTypes": ["ReportBatchItemFailures"]},
    )
    dev.has_resource_properties("AWS::SQS::Queue", {"VisibilityTimeout": 360})


def test_prod_worker_has_no_live_cap_override_and_no_base_url(prod: Template) -> None:
    (worker,) = [
        f
        for f in prod.find_resources("AWS::Lambda::Function").values()
        if f["Properties"]["Handler"] == "ar2p_checkout.worker.handler"
    ]
    env = worker["Properties"]["Environment"]["Variables"]
    assert "PEY_BASE_URL" not in env and "PEY_MAX_LIVE_AMOUNT" not in env


def test_pey_webhook_route(dev: Template, prod: Template) -> None:
    dev.has_resource_properties("AWS::ApiGatewayV2::Route", {"RouteKey": "POST /pey/webhooks/{shopKey}"})
    prod.has_resource_properties("AWS::Lambda::Function", {"Handler": "ar2p_checkout.pey_webhooks.handler"})


def test_ucp_routes_lambda_and_least_privilege(dev: Template, prod: Template) -> None:
    for key in (
        "GET /s/{shopKey}/ucp/profile",
        "POST /s/{shopKey}/ucp/v1/catalog/search",
        "POST /s/{shopKey}/ucp/v1/checkout-sessions",
        "GET /s/{shopKey}/ucp/v1/checkout-sessions/{id}",
        "PUT /s/{shopKey}/ucp/v1/checkout-sessions/{id}",
        "POST /s/{shopKey}/ucp/v1/checkout-sessions/{id}/complete",
    ):
        dev.has_resource_properties("AWS::ApiGatewayV2::Route", {"RouteKey": key})
    (fn,) = [
        f
        for f in prod.find_resources("AWS::Lambda::Function").values()
        if f["Properties"]["Handler"] == "ar2p_checkout.ucp.api.handler"
    ]
    assert fn["Properties"]["Timeout"] == 29  # under API Gateway's 30 s, over the Pey create deadline
    env = fn["Properties"]["Environment"]["Variables"]
    assert "PEY_BASE_URL" not in env and "PEY_MAX_LIVE_AMOUNT" not in env  # prod: the client's own guards
    assert env["UCP_PLATFORM_JWKS"] == '{"keys": []}'  # no context → fails closed
    assert env["TIER0_MAX_CENTAVOS"] == "200000" and "RATE_LIMITS_TABLE" in env  # tier 0 (S21)
    assert synth_env("dev", tier0MaxCentavos="50000")["TIER0_MAX_CENTAVOS"] == "50000"
    role = _role_logical_id(dev, "UcpApiServiceRole")
    tables = dev.find_resources("AWS::DynamoDB::GlobalTable")
    limits_table = next(lid for lid in tables if lid.startswith("RateLimits"))
    on_limits = {
        a
        for p in dev.find_resources("AWS::IAM::Policy").values()
        if {"Ref": role} in p["Properties"]["Roles"]
        for s in p["Properties"]["PolicyDocument"]["Statement"]
        if limits_table in json.dumps(s["Resource"])
        for a in _as_list(s["Action"])
    }
    assert on_limits == {"dynamodb:UpdateItem"}  # counters only; no read, no delete
    dev.has_resource_properties(
        "AWS::CloudWatch::Alarm",
        {"MetricName": "Tier0Pushes", "Namespace": "AR2PCheckout/dev", "Threshold": 20, "Period": 3600,
         "Dimensions": [{"Name": "service", "Value": "worker"}]},
    )  # fmt: skip
    for metric, event, threshold in (
        ("UcpApiTier0Refused", "ucp.tier0.refused", 50),
        ("UcpApiTier0LimitUnavailable", "ucp.tier0.limit_unavailable", 0),  # >= 1 in 5 min
    ):
        dev.has_resource_properties(
            "AWS::Logs::MetricFilter",
            {
                "FilterPattern": f'{{ $.event = "{event}" }}',
                "MetricTransformations": [
                    Match.object_like({"MetricName": metric, "MetricNamespace": "AR2PCheckout/dev"})
                ],
            },
        )
        dev.has_resource_properties(
            "AWS::CloudWatch::Alarm",
            {"MetricName": metric, "Threshold": threshold, "Period": 300, "AlarmActions": Match.any_value()},
        )
    actions = {
        a
        for p in dev.find_resources("AWS::IAM::Policy").values()
        if {"Ref": role} in p["Properties"]["Roles"]
        for s in p["Properties"]["PolicyDocument"]["Statement"]
        for a in _as_list(s["Action"])
    }
    assert actions == {
        "dynamodb:GetItem",
        "dynamodb:PutItem",
        "dynamodb:UpdateItem",
        "dynamodb:Query",
        # the client secret, for the Admin token refresh
        "secretsmanager:GetSecretValue",
        "secretsmanager:DescribeSecret",
    }


def synth_env(stage: str, **ctx: str) -> dict[str, str]:
    t = synth(stage, **ctx)
    (fn,) = [
        f
        for f in t.find_resources("AWS::Lambda::Function").values()
        if f["Properties"]["Handler"] == "ar2p_checkout.ucp.api.handler"
    ]
    return dict(fn["Properties"]["Environment"]["Variables"])


def test_app_home_routes_and_least_privilege(dev: Template) -> None:
    for route in (
        "GET /app",
        "GET /app/{proxy+}",
        "GET /auth/patch-id-token",
        "POST /app/api/pey",
        "POST /app/api/agent-open",
        "GET /app/api/self-test",
        "POST /app/api/self-test",
    ):
        dev.has_resource_properties("AWS::ApiGatewayV2::Route", {"RouteKey": route})
    dev.has_resource_properties(
        "AWS::Lambda::Function",
        {"Handler": "ar2p_checkout.app_home.handler", "Timeout": 25, "Runtime": "python3.12"},
    )
    role = _role_logical_id(dev, "AppHomeFunction")
    (policy,) = [
        p["Properties"]["PolicyDocument"]["Statement"]
        for p in dev.find_resources("AWS::IAM::Policy").values()
        if {"Ref": role} in p["Properties"]["Roles"]
    ]
    actions = sorted(a for stmt in policy for a in _as_list(stmt["Action"]))
    assert actions == [
        "dynamodb:GetItem",
        "dynamodb:UpdateItem",
        "secretsmanager:DescribeSecret",
        "secretsmanager:GetSecretValue",
    ]


def test_webhooks_lambda_can_only_update_shops(dev: Template) -> None:
    """app/uninstalled removes the secret attributes; it never reads or decrypts them."""
    role = _role_logical_id(dev, "ShopifyWebhooksServiceRole")
    statements = [
        stmt
        for p in dev.find_resources("AWS::IAM::Policy").values()
        if {"Ref": role} in p["Properties"]["Roles"]
        for stmt in p["Properties"]["PolicyDocument"]["Statement"]
    ]
    shops = [s for s in statements if "Shops" in json.dumps(s["Resource"])]
    assert [s["Action"] for s in shops] == ["dynamodb:UpdateItem"]


# --- ADR 010: live Pey outside prod only by explicit opt-in, guards stay ---

PEY_FUNCTIONS = ("ar2p_checkout.worker.handler", "ar2p_checkout.app_home.handler")


def _envs(template: Template) -> dict[str, dict[str, Any]]:
    return {
        f["Properties"]["Handler"]: f["Properties"].get("Environment", {}).get("Variables", {})
        for f in template.find_resources("AWS::Lambda::Function").values()
        if "Handler" in f["Properties"]
    }


def test_pey_live_off_by_default_and_never_on_prod(dev: Template, prod: Template) -> None:
    for template in (dev, prod, synth("prod", peyLive="true", codiTestPhone="0000000000")):
        for env in _envs(template).values():
            assert "PEY_LIVE" not in env and "CODI_TEST_PHONE" not in env
    for handler in PEY_FUNCTIONS:  # the self-test (app home) sends with the worker's client and cap
        assert _envs(dev)[handler]["PEY_MAX_LIVE_AMOUNT"] == "0.01"
        assert "PEY_MAX_LIVE_AMOUNT" not in _envs(prod)[handler]


@pytest.mark.parametrize("flag", ["true", True])  # `-c peyLive=true` arrives as a string
def test_pey_live_on_dev_sets_live_env_and_keeps_the_guards(flag: Any) -> None:
    envs = _envs(synth("dev", peyLive=flag, codiTestPhone="0000000000"))
    for handler in PEY_FUNCTIONS:
        assert envs[handler]["PEY_LIVE"] == "1" and envs[handler]["CODI_TEST_PHONE"] == "0000000000"
        assert "PEY_BASE_URL" not in envs[handler]
    assert envs["ar2p_checkout.worker.handler"]["PEY_MAX_LIVE_AMOUNT"] == "0.01"
    assert envs["ar2p_checkout.worker.handler"]["STAGE"] == "dev"


@pytest.mark.parametrize(
    "context",
    [
        {"peyLive": "true"},
        {"peyLive": "true", "codiTestPhone": "not-a-phone"},
        {"peyLive": "true", "codiTestPhone": "0000000000", "pey_base_url": "https://pey.test"},
    ],
)
def test_pey_live_without_a_test_phone_or_with_a_double_fails_synth(context: dict[str, str]) -> None:
    with pytest.raises(ValueError, match="peyLive"):
        synth("dev", **context)


# --- ADR 015: open payers, demo stack only ---

PUSH_FUNCTIONS = (*PEY_FUNCTIONS, "ar2p_checkout.ucp.api.handler")


def _actions_on_limits(template: Template, role_prefix: str) -> set[str]:
    role = _role_logical_id(template, role_prefix)
    limits_table = next(lid for lid in template.find_resources("AWS::DynamoDB::GlobalTable")
                        if lid.startswith("RateLimits"))  # fmt: skip
    return {
        a
        for p in template.find_resources("AWS::IAM::Policy").values()
        if {"Ref": role} in p["Properties"]["Roles"]
        for s in p["Properties"]["PolicyDocument"]["Statement"]
        if limits_table in json.dumps(s["Resource"])
        for a in _as_list(s["Action"])
    }


def test_open_payers_on_a_live_dev_stack_reaches_every_pushing_lambda() -> None:
    template = synth("dev", peyLive="true", codiTestPhone="0000000000", openPayers="true")
    envs = _envs(template)
    for handler, env in envs.items():
        assert (env.get("OPEN_PAYERS") == "1") == (handler in PUSH_FUNCTIONS), handler
    for handler in PUSH_FUNCTIONS:
        assert envs[handler]["PEY_MAX_LIVE_AMOUNT"] == "0.01"  # the money cap is untouched
    assert "RATE_LIMITS_TABLE" in envs["ar2p_checkout.worker.handler"]
    assert _actions_on_limits(template, "WorkerServiceRole") == {"dynamodb:UpdateItem"}


def test_open_payers_off_by_default(dev: Template) -> None:
    live = synth("dev", peyLive="true", codiTestPhone="0000000000")
    for template in (dev, live):
        for env in _envs(template).values():
            assert "OPEN_PAYERS" not in env
        assert "RATE_LIMITS_TABLE" not in _envs(template)["ar2p_checkout.worker.handler"]
        assert _actions_on_limits(template, "WorkerServiceRole") == set()


@pytest.mark.parametrize(
    ("stage", "context"),
    [
        ("dev", {}),  # no peyLive
        ("dev", {"pey_base_url": "https://sim.example.test"}),  # a double, not live Pey
        ("prod", {}),
        ("prod", {"peyLive": "true", "codiTestPhone": "0000000000"}),  # prod never, even with peyLive
    ],
)
def test_open_payers_without_a_live_non_prod_stack_fails_synth(stage: str, context: dict[str, str]) -> None:
    with pytest.raises(ValueError, match="openPayers"):
        synth(stage, openPayers="true", **context)


def test_a_pey_double_on_dev_gets_only_the_simulator_phone(prod: Template) -> None:
    envs = _envs(synth("dev", pey_base_url="https://sim.example.test"))
    for handler in (*PEY_FUNCTIONS, "ar2p_checkout.ucp.api.handler"):
        assert envs[handler]["PEY_BASE_URL"] == "https://sim.example.test"
        assert envs[handler]["CODI_TEST_PHONE"] == "0000000001" and "PEY_LIVE" not in envs[handler]
        assert envs[handler]["PEY_MAX_LIVE_AMOUNT"] == "1000000"  # no money moves on a double
    assert _envs(synth("dev"))["ar2p_checkout.worker.handler"]["PEY_MAX_LIVE_AMOUNT"] == "0.01"
    for env in _envs(prod).values():
        assert "PEY_BASE_URL" not in env


TOKEN_ARN = "arn:aws:secretsmanager:us-east-2:000000000000:secret:PeySimAccessToken-AbCdEf"


def test_the_hosted_double_token_reaches_every_pey_function_by_arn() -> None:
    t = synth("dev", pey_base_url="https://sim.example.test/store", peySimTokenSecretArn=TOKEN_ARN)
    envs = _envs(t)
    for handler in (*PEY_FUNCTIONS, "ar2p_checkout.ucp.api.handler"):
        assert envs[handler]["PEY_SIM_TOKEN_SECRET_ARN"] == TOKEN_ARN
    reads = [
        res
        for res in t.find_resources("AWS::IAM::Policy").values()
        for st in res["Properties"]["PolicyDocument"]["Statement"]
        if st["Action"] == "secretsmanager:GetSecretValue" and st["Resource"] == TOKEN_ARN
    ]
    assert len(reads) == len(PEY_FUNCTIONS) + 1  # each Pey caller, nobody else
    assert (
        "PEY_SIM_TOKEN_SECRET_ARN"
        not in _envs(synth("dev", pey_base_url="https://s.example.test"))["ar2p_checkout.worker.handler"]
    )


@pytest.mark.parametrize(
    ("ctx", "match"),
    [
        ({"peySimTokenSecretArn": TOKEN_ARN}, "needs pey_base_url"),
        ({"pey_base_url": "https://s.example.test", "peySimTokenSecretArn": "not-an-arn"}, "Secrets Manager"),
    ],
)
def test_the_hosted_double_token_needs_a_double_and_an_arn(ctx: dict[str, str], match: str) -> None:
    with pytest.raises(ValueError, match=match):
        synth("dev", **ctx)


@pytest.mark.parametrize("url", ["https://api.pey.mx", "http://sim.example.test"])
def test_a_pey_double_must_be_https_and_never_live_pey(url: str) -> None:
    with pytest.raises(ValueError, match="never the live"):
        synth("dev", pey_base_url=url)


@pytest.mark.parametrize(
    "missing", ["shopifyClientId", "ucp_platform_profile", "ucp_platform_issuer", "ucp_platform_jwks"]
)
def test_prod_refuses_to_synth_without_its_deploy_config(missing: str) -> None:
    with pytest.raises(ValueError, match=missing):
        synth("prod", **{missing: ""})


def test_ext_api_is_read_only_and_routed(dev: Template) -> None:
    """The Thank-you block's backend can read a charge and the app secret, and nothing else."""
    (fn_id,) = [
        k for k, f in dev.find_resources("AWS::Lambda::Function").items()
        if f["Properties"].get("Handler") == "ar2p_checkout.ext_api.handler"
    ]  # fmt: skip
    role = dev.find_resources("AWS::Lambda::Function")[fn_id]["Properties"]["Role"]["Fn::GetAtt"][0]
    actions: set[str] = set()
    for p in dev.find_resources("AWS::IAM::Policy").values():
        if {"Ref": role} in p["Properties"]["Roles"]:
            for st in p["Properties"]["PolicyDocument"]["Statement"]:
                acts = st["Action"]
                actions |= {acts} if isinstance(acts, str) else set(acts)
    dynamo = {a for a in actions if a.startswith("dynamodb:")}
    assert dynamo == {"dynamodb:GetItem"}, dynamo
    routes = {r["Properties"]["RouteKey"] for r in dev.find_resources("AWS::ApiGatewayV2::Route").values()}
    assert {"GET /ext/charges", "OPTIONS /ext/charges"} <= routes


def test_webhooks_and_draft_creation_have_their_own_throttle(dev: Template) -> None:
    stage = next(iter(dev.find_resources("AWS::ApiGatewayV2::Stage").values()))
    settings = stage["Properties"]["RouteSettings"]
    routes = dev.find_resources("AWS::ApiGatewayV2::Route")
    route_keys = {r["Properties"]["RouteKey"] for r in routes.values()}
    assert routes and set(settings) <= route_keys  # every key names a real route, or the stage update fails
    assert settings["POST /s/{shopKey}/ucp/v1/checkout-sessions"]["ThrottlingRateLimit"] <= 5
    for hook in ("POST /shopify/webhooks", "POST /pey/webhooks/{shopKey}"):
        assert (
            settings[hook]["ThrottlingRateLimit"]
            > stage["Properties"]["DefaultRouteSettings"]["ThrottlingRateLimit"]
        )
    assert set(routes) <= set(stage.get("DependsOn", []))


def test_every_http_lambda_has_an_error_alarm(dev: Template) -> None:
    alarms = dev.find_resources("AWS::CloudWatch::Alarm")
    names = " ".join(alarms)
    for fn in ("ShopifyWebhooks", "PeyWebhooks", "ExtApi", "AppHome", "UcpApi", "Worker"):
        assert f"{fn}Errors" in names, fn
    filters = dev.find_resources("AWS::Logs::MetricFilter").values()
    patterns = {f["Properties"]["FilterPattern"] for f in filters}
    assert patterns == {
        '{ $.event = "webhook.signature_invalid" }',
        '{ $.event = "webhook.enqueue_failed" }',
        '{ $.event = "ucp.tier0.refused" }',  # S21
        '{ $.event = "ucp.tier0.limit_unavailable" }',
    }
    for fn in ("ShopifyWebhooks", "PeyWebhooks"):
        assert f"{fn}SignatureInvalid" in names and f"{fn}EnqueueFailed" in names


def test_stack_is_tagged_with_both_deployed_commits() -> None:
    t = synth("dev", gitSha="abc123", ar2pSha="def456")
    tables = t.find_resources("AWS::DynamoDB::GlobalTable").values()
    assert tables
    for table in tables:
        tags = [tag for replica in table["Properties"]["Replicas"] for tag in replica.get("Tags", [])]
        assert {"Key": "commit", "Value": "abc123"} in tags
        assert {"Key": "ar2pCommit", "Value": "def456"} in tags


def test_worker_dynamodb_actions_per_table_are_least_privilege(dev: Template) -> None:
    """Compliance webhooks (gdpr.py) add Scan/DeleteItem on Charges, DeleteItem on Shops, and only
    Query/UpdateItem/DeleteItem on Checkouts. Never on Events, never a wildcard."""
    role = _role_logical_id(dev, "WorkerServiceRole")
    tables = {
        name: lid
        for lid in dev.find_resources("AWS::DynamoDB::GlobalTable")
        for name in ("Charges", "Shops", "Checkouts", "Events")
        if lid.startswith(name)
    }
    per_table: dict[str, set[str]] = {}
    for p in dev.find_resources("AWS::IAM::Policy").values():
        if {"Ref": role} not in p["Properties"]["Roles"]:
            continue
        for stmt in p["Properties"]["PolicyDocument"]["Statement"]:
            dynamo = {a for a in _as_list(stmt["Action"]) if a.startswith("dynamodb:")}
            for name, lid in tables.items():
                if dynamo and lid in json.dumps(stmt["Resource"]):
                    per_table.setdefault(name, set()).update(dynamo)
    assert per_table == {
        "Charges": {"dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:Query",
                    "dynamodb:Scan", "dynamodb:DeleteItem"},
        "Shops": {"dynamodb:GetItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem"},
        "Checkouts": {"dynamodb:Query", "dynamodb:UpdateItem", "dynamodb:DeleteItem"},
    }  # fmt: skip
    dev.has_resource_properties(
        "AWS::CloudWatch::Alarm",
        {"MetricName": "GdprNeedsHuman", "Namespace": "AR2PCheckout/dev", "Threshold": 0,
         "Dimensions": [{"Name": "service", "Value": "worker"}]},
    )  # fmt: skip
