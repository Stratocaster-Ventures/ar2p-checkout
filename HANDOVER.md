# Handover: AR2P Checkout

For pey's engineers taking over this repo. Everything here matches `main` as of Dec 15, 2026. Depth lives in
[docs/](docs/README.md); this page tells you where to look and what to do first.

## 1. What it is

A Shopify app that adds **"Pagar con CoDi (pey)"** to Shopify checkout as a manual payment method. On `orders/create`
it sends a CoDi push with the **merchant's own** pey key, and marks the order paid when pey confirms. It also serves a
per-shop UCP endpoint, so AI agents can buy through draft orders. Product overview: [README.md](README.md).

## 2. Architecture on one page

```
 Shopify checkout ──orders/create──▶ POST /shopify/webhooks ─▶ ShopifyWebhooks λ ─┐
 Thank-you block ──GET /ext/charges (every 3 s)──▶ ExtApi λ ──read──▶ Charges     │
 Shopify admin (embedded) ──/app…──▶ AppHome λ ──▶ Shops (+KMS)                    ▼
 pey ──codi.pn.payment_received──▶ POST /pey/webhooks/{shopKey} ─▶ PeyWebhooks λ ─▶ SQS jobs ─▶ Worker λ
 AI agents (UCP) ──/s/{shopKey}/ucp/…──▶ UcpApi λ ──CoDi push──▶ pey                 ▲  │       │
                                                                                    │  DLQ     ├─▶ pey (push, poll)
 EventBridge Scheduler: one-time expiry check per charge + 5-min sweeper ───────────┘          ├─▶ Shopify Admin GraphQL
                                                                                               └─▶ Scheduler (create timer)
```

Full diagrams, state machine and data model: [docs/architecture.md](docs/architecture.md). Everything is one CDK
(Python) stack, `AR2PCheckoutApp-{stage}` (`dev` or `prod`), in `infra/ar2p_checkout_infra/`.

