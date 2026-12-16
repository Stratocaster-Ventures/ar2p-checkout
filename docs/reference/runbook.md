# Operator runbook

What to do when an alarm fires, a charge needs a human, a secret must rotate, payments must stop, or money must go
back. Every step below is grounded in the code it cites. Where the app has no control, this page says so and gives the
real fallback. Gaps are tracked in [open-questions.md](../open-questions.md).

Rules that apply to every step:

- **Never print a secret.** Not the Pey key, a `whsec_…` secret, the Shopify client secret or a token. Check an env
  var with `test -n "$VAR" && echo set`. Never `env`, `printenv` or `echo`.
- **Never print a message body or an order.** They hold buyer phones, names and addresses. Print only the fields named
  below. Phones in notes are `55XXXXXXXX`.
- **Never call the live Pey API** from a laptop to "check". Pey has no sandbox. The merchant checks their own Pey
  account.
- **Deploys and live runs need the maintainer's go** (`CLAUDE.md`, [architecture.md §8](../architecture.md#8-environments-and-deployment)).

## 0. Setup

```sh
export AWS_PROFILE=ar2p AWS_REGION=us-east-2 STAGE=prod   # or dev
# Physical id of a stack resource: res <logical-id prefix> <CloudFormation type>
res() {
  aws cloudformation list-stack-resources --stack-name "AR2PCheckoutApp-$STAGE" --output text \
    --query "StackResourceSummaries[?starts_with(LogicalResourceId,'$1') && ResourceType=='$2'].PhysicalResourceId"
}
DLQ_URL=$(res JobsDlq AWS::SQS::Queue)
CHARGES=$(res Charges AWS::DynamoDB::GlobalTable)
SHOPS=$(res Shops AWS::DynamoDB::GlobalTable)
CHECKOUTS=$(res Checkouts AWS::DynamoDB::GlobalTable)
```

Logical ids come from `infra/ar2p_checkout_infra/app_stack.py`, `ucp_api.py` and `app_home.py`. Alarm and log group
names are generated with the stack name as prefix:

```sh
aws cloudwatch describe-alarms --alarm-name-prefix "AR2PCheckoutApp-$STAGE" \
  --query 'MetricAlarms[].[AlarmName,StateValue]' --output table
aws logs describe-log-groups --log-group-name-prefix "AR2PCheckoutApp-$STAGE" \
  --query 'logGroups[].logGroupName' --output text
```

## 1. Alarms

