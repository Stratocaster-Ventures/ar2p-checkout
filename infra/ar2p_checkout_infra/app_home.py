"""App home Lambda and routes: `GET /app`, `GET /app/{proxy+}`, `GET /auth/patch-id-token`,
`POST /app/api/pey`, `GET`/`POST /app/api/self-test`, `POST /app/api/agent-open`.

Kept out of `app_stack.py` so parallel feature PRs don't collide in one file.
"""

from __future__ import annotations

import aws_cdk as cdk
from aws_cdk import aws_apigatewayv2 as apigw
from aws_cdk import aws_apigatewayv2_integrations as integrations
from aws_cdk import aws_dynamodb as dynamodb
from aws_cdk import aws_iam as iam
from aws_cdk import aws_kms as kms
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs
from aws_cdk import aws_secretsmanager as secretsmanager
from constructs import Construct

from ar2p_checkout_infra.lambda_code import app_code


class AppHome(Construct):
    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        stage: str,
        api: apigw.HttpApi,
        shops: dynamodb.TableV2,
        secrets_key: kms.Key,
        client_secret: secretsmanager.ISecret,
        extra_env: dict[str, str] | None = None,
    ) -> None:
        super().__init__(scope, construct_id)
        # The client id is public (it ships in every page's shopify-api-key meta). Set it at deploy:
        # `cdk deploy -c stage=dev -c shopifyClientId=<id>`. Without it the Lambda answers 500.
        client_id = self.node.try_get_context("shopifyClientId") or ""
        self.function = lambda_.Function(
            self,
            "Function",
            runtime=lambda_.Runtime.PYTHON_3_12,
            architecture=lambda_.Architecture.ARM_64,
            handler="ar2p_checkout.app_home.handler",
            code=app_code(),
            memory_size=256,
            # The $0.01 self-test push: the Pey client's create deadline is 20 s; under API Gateway's 30 s.
            # A cut-off push would only become an uncertain self-test, but don't invite it.
            timeout=cdk.Duration.seconds(25),
            environment={
                "SHOPS_TABLE_NAME": shops.table_name,
                "SECRETS_KEY_ID": secrets_key.key_arn,
                "SHOPIFY_CLIENT_SECRET_NAME": client_secret.secret_name,
                "SHOPIFY_CLIENT_ID": client_id,
                "POWERTOOLS_SERVICE_NAME": "app-home",
                "STAGE": stage,
                # `PEY_LIVE` + `CODI_TEST_PHONE` on a non-prod stage opted into live Pey (ADR 010):
                # the key form then checks the key with Pey.
                **(extra_env or {}),
            },
            log_group=logs.LogGroup(
                self,
                "Logs",
                retention=logs.RetentionDays.TWO_WEEKS,
                removal_policy=cdk.RemovalPolicy.RETAIN if stage == "prod" else cdk.RemovalPolicy.DESTROY,
            ),
        )
        shops.grant(self.function, "dynamodb:GetItem", "dynamodb:UpdateItem")
        client_secret.grant_read(self.function)
        # The CMK's policy doesn't delegate to IAM (see app_stack), so name the role in the key policy itself.
        # In a key policy, Resource "*" means this key only.
        role = self.function.role
        assert role is not None
        # App home stores both Pey secrets (onboarding). It decrypts only the key, for the $0.01 self-test it
        # sends with the shop's own client (US-05); the webhook secret stays write-only here.
        grants = (
            ("kms:Encrypt", ["accessToken", "refreshToken", "peyApiKey", "peyWebhookSecret"]),
            ("kms:Decrypt", ["accessToken", "refreshToken", "peyApiKey"]),
        )
        for action, attrs in grants:
            secrets_key.add_to_resource_policy(
                iam.PolicyStatement(
                    principals=[iam.ArnPrincipal(role.role_arn)],
                    actions=[action],
                    resources=["*"],
                    # Only with our {shop, attr} encryption context and only these attributes: no other use of
                    # the key. (ForAllValues passes on an empty context, hence the Null check.)
                    conditions={
                        "ForAllValues:StringEquals": {"kms:EncryptionContextKeys": ["shop", "attr"]},
                        "Null": {
                            "kms:EncryptionContext:shop": "false",
                            "kms:EncryptionContext:attr": "false",
                        },
                        "StringEquals": {"kms:EncryptionContext:attr": attrs},
                    },
                )
            )

        integration = integrations.HttpLambdaIntegration("AppHomeIntegration", self.function)
        for path in ("/app", "/app/{proxy+}", "/auth/patch-id-token"):
            api.add_routes(path=path, methods=[apigw.HttpMethod.GET], integration=integration)
        for path in ("/app/api/pey", "/app/api/agent-open"):
            api.add_routes(path=path, methods=[apigw.HttpMethod.POST], integration=integration)
        api.add_routes(
            path="/app/api/self-test",
            methods=[apigw.HttpMethod.GET, apigw.HttpMethod.POST],
            integration=integration,
        )
        cdk.CfnOutput(scope, "AppHomeUrl", value=f"{api.api_endpoint}/app")