| Component | What it is / does |
|-----------|-------------------|
| Shopify app (embedded app home) | Merchant admin page (App Bridge + Polaris web components), served by the `AppHome` Lambda: 5 onboarding steps, $0.01 self-test |
| Manual payment method | "Pagar con CoDi (pey)", created by the merchant in Shopify admin. The worker finds CoDi orders by this exact name |
| Thank-you extension | "Estado del pago (AR2P)" (`extensions/thank-you-codi/`, Preact, built and hosted by Shopify). Read-only: polls `GET /ext/charges` every 3 s and shows the state; it can never trigger a push |
| API Gateway HTTP API | `POST /shopify/webhooks`; `POST /pey/webhooks/{shopKey}`; `GET`/`OPTIONS /ext/charges`; `GET /app`, `/app/{proxy+}`, `/auth/patch-id-token`; `POST /app/api/pey`, `/app/api/agent-open`; `GET`/`POST /app/api/self-test`; UCP under `/s/{shopKey}/ucp/`: `GET profile`, `POST v1/catalog/search`, `POST v1/checkout-sessions`, `GET`/`PUT v1/checkout-sessions/{id}`, `POST v1/checkout-sessions/{id}/complete`. Throttle: 50 rps / burst 100 by default, 100/200 on the two webhook routes, 5/10 on checkout-session create |
| `ShopifyWebhooks` λ (256 MB, 5 s) | Intake: verify HMAC, dedupe on `X-Shopify-Webhook-Id` (table `Events`), enqueue, answer 200. Topics: `orders/create`, `orders/cancelled`, `app/uninstalled` (wipes tokens and pey secrets right here), 3 GDPR topics |
| `PeyWebhooks` λ (256 MB, 10 s) | Verify the Standard Webhooks signature with that shop's `whsec_`, dedupe on `webhook-id`, enqueue `PEY_PAID` |
| `Worker` λ (512 MB, 60 s, SQS batch 1) | Every side effect: create the charge, push to pey, schedule expiry, poll pey, `orderMarkAsPaid`, sweep, GDPR redaction |
| `UcpApi` λ (512 MB, 29 s) | Agent path: profile, catalog, checkout sessions, `complete` (draft order → order → CoDi push). Platform tier (signed purchase authorization) and tier 0 (any agent, per-shop opt-in, ADR 014) |
| `ExtApi` λ (256 MB, 5 s) | Thank-you block backend. Verifies the extension session token, reads the order's head charge, returns state, amount and expiry only |
| `AppHome` λ (256 MB, 25 s) | Install/token exchange, save pey key + webhook secret, $0.01 self-test, agents.md check, tier-0 toggle |
| SQS `Jobs` + `JobsDlq` | Visibility 360 s; after 5 receives a job goes to the DLQ (14-day retention, alarmed). Job types: `SHOPIFY_WEBHOOK`, `PEY_PAID`, `EXPIRY_CHECK`, `SWEEP` |
| EventBridge Scheduler | Group `ar2p-checkout-{stage}`. One-time schedule `exp-{chargeId}` at expiry + 30 s (deletes itself); `Sweeper` every 5 min enqueues `SWEEP` |
| DynamoDB (on-demand; PITR + RETAIN on prod only) | `Shops` (PK `shop`, GSI `byShopKey`; per-shop config and KMS-encrypted secrets). `Charges` (PK `chargeId`, GSIs `byOrder`, `byTxn`, `byStateDue`; charges plus one `order#…` record per order). `Checkouts` (PK `checkoutId`, GSI `byShop`, TTL `ttl`; UCP sessions). `RateLimits` (PK `key`, TTL `expiresAt`; HMAC-keyed counters, no raw phones). `Events` (PK `eventKey`, TTL `ttl` 7 days; webhook dedupe) |
| KMS | One CMK per stage, `alias/ar2p-checkout-{stage}-secrets`, yearly rotation. Per-shop secrets are encrypted attributes with context `{shop, attr}`; the key policy names each Lambda role and the attributes it may use |
| Secrets Manager | One secret: the Shopify client secret, `/{stage}/ar2p-checkout/shopify-client-secret` (created by you, imported by name) |
| SNS | `ar2p-checkout-{stage}-alerts`: every alarm publishes here; no subscription in code |

**Dependency on `ar2p`.** The pey client, Standard Webhooks verification, money and phone helpers come from the open
`ar2p` Python package (Apache-2.0). It isn't on PyPI yet, so it's a local path dependency: `make ar2p-link` symlinks
`vendor/ar2p` to a sibling checkout and the Lambda bundle installs it ([ADR 007](docs/adr/007-ar2p-local-path-dependency.md)).
The dependency is one-way; `ar2p` never imports this repo.

**The agent module is separable.** The agent path is `app/ar2p_checkout/ucp/` (+ `agents_md.py`) and
`infra/ar2p_checkout_infra/ucp_api.py`. The storefront path doesn't need it, with one coupling: `payment.py` and
`worker.py` import `ucp/limits.py` for the open-payer counters (§5). Move that file if you split the module.

## 3. Deploy from zero

Prereqs: AWS CLI with a profile for your account, Node 22 (CDK CLI and Shopify CLI), Python 3.12 + `uv`, `lefthook`,
`gitleaks`, Shopify CLI, a Shopify Partner account with a dev store, and a pey account with CoDi.