All alarms notify the SNS topic `ar2p-checkout-{stage}-alerts` (`app_stack.py`, `Alerts`). The topic has **no
subscription in code**: someone must subscribe after each new deploy, or alarms reach no one
([architecture.md §9](../architecture.md#9-observability)). In prod the `ar2p-monthly` budget ($20, 80% actual /
100% forecast) also publishes there.

Every alarm is "> threshold in one period", missing data = OK. Logs are Powertools JSON with an `event` field, so
filter on `event` in CloudWatch Logs Insights.

| Alarm | Means | First checks |
|-------|-------|--------------|
| `JobsDlqNotEmpty` | A job failed 5 receives on the `jobs` queue and moved to the DLQ (14-day retention) | §1.1 below. Then the Worker log group: `event = "job.failed"` |
| `ChargeNeedsAttention` | At least one charge entered `NEEDS_ATTENTION` in 5 min (metric `AR2PCheckout/{stage}` `ChargeNeedsAttention`, `service=worker`, emitted by `worker._needs_attention`). Also fires for a charge expired because its shop was uninstalled (`payment.expiry_check`, state `EXPIRED`, error `shop_uninstalled`) | §2 |
| `SweepFailures` | A 5-min sweep step failed in 15 min (`payment.sweep`). No DLQ: the next tick retries | Worker log group: `event = "sweep.failed"` (has `chargeId`). Repeated failures on one charge: look at that charge (§2.1) |
| `GdprNeedsHuman` | A compliance job needs a person (`gdpr.py`): a customer data request, an unreadable compliance payload, or a `shop/redact` for a shop that is installed again | §8 |
| `WorkerErrors` | The worker Lambda itself errored (import, timeout, out of memory). Per-record failures are reported in `batchItemFailures` and don't count here | Worker log group, `level = "ERROR"`; Lambda console metrics for `Duration` near 60 s |
| `UcpApiErrors` | The UCP Lambda errored (agent path) | UcpApi log group. `event = "ucp.config_invalid"` means the platform allowlist context is bad and every agent route answers 403 (`ucp/api.py`) |
| `ShopifyWebhooksErrors`, `PeyWebhooksErrors`, `ExtApiErrors`, `AppHomeErrors` | That Lambda errored | Its log group. App home answers 500 without `shopifyClientId` context (`infra/.../app_home.py`) |
| `ShopifyWebhooksEnqueueFailed`, `PeyWebhooksEnqueueFailed` | `event = "webhook.enqueue_failed"`: the SQS send failed, the handler answered 500, the sender retries. Lambda errors don't see it | SQS health in the Region, the Lambda's `sqs:SendMessage` grant, throttling. Nothing is lost while the sender keeps retrying |
| `ShopifyWebhooksSignatureInvalid` | More than 5 `webhook.signature_invalid` in 5 min | A burst right after a Shopify client secret rotation: containers still hold the old secret (§3.3). Otherwise a scanner; the 401s are the defense |
| `PeyWebhooksSignatureInvalid` | More than 5 `webhook.signature_invalid` in 5 min | Same log event for an unknown `shopKey`, an uninstalled shop (no secret) and a bad signature (`pey_webhooks.py`). Right after a merchant rotated `whsec_…`: Pey and the stored secret disagree (§3.2). Otherwise a scanner |

There is **no alarm** for charges stuck in `PAID` (Q-STUCK-PAID-ALARM) or for a stock of charges sitting in
`NEEDS_ATTENTION`: the alarm counts transitions (C11). Check §2.1 after any `ChargeNeedsAttention` alert.

### 1.1 Inspect the DLQ safely

Message types are in `worker.py` (`dispatch`): `SHOPIFY_WEBHOOK` (`topic`, `shop`, `payload` = the raw order with
PII), `PEY_PAID` (`shop`, `transactionId`, `amountCentavos`, `chargeId`), `EXPIRY_CHECK` (`chargeId`), `SWEEP`. Print
only routing fields:

```sh
aws sqs receive-message --queue-url "$DLQ_URL" --max-number-of-messages 10 --visibility-timeout 0 \
  --attribute-names ApproximateReceiveCount --output json \
  | jq -c '.Messages[]? | (.Body | fromjson | {type, topic, shop, chargeId}) + {receives: .Attributes.ApproximateReceiveCount}'
```

`--visibility-timeout 0` leaves the messages visible. Never pipe `.Body` whole to the terminal or a file.

### 1.2 Redrive

1. Find the cause first (the Worker log group around the message's time, `event = "job.failed"`). Redriving an
   unfixed failure sends it back to the DLQ after 5 more receives.
2. Redrive is safe to repeat: every handler is idempotent (state + version conditions, the push-intent lease of
   [ADR 008](../adr/008-push-intent-lease.md), `orderMarkAsPaid` at most once per order).
3. Move the messages back to the `jobs` queue (the destination defaults to the original source queue):

   ```sh
   DLQ_ARN=$(aws sqs get-queue-attributes --queue-url "$DLQ_URL" --attribute-names QueueArn \
     --query Attributes.QueueArn --output text)
   aws sqs start-message-move-task --source-arn "$DLQ_ARN"
   aws sqs list-message-move-tasks --source-arn "$DLQ_ARN"
   ```

4. A `SHOPIFY_WEBHOOK` `orders/create` that died before any push leaves its charge in `CREATED`, and the sweeper
   can't see it (Q-STUCK-CREATED). After the redrive, check that charge (§2.1). If the message can't succeed, don't
   redrive it: handle the order by hand (§2.2) and let the message expire.

## 2. A charge in `NEEDS_ATTENTION`

`NEEDS_ATTENTION` means money may have moved but the app won't mark the order paid by itself
([ADR 005](../adr/005-uncertain-push-needs-attention.md)). The app never acts on such a charge again: a later payment
only logs `charge.paid_needs_attention` (`payment.record_payment`). A human decides.

### 2.1 Find it

The log line is the quickest source. Query the Worker **and** UcpApi log groups (the agent path sends pushes from the
UCP Lambda through `worker.deps()`):

```
fields @timestamp, chargeId, shop, reason
| filter event = "charge.needs_attention"
| sort @timestamp desc
```

All charges in the state, from the `Charges` table (key `chargeId`; attributes are camelCase of
`charges/fsm.py` `Charge`, `charges/repository.py`). Don't use GSI `byStateDue`: a charge without `expiresAt` (never
pushed) isn't in it.

```sh
aws dynamodb scan --table-name "$CHARGES" \
  --filter-expression '#s = :na OR (#s = :ex AND #e = :su)' \
  --expression-attribute-names '{"#s":"state","#e":"error"}' \
  --expression-attribute-values '{":na":{"S":"NEEDS_ATTENTION"},":ex":{"S":"EXPIRED"},":su":{"S":"shop_uninstalled"}}' \
  --projection-expression 'chargeId, shop, orderId, amountCentavos, numRef, peyTransactionId, #s, #e, createdAt, paidAt' \
  --output table
```

The filter also catches `EXPIRED` + `shop_uninstalled`, which fires the same alarm (`payment.expiry_check`). The
projection leaves out `phoneEnc` and anything else that isn't listed. The order's head item is `chargeId = order#{shop}#{orderId}`.

### 2.2 Resolve it

Read `error` (set by `charges/fsm.py` `apply`) and the log `event` near it:

| `error` / log event | What happened | Do |
|---------------------|---------------|-----|
| `push_outcome_unknown` | The Pey create call timed out or got a non-clean 5xx, or the worker died mid-push. The buyer may have a push on their phone | Ask the merchant to look in their pey account for a transaction with this amount and reference (`numRef`). Paid: mark the order paid by hand in Shopify admin. Not paid: the app can't resend (no resend from `NEEDS_ATTENTION`); the merchant collects another way or cancels the order |
| `payment_on_unconfirmed_request` | Money arrived on a charge we never confirmed (`CREATED`, or `FAILED` after a 5xx Pey processed) | Merchant confirms the payment in pey. Order still open and amount right: mark paid by hand in Shopify admin |
| `amount_mismatch` | The paid amount differs from the charge | Don't mark paid. Return the payment (§5) and collect the right amount another way |
| `order_already_closed` + log `charge.total_changed` | The order was edited after the push; its total changed | Merchant decides: mark paid if they accept the paid amount, else return it (§5) |
| `order_already_closed` + log `charge.shop_inactive` | Buyer paid, but the shop was uninstalled or its refresh token died, so we couldn't mark the order | Merchant reopens the app (new token), then marks the order paid by hand. The app won't retry |
| `order_already_closed` (other) | A second paid charge for the same order, or the order was already paid or cancelled | Duplicate money: return the extra payment (§5) |
| `EXPIRED` + `shop_uninstalled` (same alarm) | A pending push on a shop that was uninstalled; no poll was possible | Merchant checks pey for a payment. If paid, handle as above |

Never edit `state` in DynamoDB by hand. Every write is conditional on `state` + `version`; a manual edit bypasses the
FSM and the per-order settlement slot.

There is no admin page for these charges yet: *Requieren atención* and its "record refund" action are planned
([merchant-onboarding.md](../features/merchant-onboarding.md)). Until then nothing moves a charge to
`REFUNDED_MANUAL` (Q-REFUND-RECORD). Leave it in `NEEDS_ATTENTION` and note the outcome on the Shopify order.

## 3. Rotating secrets

### 3.1 A shop's Pey API key

1. Prefer a time with no charges in `REQUESTED` for that shop. Polling and expiry use the stored key, and whether a
   new key of the same account sees the old transactions is unknown (Q-PEY-KEY-ROTATION).
2. The merchant creates the new key in their pey account.
3. The merchant opens the app in Shopify admin, pastes it into *Conecta pey* and saves. `POST /app/api/pey`
   (`pey_setup.py`) validates it, checks it with Pey in prod (or on dev with `peyLive`), and overwrites the stored
   ciphertext. Last write wins. The page shows only `••••` + last 4.
4. Pey allows one webhook URL per key. The merchant sets the new key's webhook URL to the shop's
   `PeyWebhooksUrlTemplate` stack output with their `shopKey` (unchanged by rotation).
5. Revoke the old key in pey.

### 3.2 A shop's Pey webhook secret (`whsec_…`)

1. The merchant gets the new secret in pey and saves **only the secret** in *Conecta pey*. A secret-only save keeps
   the stored key (`pey_setup.py`).
2. The app stores one secret per shop, with no overlap. Deliveries signed with the other secret answer 401 until both
   sides match, and `PeyWebhooksSignatureInvalid` may fire. The expiry poll still settles paid charges
   (`payment.expiry_check`), so a missed webhook delays, it doesn't lose, a payment.

### 3.3 The Shopify client secret

The secret is in Secrets Manager as `/{stage}/ar2p-checkout/shopify-client-secret` (`app_stack.py`, imported by name,
not created by CDK). Read by ShopifyWebhooks, ExtApi, AppHome, Worker and UcpApi. Each caches it per container
(`shopify_webhooks._client_secret`, `shop_tokens.shopify_app`; `shortcut:` in code).

1. Rotate it in the Shopify Dev Dashboard.
2. Store the new value without putting it on a command line or in shell history: the Secrets Manager console, or
   `aws secretsmanager put-secret-value --secret-id "/$STAGE/ar2p-checkout/shopify-client-secret" --secret-string file://<path>`
   from a file you then delete. The file must have **no trailing newline** (`file://` stores the bytes exactly and
   nothing strips the value, so a newline breaks every HMAC check and token refresh): write it with `printf %s`, and
   check that `tail -c1 <path> | xxd` doesn't show `0a`.
3. Force new containers on all five functions, for example:

   ```sh
   for p in ShopifyWebhooks ExtApi AppHomeFunction Worker UcpApi; do
     aws lambda update-function-configuration --function-name "$(res "$p" AWS::Lambda::Function)" \
       --description "client secret rotated $(date -u +%FT%TZ)" >/dev/null
   done
   ```

4. Until step 3 finishes, webhooks fail HMAC (401, Shopify retries) and token refreshes fail. Watch
   `ShopifyWebhooksSignatureInvalid`.

The CMK `alias/ar2p-checkout-{stage}-secrets` that encrypts per-shop secrets has automatic yearly rotation
(`enable_key_rotation=True`); nothing to do by hand.

## 4. Disabling payments

### 4.1 One shop

| Path | Control that exists | Effect |
|------|---------------------|--------|
| Checkout | The merchant deactivates the manual payment method (default name "Pagar con CoDi (pey)") in Shopify admin payment settings | New orders don't carry the gateway; the worker ignores them (`payment.start_charge` compares `manualMethodName`) |
| Checkout and agents | The merchant uninstalls the app | `app/uninstalled` sets `UNINSTALLED` and removes tokens and Pey secrets (`shop_tokens.mark_uninstalled`). The worker ignores the shop's orders, Pey webhooks get 401, UCP answers 404. A charge already paid but unsettled goes to `NEEDS_ATTENTION`; a pending one expires with `shop_uninstalled` (§2.2). The Pey key must be re-entered after reinstall |
| Any-agent CoDi (tier 0, S21) | The merchant turns off app home step 5 "Permitir que cualquier agente compatible con UCP…", or an operator sets `agentOpenEnabled = false` (same command as below) | Agents other than the AR2P platform get 403 again; the platform path is untouched. Pushes already sent stay valid until they expire. Spike in tier-0 pushes: alarm `Tier0PushSpike`; find the shop in `ucp.tier0.push` / `ucp.tier0.refused` logs |
| Tier-0 counters | Rotating the Shopify client secret (and redeploying) changes the HMAC key the `RateLimits` keys are derived from, so every tier-0 counter starts again from zero (at most a day of history; Q-S21-PEPPER). Rotate when tier-0 traffic is quiet | — |
| Agents only | `agentSalesEnabled` on the shop's `Shops` row. No UI writes it yet (wizard step 6 is planned), so it is a direct DynamoDB update | `ucp/api.py` answers 404 on every UCP route when it isn't `true` |

```sh
aws dynamodb update-item --table-name "$SHOPS" --key '{"shop":{"S":"<shop>.myshopify.com"}}' \
  --update-expression 'SET agentSalesEnabled = :f' --expression-attribute-values '{":f":{"BOOL":false}}' \
  --condition-expression 'attribute_exists(shop)'   # a typo must fail, not create a stray "active" shop row
```

### 4.2 All shops

**There is no global kill switch** (no flag, env var or setting checked by the worker or the UCP Lambda;
Q-KILL-SWITCH). Fallbacks, all AWS-level, none designed or tested as a switch, all with the maintainer's go:

1. **Stop the checkout worker:** disable its SQS event source mapping. No pushes, polls or settlements run; jobs wait
   in `jobs` (default 4-day retention, so re-enable within that).

   ```sh
   aws lambda update-event-source-mapping --uuid "$(res WorkerSqsEventSource AWS::Lambda::EventSourceMapping)" --no-enabled
   ```

   Re-enable with `--enabled`. Paid charges settle on the next run.
2. **Stop the agent path:** `aws lambda put-function-concurrency --function-name "$(res UcpApi AWS::Lambda::Function)"
   --reserved-concurrent-executions 0`. Agents get errors; nothing is pushed. Undo with
   `delete-function-concurrency`. The setting isn't in the stack, so **every redeploy keeps it**: the agent path stays
   off until someone runs `delete-function-concurrency`.
3. **Last resort:** ask each merchant to deactivate the payment method or uninstall (§4.1).

Neither step stops the $0.01 self-test, which runs in `AppHomeFunction` (§6.3 step 2).

Don't remove `peyApiKey` from rows to stop pushes: those orders become `FAILED` (`pey_not_configured`) with no way
back (Q-PEY-NOT-CONFIGURED-RESEND).

## 5. Refunds and disputes

The app has **no refund API path**. Pey's spec (`spec/pey-openapi.json`) gives the app no refund call, and the code
sends none. The FSM has `NEEDS_ATTENTION → REFUNDED_MANUAL` on `REFUND_RECORDED` (`charges/fsm.py`), but no handler or
page fires that event yet (Q-REFUND-RECORD). The Thank-you block would show `refunded` for that state
(`ext_api.py`).

Manual path (the planned *Requieren atención* copy, [merchant-onboarding.md](../features/merchant-onboarding.md)):

1. The merchant returns the payment from their bank app: "Devuelve el pago desde tu app bancaria (CoDi permite
   devolver pagos recibidos)".
2. The merchant records the refund on the order in Shopify admin. For a manual payment method Shopify only records
   it; it moves no money.
3. Note on the order what was returned and when. Leave the charge in `NEEDS_ATTENTION` until the record-refund action
   exists.

Disputes: no Pey dispute event is handled (only `codi.pn.payment_received`, `pey_webhooks.py`). A buyer dispute goes
through their bank and the merchant, outside the app.

Live test payments (0.01 MXN) are refunded the same way (live run L8, [testing.md §4](testing.md#4-live-001-jose-present-never-in-ci)).

## 6. Dev only

### 6.1 Deploying

Manual, by the maintainer ([architecture.md §8](../architecture.md#8-environments-and-deployment)); never from CI.

1. `AR2P=/path/to/ar2p scripts/deploy_clean.sh <stage> -c shopifyClientId=<client_id> [-c …]` (AWS credentials in
   the environment). It makes fresh detached worktrees of `origin/main` of **both** repos, links `vendor/ar2p` to the
   clean ar2p ([ADR 007](../adr/007-ar2p-local-path-dependency.md), `infra/ar2p_checkout_infra/lambda_code.py`), runs
   `make check` (with the ar2p tests), synthesizes, uploads any zip asset S3 doesn't have with the AWS CLI (cdk's own
   asset upload stalled for over an hour on Dec 8; check `describe-stacks`, not the local command, if a deploy seems
   stuck), deploys that synthesized app with `--require-approval broadening`, tags the stack `commit=<sha>` and
   `ar2pCommit=<sha>`, and removes the worktrees. Put both printed SHAs in the deploy note. Never deploy from a working
   tree: it can hold uncommitted or unmerged code (readiness S8). A security-sensitive change (IAM/KMS broadening) stops
   without a TTY after printing its diff; read it, then rerun with `CDK_REQUIRE_APPROVAL=never` only if it's what the
   reviewed PR intended.
2. Prod adds `-c ucp_platform_profile=… -c ucp_platform_issuer=… -c ucp_platform_jwks=…` and refuses to synth
   without them (`PROD_CONTEXT` in `app_stack.py`). To preview first, run `cdk diff` with the same context from a
   clean worktree.
3. Check what's running: `aws cloudformation describe-stacks --stack-name AR2PCheckoutApp-<stage> --query
   'Stacks[0].Tags'`.
4. After a first deploy: subscribe to the alerts topic, point the Shopify TOML webhooks at the `ShopifyWebhooksUrl`
   output ([reference/shopify.md §2](shopify.md#2-app-configuration)).

Redact `CODI_TEST_PHONE` (`55XXXXXXXX`) before pasting a `cdk diff` anywhere.

### 6.2 Which Pey the dev stack talks to

Chosen at deploy time by context; switching is a redeploy.

| Context | Effect | Source |
|---------|--------|--------|
| none | The Pey client refuses the live API (fail closed). Keys are saved unverified | `pey_setup.pey_live()`, [ADR 010](../adr/010-live-pey-outside-prod-by-opt-in.md) |
| `-c peyLive=true -c codiTestPhone=$CODI_TEST_PHONE` | Live Pey from dev: `PEY_LIVE=1`, cap `PEY_MAX_LIVE_AMOUNT=0.01`, only `CODI_TEST_PHONE` may be charged. Real money: only after the maintainer says "go live" | `pey_live_env`, ADR 010 |
| `-c pey_base_url=https://…` | Simulator mode: a Pey double, either hosted 24/7 by the platform stack (`ar2p` `-c peySim=true`; pass its outputs as `-c pey_base_url=<PeySimStoreUrl> -c peySimTokenSecretArn=<PeySimTokenSecretArn>`, `ar2p` ADR 010, `testing.md` §5c) or behind a tunnel (§5b). With `peySimTokenSecretArn`, the worker, app home and UCP API read the hosted double's token from Secrets Manager (`worker.sim_key`) and may read only that ARN; otherwise they send the fake key `sim-key-not-real`. Before going back to live Pey, tear down `peySim` on the platform first (its copy of the store's `whsec_` must go). The worker never sends the shop's key to a double, the only payer is the placeholder `0000000001`, no money moves | `pey_double_env`, `worker.pey_client`, [ADR 011](../adr/011-pey-double-gets-a-fake-key.md); simulator steps in `ar2p` `docs/reference/testing.md` §5b |

Synth fails for `peyLive` without a 10-digit phone, for both options together, and for a `pey_base_url` that isn't
https or points at a `pey.mx` host. It also fails for `peySimTokenSecretArn` without `pey_base_url` or that isn't a
Secrets Manager ARN. Prod ignores all of them.

### 6.3 Stop live Pey on dev, then go back to the simulator

Use this to end a live session (`-c peyLive=true`). Do the steps in order, with the maintainer's go. Steps 1–3 stop
new pushes in minutes, without a redeploy. Steps 4–6 bring the simulator back.

1. **Stop the agent path and the worker** (§4.2 steps 1–2): set `UcpApi` reserved concurrency to 0 and disable the
   `WorkerSqsEventSource` mapping. From then on, no agent `complete` and no `orders/create` job can push.
2. **Stop the self-test.** It runs in `AppHomeFunction`, not in the worker, so step 1 doesn't stop it. Nobody presses
   *Enviar prueba* from here on. To enforce that, set `AppHomeFunction` reserved concurrency to 0. This also takes
   the whole admin page down until you run `delete-function-concurrency`.
3. **Let the last live push run out.** Wait at least **7 minutes** after the last live push: expiry is 360 s, plus
   the 30 s expiry grace, plus a margin. Then check that dev has no live charge still `REQUESTED`:

   ```sh
   aws dynamodb scan --table-name "$CHARGES" --filter-expression '#s = :r' \
     --expression-attribute-names '{"#s":"state"}' --expression-attribute-values '{":r":{"S":"REQUESTED"}}' \
     --projection-expression 'chargeId, shop, amountCentavos, expiresAt' --output table
   ```

   Look at any `REQUESTED` row before you continue: its expiry and settlement jobs still go to the worker. If you
   switch now, the worker polls a live `transactionId` against the simulator, and the job lands in the DLQ. For the
   same reason, re-enable the worker (`--enabled`) before step 4 while the stack is still live, so that a paid
   charge settles against live Pey. Then disable it again.
4. **Bring the simulator up on the platform** (`ar2p`: deploy with `-c peySim=true`; see its `docs/reference/
   testing.md` §5c). Note its outputs `PeySimStoreUrl` and `PeySimTokenSecretArn`.
5. **Redeploy dev in simulator mode** with §6.1's `scripts/deploy_clean.sh dev`, passing **every** context flag the
   stack runs with. A bare deploy breaks dev: the admin page needs `shopifyClientId`, and the agent path needs the
   platform's UCP keys.
   - Keep: `-c shopifyClientId=…`, `-c ucp_platform_profile=…`, `-c ucp_platform_issuer=…`, `-c ucp_platform_jwks=…`.
     Their current values are in the deployed `UcpApi` function's environment (`SHOPIFY_CLIENT_ID`,
     `UCP_PLATFORM_PROFILE`, `UCP_PLATFORM_ISSUER`, `UCP_PLATFORM_JWKS`). A script can read them into the command
     without printing them. That is how the maintainer's live redeploy script works.
   - Add: `-c pey_base_url=<PeySimStoreUrl> -c peySimTokenSecretArn=<PeySimTokenSecretArn>`.
   - Drop: `-c peyLive=true` and `-c codiTestPhone=…` (synth fails if `peyLive` and `pey_base_url` are given
     together).
6. **Verify and reopen.** In the `UcpApi`, `Worker` and `AppHomeFunction` environments, `PEY_BASE_URL` must be set
   and `PEY_LIVE` must be unset. Check that each variable exists; don't print its value. The platform's `/m/pey-mode`
   must answer `{"pey":"double"}`. Then undo steps 1–2: `delete-function-concurrency` for `UcpApi` (and
   `AppHomeFunction`), and `--enabled` for the worker mapping. A redeploy doesn't undo them (§4.2).

Going live again is the reverse: tear down `peySim` on the platform first (§6.2), then redeploy with `peyLive` and
`codiTestPhone` instead of `pey_base_url`.

## 7. Metrics export (read-only)

`scripts/metrics_export.py` scans the Charges table (projection: non-PII charge fields only, never `phoneEnc`) and
prints Markdown: charges and shops, payments received (`paidAt` set, any state) and MXN kept, manual refunds, push → paid and paid → order-marked-paid seconds (p50, p90,
mean; nearest-rank, so every value was really observed), and counts by state. Logic: `charges/metrics.py`.

```sh
AWS_PROFILE=ar2p AWS_REGION=us-east-2 uv run --all-packages python scripts/metrics_export.py --stage dev
```

Push → paid in minutes instead of seconds means the webhook isn't landing and the expiry check's poll is settling
charges (check `PeyWebhooksSignatureInvalid`, §1).

## 8. Compliance requests (GDPR)

Shopify's compliance webhooks are applied by the worker (`gdpr.py`,
[features/gdpr-webhooks.md](../features/gdpr-webhooks.md)). Shopify expects each one done **within 30 days**. The
`GdprNeedsHuman` alarm means one wasn't finished automatically. Find which (Worker log group):

```
fields @timestamp, event, shop, topic, webhookId, dataRequestId, orderIds, reason
| filter event in ["gdpr.data_request", "gdpr.unreadable", "gdpr.shop_redact_skipped"]
| sort @timestamp desc
```

The logs hold ids only. Never paste a buyer's email, phone or name into a ticket or a chat; phones are `55XXXXXXXX`.

### 8.1 `gdpr.data_request`: compile the customer's data

The app sends nothing anywhere; the operator gives the merchant what we hold for `orderIds` (Shopify's
`orders_requested`) at `shop`, then the merchant answers the customer.

1. Charges of each order (GSI `byOrder`, key `{shop}#{orderId}`):

   ```sh
   aws dynamodb query --table-name "$CHARGES" --index-name byOrder      --key-condition-expression 'orderKey = :k'      --expression-attribute-values '{":k":{"S":"<shop>#<orderId>"}}'      --projection-expression 'chargeId, orderId, amountCentavos, #s, numRef, peyTransactionId, createdAt, requestedAt, paidAt, settledAt, phoneMasked'      --expression-attribute-names '{"#s":"state"}' --output table
   ```

   `phoneEnc` (if present) is the same phone Shopify holds on the order, KMS-encrypted: say "the phone on the
   order" instead of decrypting it.
2. Agent-path checkouts for the shop (GSI `byShop`), keeping those whose `orderId` is in the list:

   ```sh
   aws dynamodb query --table-name "$CHECKOUTS" --index-name byShop      --key-condition-expression 'shop = :s' --expression-attribute-values '{":s":{"S":"<shop>"}}'      --projection-expression 'checkoutId, orderId, orderName, phoneLast4, createdAt' --output table
   ```

3. Write it up for the merchant: per order, the charges (amount in MXN = `amountCentavos / 100`, state, dates,
   `peyTransactionId`) and the masked phone fields. Plus: the app stores no name, email or address; Pey holds the
   payment itself under the merchant's own Pey account.
4. Hand it to the merchant through the maintainer (the agent never sends it: CLAUDE.md "No outbound communication"). Note the
   `dataRequestId` and the date it was sent.

No orders listed (`orderIds: []`): we hold nothing for that customer; tell the merchant so.

### 8.2 `gdpr.unreadable`

`reason` says what was wrong. The body is gone (the intake keeps ids only), so find the delivery by `webhookId` in the
app's webhook delivery details in the Shopify Dev Dashboard (exact page not verified yet) and apply it by hand: for a redact, the same
`REMOVE`/`delete-item` calls `gdpr.py` makes (`phoneEnc`, `phoneMasked` on charges; `phoneLast4`, `orderUrl` on
checkouts; for `shop/redact` every row of the shop).

### 8.3 `gdpr.shop_redact_skipped`

The shop is `ACTIVE` again (reinstalled after the uninstall that triggered `shop/redact`), so nothing was deleted.
Check `installedAt` / `uninstalledAt` on the `Shops` row. If the merchant is really using the app again, keep the data
and note it (Q-GDPR-REINSTALL). If not, delete the shop's rows by hand (§8.2) within the 30 days.

## 9. When `ar2p` goes public

`ar2p` is private today, so CI reads it with a deploy key and the docs call it private (Q-AR2P-DEP,
[ADR 007](../adr/007-ar2p-local-path-dependency.md)). Right after `Stratocaster-Ventures/ar2p` is made public:

- [x] (Dec 15, with the move to Stratocaster-Ventures) `.github/workflows/ci.yml`: drop the `ssh-key: ${{ secrets.AR2P_DEPLOY_KEY }}` line from the `ar2p` checkout
      (fork PRs get no secrets, so CI fails for outside contributors until then).
- [ ] Delete the deploy key from `ar2p` (Settings → Deploy keys) and the `AR2P_DEPLOY_KEY` secret from this repo.
- [ ] Reword "`ar2p` is private" to "the `ar2p` library, not on PyPI yet" in `Makefile`, `pyproject.toml`,
      `.github/workflows/ci.yml`, `tests/conftest.py`, the `importorskip` reasons (`tests/payment/conftest.py`,
      `tests/ucp/conftest.py`, `tests/test_self_test.py`, `tests/test_pey_setup.py`),
      `app/ar2p_checkout/pey_setup.py`, `app/ar2p_checkout/self_test.py`, ADR 007 and open-questions C7 /
      Q-AR2P-DEP.
- [ ] Pin `ar2p` to a git tag instead of `main` (Q-AR2P-DEP).
- [ ] Rerun CI on `main` in both repos.
- [ ] Settings → Actions → General → "Require approval for all outside collaborators"; Settings → Code security →
      turn on Private vulnerability reporting (`SECURITY.md` points to it).