```sh
# 1. Both repos side by side (deploy_clean.sh expects ../ar2p by default)
git clone https://github.com/Stratocaster-Ventures/ar2p
git clone https://github.com/Stratocaster-Ventures/ar2p-checkout && cd ar2p-checkout
make ar2p-link AR2P=../ar2p && make install && make check   # check = lint, types, tests, cdk synth

# 2. AWS credentials, then bootstrap CDK once per account/Region
export AWS_PROFILE=<your-profile> AWS_REGION=<your-region>
npx aws-cdk@2 bootstrap

# 3. Create the app in the Shopify Dev Dashboard; note the client id (public) and client secret.
#    Store the secret BEFORE the first deploy (plain string, no trailing newline):
read -rs SHOPIFY_CLIENT_SECRET
printf %s "$SHOPIFY_CLIENT_SECRET" | aws secretsmanager create-secret \
  --name /<stage>/ar2p-checkout/shopify-client-secret --secret-string file:///dev/stdin
unset SHOPIFY_CLIENT_SECRET

# 4. Deploy (fresh worktrees of origin/main of both repos, make check, synth, deploy, tag the stack)
AR2P=../ar2p scripts/deploy_clean.sh <stage> -c shopifyClientId=<client_id> [-c key=value ...]
```

Context flags the stack reads (all public values; every redeploy needs every flag again, a bare redeploy drops them):

| Flag | Purpose | Where |
|------|---------|-------|
| `shopifyClientId` | The app's client id. Without it the app home answers 500 | prod (required) and dev |
| `ucp_platform_profile`, `ucp_platform_issuer`, `ucp_platform_jwks` | The AR2P platform's UCP profile URL, issuer and public JWKS, used to verify agent purchase authorizations | prod (required: synth fails without all four); dev for the agent path |
| `tier0MaxCentavos` | Per-order cap for tier-0 agents, default `200000` ($2,000 MXN) | optional, any stage |
| `peyLive=true` + `codiTestPhone=<10 digits>` | Live pey outside prod, capped at 0.01 MXN, only that phone ([ADR 010](docs/adr/010-live-pey-outside-prod-by-opt-in.md)) | **demo/dev only**; ignored on prod |
| `openPayers=true` | Any payer phone, still 0.01 MXN, rate-limited ([ADR 015](docs/adr/015-open-payers-on-the-demo-stack.md)). Synth fails on prod or without `peyLive` | **demo only** |
| `pey_base_url`, `peySimTokenSecretArn` | Talk to a pey test double (fake key, no money) instead of pey ([ADR 011](docs/adr/011-pey-double-gets-a-fake-key.md)) | dev only; exclusive with `peyLive` |
| `stage`, `gitSha`, `ar2pSha` | Set by `deploy_clean.sh`; don't pass them | — |

With no pey flag, a non-prod stack refuses live pey (fail closed). Prod is live by stage, with no cap; each shop
charges real amounts only after its $0.01 self-test passes.

5. Point `shopify.app.toml` at your app and stack: `client_id`, `application_url` (stack output `AppHomeUrl`),
   `[auth] redirect_urls`, webhook `uri`s (`ShopifyWebhooksUrl`). The repo's file is the maintainer's dev instance.
6. Set `API_URL` in `extensions/thank-you-codi/src/config.ts` to the `ExtApiUrl` output.
7. `shopify app config validate`, then `shopify app deploy --allow-updates` (pushes config and the Thank-you block;
   publishing it needs the network access request approved in the Dev Dashboard). Request protected customer data
   access (the app reads the buyer's phone).
8. Install: Dev Dashboard → Distribution → custom install link for the store (custom distribution = one store per app).
9. Merchant onboarding: create the manual payment method named exactly `Pagar con CoDi (pey)` (phone required), then
   open the app: **1 · Conecta tu llave** (pey key), **2 · Webhook** (paste the URL into portal.pey.mx, paste back
   `whsec_…`), **3 · Prueba de $0.01**, **4 · Hazte visible para agentes** (agents.md theme template), **5 · Cobros
   CoDi de cualquier agente** (optional, off by default). Add the Thank-you block in the checkout editor.
10. Subscribe to the alerts topic (§6). For the agent MCP path, register the store with the platform (`ar2p`
    `scripts/register_merchant.py`, `UcpProfileUrlTemplate` output).

Details: [docs/reference/self-host.md](docs/reference/self-host.md), [docs/reference/shopify.md](docs/reference/shopify.md).

## 4. Config and secrets (names only)

| Name | Set where | Purpose |
|------|-----------|---------|
| `/{stage}/ar2p-checkout/shopify-client-secret` | Secrets Manager, by you (§3) | Shopify HMAC, session tokens, token refresh; also derives the `RateLimits` HMAC pepper. Cached per Lambda container |
| `alias/ar2p-checkout-{stage}-secrets` | KMS, by CDK | Encrypts per-shop `peyApiKey`, `peyWebhookSecret`, `accessToken`, `refreshToken` in `Shops` |
| `peyApiKey`, `peyWebhookSecret` | `Shops` row, by the merchant in the app home | Each merchant's own pey credentials (ADR 002). Never in deploy config |
| `SHOPIFY_CLIENT_ID`, `SHOPIFY_CLIENT_SECRET_NAME` | Lambda env, from `shopifyClientId` / the secret name | App identity |
| `STAGE` | Lambda env | `prod` turns on live pey with no cap and the self-test gate |
| `EVENTS_TABLE_NAME`, `SHOPS_TABLE_NAME` / `SHOPS_TABLE`, `CHARGES_TABLE`, `CHECKOUTS_TABLE`, `RATE_LIMITS_TABLE` | Lambda env, by CDK | Table names |
| `JOBS_QUEUE_URL`, `JOBS_QUEUE_ARN`, `SCHEDULE_GROUP`, `SCHEDULER_ROLE_ARN`, `SECRETS_KEY_ID` | Lambda env, by CDK | Queue, expiry schedules, CMK |
| `PEY_MAX_LIVE_AMOUNT` | Lambda env, by CDK (`0.01` outside prod) | Cap the pey client enforces |
| `PEY_LIVE`, `CODI_TEST_PHONE`, `OPEN_PAYERS` | Lambda env, from `peyLive` / `codiTestPhone` / `openPayers` | Non-prod live-pey switches (demo only) |
| `PEY_BASE_URL`, `PEY_SIM_TOKEN_SECRET_ARN` | Lambda env, from `pey_base_url` / `peySimTokenSecretArn` | pey double (dev only) |
| `UCP_PLATFORM_PROFILE`, `UCP_PLATFORM_ISSUER`, `UCP_PLATFORM_JWKS`, `TIER0_MAX_CENTAVOS` | `UcpApi` env, from context | Agent path allowlist and tier-0 cap |
| `POWERTOOLS_SERVICE_NAME`, `POWERTOOLS_METRICS_NAMESPACE` | Lambda env, by CDK | Log `service`; metrics namespace `AR2PCheckout/{stage}` |
| `API_URL` | `extensions/thank-you-codi/src/config.ts` (constant) | API the Thank-you block reads |
| `AR2P`, `AWS_PROFILE`, `AWS_REGION`, `CDK_REQUIRE_APPROVAL` | Your shell, for `deploy_clean.sh` | ar2p checkout path, credentials, approval mode (default `broadening`) |
| `AR2P_DEPLOY_KEY` | GitHub Actions secret | Read-only deploy key CI uses to check out `ar2p` |

## 5. Off switch and limits

**Open payers (ADR 015), demo only.** `-c openPayers=true` (requires `peyLive=true`, non-prod) adds `OPEN_PAYERS=1`:
the pey client charges the order's own phone instead of only `CODI_TEST_PHONE`. Unchanged: 0.01 MXN cap
(`PEY_MAX_LIVE_AMOUNT`), money only into the store's own pey account. Storefront limits, counted before any push:

- 3 pushes per phone per 10 min (`phone10m`, shared with tier 0)
- 5 per phone per day (`openphoneday`), 200 per store per day (`openshopday`)
- Over a limit: the charge goes `FAILED` (`rate_limited`), no push, the Thank-you block shows "No se pudo cobrar".

**Turn it off:** redeploy with `scripts/deploy_clean.sh <stage>` and every other flag the stack runs with, minus
`-c openPayers=true`. The worker then charges only `CODI_TEST_PHONE` again (ADR 010). (The maintainer's workspace
helper did this with `AR2P_OPEN_PAYERS=0`; it isn't in this repo.)

**Tier 0 (any UCP agent), per shop.** Off by default. On/off: app home step 5, or set `agentOpenEnabled = false` on
the shop's `Shops` row. Limits: per-order cap `TIER0_MAX_CENTAVOS`, 3 pushes per checkout, per phone 3/10 min and
10/day, 30/hour per shop, 20 creates/10 min per IP, 60/hour per agent profile. `agentSalesEnabled = false` turns off
every UCP route for a shop. Commands: [runbook §4.1](docs/reference/runbook.md#41-one-shop).

**Fail-closed behavior.** Non-prod without `peyLive` refuses live pey. `openPayers` on prod or without `peyLive` fails
synth; so does prod without the four required flags. A counter-store error refuses the push (`limit_unavailable`).
In prod a shop can't charge more than $0.01 until its self-test passes. An uncertain push is never resent
(`NEEDS_ATTENTION`, ADR 005).

**No global kill switch** (Q-KILL-SWITCH). AWS-level fallbacks: disable the worker's SQS event source mapping, set
`UcpApi` reserved concurrency to 0 ([runbook §4.2](docs/reference/runbook.md#42-all-shops)).

## 6. Monitoring and alarms

All alarms: "> threshold in one period", missing data = OK, action = SNS `ar2p-checkout-{stage}-alerts`. **Subscribe
an email or pager to it after every new stack**; nothing does it for you. Prod also creates budget `ar2p-monthly`
($20/month, 80% actual and 100% forecast) on the same topic.

| Alarm | Fires when | First move |
|-------|-----------|------------|
| `JobsDlqNotEmpty` | DLQ has messages (1 min) | Runbook §1.1–1.2: inspect routing fields only, fix, redrive (handlers are idempotent) |
| `ChargeNeedsAttention` | Metric `ChargeNeedsAttention` (service `worker`) > 0 in 5 min | Runbook §2: a human decides; money may have moved |
| `WorkerErrors` | Worker Lambda errors > 0 in 5 min | Worker logs, `level = "ERROR"`; duration near 60 s |
| `SweepFailures` | > 0 in 15 min | Worker logs `event = "sweep.failed"` |
| `GdprNeedsHuman` | > 0 in 5 min | Runbook §8 (compile a data request, or a job not applied) |
| `UcpApiErrors` | UCP Lambda errors > 0 in 5 min | UcpApi logs; `ucp.config_invalid` = bad platform flags |
| `Tier0PushSpike` | `Tier0Pushes` > 20 in 1 h, stage-wide | Find the shop in `ucp.tier0.push` logs; turn tier 0 off for it |
| `UcpApiTier0Refused` | > 50 `ucp.tier0.refused` in 5 min | Someone is hammering the limits |
| `UcpApiTier0LimitUnavailable` | ≥ 1 `ucp.tier0.limit_unavailable` in 5 min | `RateLimits` table or pepper broken; tier 0 refuses everything |
| `ShopifyWebhooksErrors`, `PeyWebhooksErrors`, `ExtApiErrors`, `AppHomeErrors` | Lambda errors > 0 in 5 min | That function's logs |
| `ShopifyWebhooksEnqueueFailed`, `PeyWebhooksEnqueueFailed` | > 0 `webhook.enqueue_failed` in 5 min | SQS send failed, sender retries |
| `ShopifyWebhooksSignatureInvalid`, `PeyWebhooksSignatureInvalid` | > 5 `webhook.signature_invalid` in 5 min | Just-rotated secret, or a scanner |

Not alarmed: charges stuck in `PAID` (the sweeper settles them) and a standing stock of `NEEDS_ATTENTION` (the alarm
counts transitions). Logs are Powertools JSON with an `event` field, 14-day retention. Useful events:
`charge.requested`, `charge.paid`, `charge.settled`, `charge.expired`, `charge.failed` (with `reason`),
`charge.needs_attention`, `charge.push_uncertain`, `job.failed`, `webhook.queued`, `ucp.tier0.request`,
`ucp.tier0.push`, `ucp.tier0.refused`. Phones are always masked. Everything else:
[docs/reference/runbook.md](docs/reference/runbook.md).

## 7. Known issue: CDK change set stall

On Dec 15, 2026 a `cdk deploy` of the sibling platform stack (same toolchain: `npx aws-cdk@2` from a
`deploy_clean.sh`, no TTY) printed "creating CloudFormation changeset..." and hung for about 30 minutes. The change set
had reached `CREATE_COMPLETE` / `AVAILABLE` but was never executed, and no approval prompt was shown. Fix:

```sh
# stop the CDK process first, then:
aws cloudformation describe-change-set --stack-name <stack> --change-set-name cdk-deploy-change-set
aws cloudformation execute-change-set --stack-name <stack> --change-set-name cdk-deploy-change-set
aws cloudformation wait stack-update-complete --stack-name <stack>
```

This was safe because that change set was built from the same synth and its assets were already published. The next
deploy ran normally. Check `describe-stacks`, not the local command, when a deploy looks stuck.

Related:

- When a deploy adds IAM statements and there's no TTY, CDK stops with "security-sensitive updates… unable to get a
  confirmation". Read the printed IAM diff, then rerun with `CDK_REQUIRE_APPROVAL=never` (the script passes it as
  `--require-approval`).
- Don't export `OPEN_PAYERS` in the shell when running `deploy_clean.sh`: its `make check` step reads that env var and
  45 tests fail.
- cdk's own S3 asset upload once stalled for over an hour (Dec 8); the script now uploads missing assets with the AWS
  CLI first.

## 8. Rough AWS cost per 1,000 payments (ESTIMATE)

One storefront payment, happy path: buyer approves in about 60 s, the pey webhook arrives, the Thank-you page stays
open, containers are warm and the Admin token is fresh. Counted from the code:

| Step | API GW | Lambda (invocations × MB × assumed s) | DynamoDB WRU / RRU | SQS req | Scheduler | KMS |
|------|--------|---------------------------------------|--------------------|---------|-----------|-----|
| `orders/create` intake | 1 | 1 × 256 × 0.3 | 2 / 0 | 1 send | | |
| Worker: create charge + push | | 1 × 512 × 2 | 15 / 4.5 | 2 (receive, delete) | create 1 timer | 2 |
| pey webhook intake | 1 | 1 × 256 × 0.3 | 2 / 1 | 1 send | | 1 |
| Worker: record payment + `orderMarkAsPaid` | | 1 × 512 × 2 | 12 / 5.5 | 2 | | 1 |
| Expiry check (fires even after payment) | | 1 × 512 × 0.3 | 0 / 1 | 3 | 1 invocation | |
| Thank-you polling (3 s × ~60 s ≈ 21 GETs + up to 21 CORS preflights) | 42 | 42 × 256 × 0.3 | 0 / 42 | | | |
| **Per payment** | **44** | **47 inv., ≈ 5.45 GB-s** | **31 / 54** | **9** | **1** | **4** |

Assumptions: Lambda duration isn't in the CDK config, so 0.3 s per invocation, except 2 s for the two worker jobs that
call pey and Shopify. DynamoDB writes include GSI writes (`Charges` has three GSIs with all attributes projected;
a state change rewrites `byStateDue` twice); items under 1 KB except the `Shops` row (taken as about 2 KB, plus its
GSI). Secrets Manager: no calls per payment (the secret is cached per container; one call per cold start). Logs:
about 1 KB per invocation, about 50 KB per payment.

Prices: list prices as understood, **verify**; not checked against us-east-2 pricing pages (the Lambda page didn't
render its Ohio table on Dec 15, 2026). Free tier ignored.

| Item (per 1,000 payments) | Quantity | Price | Cost |
|---------------------------|----------|-------|------|
| API Gateway HTTP API | 44,000 req | $1.00 / M | $0.044 |
| Lambda requests | 47,000 | $0.20 / M | $0.009 |
| Lambda duration | 5,450 GB-s | $0.0000166667 / GB-s (x86; these functions are arm64, which lists lower) | $0.091 |
| DynamoDB writes | 31,000 WRU | $0.625 / M | $0.019 |
| DynamoDB reads | 54,000 RRU | $0.125 / M | $0.007 |
| SQS | 9,000 req | $0.40 / M | $0.004 |
| EventBridge Scheduler | 1,000 invocations | $1.00 / M | $0.001 |
| KMS | 4,000 req | $0.03 / 10,000 | $0.012 |
| CloudWatch Logs ingestion | ~0.05 GB | $0.50 / GB | $0.025 |
| **Variable total** | | | **≈ $0.21 per 1,000 payments** |

Fixed monthly, whatever the volume:

| Item | Cost / month |
|------|--------------|
| KMS CMK | $1.00 |
| Secrets Manager (1 secret) | $0.40 |
| CloudWatch alarms (17 standard alarms × $0.10, price as understood) | $1.70 |
| Custom metrics (up to 10 × $0.30, billed only for months they receive data; price as understood) | $0 – $3.00 |
| Sweeper (8,640 runs: Scheduler, SQS, Lambda, two GSI queries each) | ≈ $0.05 |
| SQS empty long polls by the worker's event source (rough: ~0.65 M req) | ≈ $0.26 |
| **Fixed total** | **≈ $3.40 – $6.40** |

Not counted: the agent path (draft orders, UCP calls), DynamoDB storage and PITR (negligible at this size), the
app home, cold starts. pey's own fees: per pey's published terms (API terms cl. 6.1), pey charges no per-transaction
fee; the merchant's bank may charge to receive transfers.

## 9. What transfers under §15

- **The bounty deliverable is this repo**, `ar2p-checkout`: the Shopify app, its agents module (`ucp/`), its CDK
  infra, the Thank-you extension and its docs. It's proprietary (`LICENSE`), kept separate for this reason.
- **It depends at build and run time on the open-source `ar2p` core** (Apache-2.0). `ar2p` stays open and anyone can
  use it, the acquirer included.
- **Agent payments optionally involve the AR2P platform at runtime** (MCP mode only): the platform calls this app's
  UCP endpoint, and this app checks the platform's signed purchase authorization against the public key set at
  deploy. Tier-0 agents don't need the platform.
- **The storefront CoDi checkout doesn't depend on the platform.**
- For what the transfer covers and how, see the contest rules §15. The team signs the transfer as the rules provide.

## 10. First week checklist for a new owner

- [ ] Create your own Shopify app in your Partner org (new client id/secret), store the secret under
      `/{stage}/ar2p-checkout/shopify-client-secret` in your account, update `shopify.app.toml` and the extension's
      `API_URL`, and `shopify app deploy`.
- [ ] Deploy a `prod` stage **without** `peyLive`, `codiTestPhone` or `openPayers`, with the four required flags.
- [ ] Subscribe your on-call email or pager to `ar2p-checkout-{stage}-alerts`; confirm the subscription.
- [ ] Rotate every secret you inherited: Shopify client secret (runbook §3.3), and have each pilot merchant create a
      new pey key and webhook secret (§3.1–3.2). Remove the CI deploy key and add your own.
- [ ] Take over or tear down the demo stack and its store; it runs with `openPayers` (ADR 015).
- [ ] Decide `ar2p` packaging: publish it to PyPI or pin a git tag, replacing the local path link (ADR 007).
- [ ] Read [docs/open-questions.md](docs/open-questions.md), especially Q-KILL-SWITCH, Q-STUCK-PAID-ALARM and Q-PCD
      (protected customer data approval, needed before an App Store listing).
- [ ] Run `make check` and one $0.01 self-test on your own store before taking real amounts.
