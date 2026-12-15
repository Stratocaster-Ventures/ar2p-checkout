# Architecture

AR2P Checkout is a Shopify app on AWS: Python 3.12 Lambdas behind API Gateway (HTTP API), DynamoDB, SQS and
EventBridge Scheduler, all deployed by CDK (Python) as the stack `AR2PCheckoutApp-{stage}`
([ADR 001](adr/001-python-lambda-cdk.md)). Ported from the planning pack's `ARCHITECTURE.md` and `SHOPIFY_APP.md` on
Dec 1, 2026 ([ADR 006](adr/006-repo-is-docs-source-of-truth.md)). Shopify specifics are in
[reference/shopify.md](reference/shopify.md).

## 1. Relationship to `ar2p` (one-way)

- `ar2p` is the open core (Apache-2.0): the Pey client, Standard Webhooks verification, money and phone utils, the
  mandate engine, the `dev.ar2p.codi_push` handler schemas, and the MCP server.
- This repo is the Pey Shopify bounty deliverable. If it wins, its IP is assigned to Pey, so it stays a separable
  component.
- **Dependency direction:** `ar2p-checkout` → `ar2p` (the Python package, pinned to a git tag). Never the reverse.
  Today `app/pyproject.toml` doesn't list `ar2p` yet; how CI installs it is an [open question](open-questions.md).
- The AR2P MCP server talks to this app **only over the public protocol** (UCP REST + `dev.ar2p.codi_push`), exactly
  as it would talk to any other merchant.
- Cross-repo docs (Pey API, the open protocol, the MCP server) live in the `ar2p` repo's `docs/`.

## 2. Components

```mermaid
flowchart LR
  subgraph App["AR2P Checkout (AWS, CDK)"]
    UCP["UCP business API<br/>per shop"]
    WHS["Shopify webhooks"]
    WHP["Pey webhooks"]
    EXT["Extension API<br/>(Thank-you block)"]
    HOME["App home (admin UI)"]
    Q[["SQS jobs + DLQ"]]
    W["Worker Lambda"]
    EB["EventBridge Scheduler<br/>(expiry timers, 5-min sweeper)"]
    ADB[("DynamoDB<br/>Shops, Charges,<br/>Checkouts, Events")]
  end
  MCP["AR2P MCP server<br/>(ar2p repo)"]
  SHOP["Shopify<br/>Admin GraphQL, checkout"]
  PEY["Pey API<br/>api.pey.mx"]
  BANK["Buyer's bank app"]

  MCP -->|UCP REST + codi_push| UCP
  UCP --> ADB
  UCP --> Q
  WHS --> Q
  EXT --> ADB
  EXT --> Q
  HOME --> ADB
  Q --> W
  W -->|POST /codi/pn, /codi/qr| PEY
  W -->|GET /transaction/id| PEY
  W -->|GraphQL| SHOP
  W --> EB
  EB --> Q
  PEY -->|push| BANK
  PEY -->|codi.pn.payment_received| WHP
  WHP --> Q
  SHOP -->|orders/create, orders/cancelled,<br/>app/uninstalled, GDPR| WHS
```

| Component | Runtime | Responsibility | Status |
|-----------|---------|----------------|--------|
| App home | Lambda (Py) | Embedded admin (App Bridge + Polaris web components): onboarding, charges list, settings | PR #6 (install, token exchange, page shell); *Conecta pey* (Pey key + webhook secret, `POST /app/api/pey`) in PR; *Prueba de $0.01* (`GET`/`POST /app/api/self-test`, polls Pey; sends with the shop's own client, so the role may `kms:Decrypt` `peyApiKey`) in PR #22; *Hazte visible para agentes* (`GET /app/api/agents-md` via the `GET /app/{proxy+}` route: an unauthenticated GET of the store's public `/agents.md`, 5 s timeout, looking for our marker; no new route or permission) in PR #36; *Cobros CoDi de cualquier agente* (`POST /app/api/agent-open`, writes `agentOpenEnabled`; `agents-md` then compares the live section with the expected variant, `outdated` if different) in PR #42 (S21); other pages planned |
| Shopify webhooks | Lambda (Py) | Verify HMAC, dedupe, enqueue. Topics: `orders/create`, `orders/cancelled`, `app/uninstalled`, GDPR ×3 | PR #1 |
| Pey webhooks | Lambda (Py) | `POST /pey/webhooks/{shopKey}`: verify the Standard Webhooks signature with that shop's secret, dedupe by `webhook-id`, enqueue | PR #7 |
| Extension API | Lambda (Py) | Thank-you block calls: status, confirm phone + send, resend, QR. Verifies the extension session token | planned |
| UCP business API | Lambda (Py) | Per-shop profile, `catalog/search`, `checkout-sessions` create/get/update/complete/cancel | PR #8 (no cancel yet) |
| Worker | Lambda (Py) on SQS | All side effects: Pey calls, Shopify mutations, scheduler create/delete, state transitions; compliance (GDPR) redacts | PR #7 (FSM + repository in PR #3); GDPR in the S6 PR |
| Expiry scheduler | EventBridge Scheduler (one-time) + 5-min sweeper schedule | Poll Pey when a push expires (Pey sends no expiry event) | sweeper schedule in PR #4; one-time timers and the sweep job in PR #7 |

The checkout UI extension is the only part not deployed by CDK: Shopify builds and hosts it (`shopify app deploy`).

Routes (API Gateway HTTP API) are listed in [reference/shopify.md §3](reference/shopify.md#3-routes).

## 3. Tenancy and credentials

- **Each merchant brings its own Pey account and API key** ([ADR 002](adr/002-each-merchant-uses-its-own-pey-key.md)).
  - In onboarding, the merchant pastes their key and webhook secret. The app stores both KMS-encrypted in `Shops`.
  - The merchant sets the Pey webhook URL `https://{APP_HOST}/pey/webhooks/{shopKey}` in the Pey portal (Developer →
    gear → webhook). Pey allows one webhook per API key.
  - So every charge goes to the credential holder's own account (Reglas §7(c)), and the app never aggregates other
    businesses' payments or resells API access.
- **`bankAccountId` is never used.** It would let one key collect for CLABEs it doesn't own.
- **The demo store is the maintainer's**, with the maintainer's Pey key, so all demo money goes to the maintainer's own CLABE.
- **Secrets at rest:**
  - Per-shop Pey key and webhook secret, and Shopify offline access and refresh tokens: KMS-encrypted attributes in
    DynamoDB, under one CMK per stage (`alias/ar2p-checkout-{stage}-secrets`, PR #4).
  - Shopify app client secret: Secrets Manager, `/{stage}/ar2p-checkout/shopify-client-secret`, a plain string
    (PR #1).
- **The CMK's key policy lets the account root administer the key but not use it** (PR #4). A Lambda that needs to
  decrypt must be named in the key policy (`secrets_key.add_to_resource_policy`); `grant_decrypt` alone writes an IAM
  policy KMS won't honor.
- **Who may use the CMK, per attribute** (key-policy statements, each conditioned on the encryption context
  `{shop, attr}` and the attribute names below; asserted in `infra/tests/test_app_stack.py`):

  | Lambda role | `kms:Encrypt` | `kms:Decrypt` |
  |-------------|---------------|---------------|
  | AppHome | `accessToken`, `refreshToken`, `peyApiKey`, `peyWebhookSecret` | `accessToken`, `refreshToken` |
  | Worker | `accessToken`, `refreshToken` | `peyApiKey`, `accessToken`, `refreshToken` |
  | PeyWebhooks | — | `peyWebhookSecret` |
  | UcpApi | `accessToken`, `refreshToken` | `peyApiKey`, `accessToken`, `refreshToken` |
  | ShopifyWebhooks | — (`app/uninstalled` only removes attributes) | — |

  App home stores the merchant's Pey secrets but can never read them back.
- **Custom distribution = one store per app.** Each pilot gets its own app instance with its own `client_id` and
  secret, all pointing at the same backend. So the backend is multi-app: an `AppCredentials` map `client_id → secret`
  and `Shops.clientId`. PR #1 checks one secret on one route (Q-SHOP-MULTIAPP-HMAC).

## 4. Flows

### 4.1 Checkout path (normal Shopify checkout, P0)

```mermaid
sequenceDiagram
  autonumber
  actor B as Buyer
  participant SC as Shopify checkout
  participant TY as Thank-you block
  participant APP as AR2P Checkout (API GW/Lambda)
  participant PEY as Pey API
  participant BK as Bank app
  B->>SC: Pays with manual method "Pagar con CoDi (pey)"
  SC-->>APP: webhook orders/create (gateway name matches)
  APP->>APP: Charge CREATED (idempotent on shop+order)
  alt phone on order is valid 10 digits
    APP->>PEY: POST /codi/pn {amount, phoneNumber, concept, numRef, expiration, metadata}
    PEY-->>APP: 200 {transactionId, codiId}
    APP->>APP: Charge REQUESTED + schedule expiry check
  else phone missing/invalid
    TY->>APP: POST /ext/charges {orderId, phone} (session token)
    APP->>PEY: POST /codi/pn ...
  end
  TY->>APP: GET /ext/charges?orderId (poll 2s)
  PEY->>BK: CoDi push "Solicitud de pago"
  B->>BK: Approve (Pagar)
  PEY-->>APP: webhook codi.pn.payment_received
  APP->>APP: verify signature, dedupe, match transactionId
  APP->>SC: orderMarkAsPaid(order)
  APP->>APP: Charge PAID → SETTLED
  TY-->>B: "Pagado"
```

Step by step (merchant setup, order re-read, phone priority, notes and tags):
[features/codi-checkout-payment.md](features/codi-checkout-payment.md).

### 4.2 Agent path (UCP + draft orders, P0)

The AR2P MCP server calls this app's per-shop UCP endpoint. `create_checkout` → `draftOrderCreate` with "due on receipt"
(RECEIPT) payment terms; `complete` → verify the mandate JWS, amount (Shopify's draft total) and merchant → the
shop's Pey client guards (live cap, allowed phone, key present; a refusal places no order) → `draftOrderComplete` → a payment-pending order → `Charge` for that order → `POST /codi/pn` → `complete_in_progress`
with the `dev.ar2p.codi_approval` await-approval action. Pey's payment then settles the order through the existing
`orderMarkAsPaid` path (§4.1), and the checkout shows `completed` with `order`
([ADR 009](adr/009-agent-orders-complete-with-receipt-terms.md)). Details and the draft-order mutations:
[reference/shopify.md §5](reference/shopify.md#5-draft-orders-agent-path). Feature doc:
[features/ucp-business-endpoint.md](features/ucp-business-endpoint.md) (PR #8).

**Tier 0 (S21, [ADR 014](adr/014-open-tier-for-any-ucp-agent.md)).** On a shop with `agentOpenEnabled`, any other
agent (or none) uses the same routes. `ucp/api.py` first logs `ucp.tier0.request`, verifies a claimed `UCP-Agent`
profile (`ucp/agent_profile.py`: SSRF-safe fetch, per-instance cache) and counts it against the per-(profile, IP) and,
on create, per-IP limits. A checkout keeps the tier that created it. `complete` skips the JWS, checks the cap (`TIER0_MAX_CENTAVOS`), then counts the attempt
per checkout, per phone and per shop **before** the guards, the order and the push (`ucp/limits.py`, table
`RateLimits`). Any counter store error refuses. Everything downstream (self-test gate, guards, lease, Charge FSM,
ADR 005) is unchanged.

```mermaid
sequenceDiagram
  participant A as Any UCP agent
  participant U as UcpApi (tier 0)
  participant L as RateLimits
  participant S as Shopify
  participant P as Pey
  A->>U: POST checkout-sessions (UCP-Agent optional)
  U->>U: verify claimed profile (cached)
  U->>L: ADD profile/h, IP creates/10 min
  U->>S: draftOrderCreate
  A->>U: POST …/complete (codi_phone, no mandate)
  U->>U: total ≤ cap
  U->>L: ADD checkout, phone/10 min, phone/day, shop/h
  U->>S: draftOrderComplete
  U->>P: POST /codi/pn (shop's own key)
  U-->>A: complete_in_progress + Action + info "aprueba en tu banco"
```

### 4.3 Compliance webhooks (GDPR)

`customers/data_request`, `customers/redact` and `shop/redact` are queued by the intake with ids only, then the worker
runs `gdpr.handle` ([features/gdpr-webhooks.md](features/gdpr-webhooks.md),
[ADR 012](adr/012-compliance-jobs-drop-unreadable-and-alarm.md)):

- `shop/redact` deletes the shop's `Shops` row (last, and only if not `ACTIVE`), its `Charges` items (charges and
  order heads, a filtered Scan) and its `Checkouts` (GSI `byShop`).
- `customers/redact` removes `phoneEnc`/`phoneMasked` from the listed orders' charges (GSI `byOrder`) and
  `phoneLast4`/`orderUrl` from their checkouts; ids, amounts and states stay.
- `customers/data_request` changes nothing: an error log with ids and the `GdprNeedsHuman` metric; the operator
  compiles it ([runbook §8](reference/runbook.md#8-compliance-requests-gdpr)).
- Unreadable payloads and a `shop/redact` of a reinstalled shop: `GdprNeedsHuman`, no retry. DynamoDB errors retry.
- Worker DynamoDB grants for this: Charges `Scan` + `DeleteItem`, Shops `DeleteItem`, Checkouts `Query` +
  `UpdateItem` + `DeleteItem` (`test_worker_dynamodb_actions_per_table_are_least_privilege`).

## 5. Charge state machine

Shared by both paths. One **Charge** = one Pey payment request (`/codi/pn` or `/codi/qr`). An order or UCP checkout
can have several Charges over time (resends), but **at most one `REQUESTED` at a time**, and at most one marks the
order paid. Code: `app/ar2p_checkout/charges/` (PR #3).

```mermaid
stateDiagram-v2
  [*] --> CREATED: order/checkout needs CoDi
  CREATED --> REQUESTED: POST /codi/pn 200 (store transactionId, codiId)
  CREATED --> FAILED: Pey 4xx (INVALID_STATE, INVALID_PARAMETER…)
  CREATED --> CREATED: Pey clean 429/503 (retry w/ backoff, max 3)
  CREATED --> NEEDS_ATTENTION: PUSH_UNCERTAIN (unknown outcome or push lease ran out)
  REQUESTED --> PAID: webhook codi.pn.payment_received OR poll status=PAID
  REQUESTED --> EXPIRED: expires_at + 30s and poll status=PENDING
  EXPIRED --> PAID: late webhook/poll PAID (money arrived; still honor)
  REQUESTED --> SUPERSEDED: merchant/buyer resend (new Charge created)
  SUPERSEDED --> PAID: payment on a superseded charge still counts
  PAID --> SETTLED: orderMarkAsPaid / draftOrderComplete OK
  PAID --> NEEDS_ATTENTION: order already paid/cancelled → duplicate payment
  REQUESTED --> NEEDS_ATTENTION: amount mismatch
  EXPIRED --> NEEDS_ATTENTION: amount mismatch
  SUPERSEDED --> NEEDS_ATTENTION: amount mismatch
  CREATED --> NEEDS_ATTENTION: payment for an unconfirmed push
  FAILED --> NEEDS_ATTENTION: payment for an unconfirmed push
  SETTLED --> [*]
  NEEDS_ATTENTION --> REFUNDED_MANUAL: merchant returns via bank app, records refund
  REFUNDED_MANUAL --> [*]
```

The last six edges into `NEEDS_ATTENTION` and `SUPERSEDED → PAID` come from the §5 rules and PR #3; the planning
diagram didn't draw them. `FAILED` is not terminal ([ADR 005](adr/005-uncertain-push-needs-attention.md)).

Rules:

- **Idempotency.** Every transition is a DynamoDB conditional update on `state` and `version`. A replayed event
  writes nothing. Webhooks are deduped first, by `webhook-id` (Pey) or `X-Shopify-Webhook-Id` (Shopify), in
  `Events` with a 7-day TTL ([ADR 004](adr/004-shopify-webhook-dedupe-with-lease.md)).
- **Pey has no failure, decline or expiry event** for pushes. Only `codi.pn.payment_received` exists, so the timer and
  the poll are mandatory.
  - The expiry check runs at `expires_at + 30 s` (`expiration` defaults to 360 s).
  - A sweeper runs every 5 min for `REQUESTED` charges past due, as a backstop.
- **Live poll.** While the Thank-you block or widget is open, the status endpoint may call `GET /transaction/{id}` at
  most once per 5 s per charge.
- **Uncertain push.** Only a clean 429/503 is retried; a timeout or other 5xx is `PUSH_UNCERTAIN` →
  `NEEDS_ATTENTION`, never resent ([ADR 005](adr/005-uncertain-push-needs-attention.md)).
- **Push intent.** Before calling `POST /codi/pn`, the worker writes a push-intent lease (`pushAttempt`,
  `pushLeaseUntil`) on the charge. A redelivery that finds a lease still running retries later; one that finds it
  expired (the worker died mid-push) applies `PUSH_UNCERTAIN` and never pushes again
  ([ADR 008](adr/008-push-intent-lease.md)).
- **Order-level guard.** Before marking paid, re-read the Shopify order or draft. Already paid or cancelled →
  `NEEDS_ATTENTION`. Never call `orderMarkAsPaid` twice.
- **Amount check.** The webhook `amount` must equal the charge amount. On a mismatch → `NEEDS_ATTENTION`, never paid.
- **Resend.** Only from `EXPIRED`, or from `REQUESTED` after a 60 s cooldown, which supersedes the old charge. Once
  per charge. A late payment on a superseded charge still counts; if both get paid, the second → `NEEDS_ATTENTION`.
- **UCP checkout status mapping** (rows marked * are PR #3 defaults, not in the planning docs; awaiting the maintainer):

  | Charge state | UCP checkout status |
  |--------------|---------------------|
  | none | `ready_for_complete` |
  | `CREATED`*, `PAID`*, `SUPERSEDED`*, `NEEDS_ATTENTION`* | `complete_in_progress` (money may have moved; never invite a second payment) |
  | `REQUESTED` | `complete_in_progress` + action |
  | `EXPIRED` | `incomplete` + recoverable message `codi_request_expired`; complete again to resend |
  | `SETTLED` | `completed` + `order` |
  | `FAILED` | `incomplete` + message |
  | `REFUNDED_MANUAL`* | `canceled` |
  | checkout TTL passed | `canceled` |

Full API and idempotency details: [features/charge-state-machine.md](features/charge-state-machine.md).

## 6. Money, phone, references

- **Money.** Shopify gives decimal strings (`totalOutstandingSet.shopMoney.amount`), Pey takes a JSON number in MXN,
  and UCP uses integer minor units. Convert once with `Decimal`:
  `centavos = int((Decimal(s) * 100).quantize(Decimal(1), ROUND_HALF_UP))`. Send Pey `centavos / 100` as a number with
  2 decimals, at the Pey client edge only.
  - Reject any currency other than MXN.
  - Reject amounts ≤ 0 or > 1,000,000 MXN (the Pey max for `/codi/pn`). The Charge model enforces 1..100,000,000
    centavos.
- **Phone.** Normalize to the 10 national digits Pey requires (`^[0-9]{10}$`). Strip spaces and dashes, a leading
  `+52` or `52`, and a legacy `1` after 52. Reject anything else. Log it masked (`55******78`). Store the full phone
  only where needed (KMS-encrypted on the Charge for the agent path; Shopify already holds it for the checkout path).
- **numRef** (Pey, 1–7 digits, **always send it**: banks have rejected charges without it). A per-shop atomic counter
  (`Shops.numRefSeq`, mod 10^7, skipping 0), stored on the Charge and the order metafield `ar2p_checkout.numref`.
  Never derived from the order name.
- **concept.** ASCII letters, digits and spaces, ≤ 40 chars: `"{ShopShortName} Pedido {order.name without #}"` or
  `"{ShopShortName} Compra agente"`. Never reconcile by concept; use `transactionId` and `metadata`.
- **metadata** sent to Pey: `{chargeId, shop, ref}`. Scalars only, no PII.

## 7. Data model (DynamoDB, on demand)

All five tables exist in CDK (four as of PR #4, `RateLimits` from S21) (`Events` since PR #1). Prod: PITR on and `RETAIN`. Dev: PITR off and
`DESTROY`. Every key attribute is a string (PR #3 stores ISO-8601 UTC strings).

| Table | PK | Key attributes | GSIs |
|-------|----|----------------|------|
| `Shops` | `shop` (myshopify domain) | `shopKey` (random 22-char, used in the Pey webhook path), `status` (`ACTIVE`/`UNINSTALLED`), `accessToken`† + `refreshToken`† + `tokenExpiresAt` + `refreshTokenExpiresAt` (1 h / 90 d expiring offline tokens), `scopes`, `installedAt` / `uninstalledAt` (epoch s; guard against a late uninstall, PR #6), `peyApiKey`†, `peyWebhookSecret`†, `peyKeyLast4`, `peyKeyVerified` (bool; true only after a live `GET /transaction/api-key`, in prod or on dev with `peyLive` (ADR 010)), `peyConfiguredAt` (ISO), `manualMethodName` (default `Pagar con CoDi (pey)`), `autoSend` (bool), `expirationSec` (≥ 360), `agentSalesEnabled`, `agentOpenEnabled` + `agentOpenChangedAt` (tier 0, app home step 5, S21), `agentShippingFlat` (flat MXN shipping on agent orders, PR #8), `numRefSeq`, the $0.01 self-test (US-05, never the phone): `selfTestId` (`selftest_<hex>`, the Pey `metadata.chargeId`), `selfTestStatus` (`PENDING`/`PASSED`/`FAILED`/`EXPIRED`), `selfTestTxnId`, `selfTestError`, `selfTestStartedAt` / `selfTestDeadline` / `selfTestPassedAt` (epoch s; `selfTestPassedAt` opens real amounts in prod; saving a new key removes every `selfTest*` but the daily count), `selfTestSecondsToPaid`, `selfTestDay` (Mexico City date) + `selfTestStarts` (≤ 5 a day), `onboardingStep`, `createdAt`, `clientId` | `byShopKey` (`shopKey`) |
| `Charges` | `chargeId` (ULID) | `shop`, `source` (`CHECKOUT`/`AGENT`), `orderId` / `draftOrderId` / `checkoutId`, `orderKey` (`{shop}#{orderId}`), `orderName`, `amountCentavos`, `currency`, `phoneMasked`, `phoneEnc`†, `kind` (`PN`/`QR`), `numRef`, `concept`, `peyTransactionId`, `codiId`, `qrId`, `state`, `version`, `requestedAt`, `expiresAt`, `paidAt`, `settledAt`, `lastPolledAt`, `attempt`, `pushAttempt`, `pushLeaseUntil` (push-intent lease, ADR 008), `supersededBy`, `error` | `byOrder` (`orderKey`, `createdAt`), `byTxn` (`peyTransactionId`), `byStateDue` (`state`, `expiresAt`) sparse |
| `Charges`, order record | `order#{shop}#{orderId}` | `headChargeId` (the one charge that may be `REQUESTED`), `settledBy` (the charge that marked the order paid), `settleLeaseUntil` (epoch seconds, number), `markAttemptedBy`. No `state`, so it stays out of `byStateDue`. Makes create, resend and settle atomic per order (PR #3). | — |
| `Checkouts` | `checkoutId` (ULID) | `shop`, `draftOrderId`, `snapshot` (JSON: the line items and totals Shopify last calculated), `ready` (a shipping address is on the draft), `ships` (a line's `requiresShipping`; absent on older rows = true; no address needed when false), `createdAt`, `expiresAt`, `ttl` (epoch seconds = `expiresAt` + 7 d, PR #4), `updateLeaseUntil`; once completing: `jti` (the authorization behind the current request), `completeLeaseUntil`, `orderId`, `orderName`, `orderUrl`, `phoneLast4`; `tier` (`platform`/`open`, the tier that created it; absent = platform; the other tier gets 404, S21). No address, email or full phone is stored (PR #8) | `byShop` |
| `RateLimits` | `key` (`{limit}#{HMAC(subject)}#{window}`; limits `phone10m`, `phoneday`, `shophour`, `checkout` (one window), `ipcreate`, `profile`; open payers: `openphoneday`, `openshopday`) | `n` (count, atomic `ADD` with `n < limit`), `expiresAt` (TTL, epoch s). The subject (phone, IP, profile URL, shop, checkout id) is HMAC-ed with a key derived from the app's client secret: no raw phone or IP. The UCP Lambda writes it (`UpdateItem`), and the worker too when `openPayers` is on (ADR 015). S21 | — |
| `Events` | `eventKey` (`pey#{webhook-id}` / `shopify#{X-Shopify-Webhook-Id}`) | `state` (`PENDING`/`DONE`), `leaseUntil`, `receivedAt`, `ttl` (7 d) | — |

† = KMS-encrypted attribute: DynamoDB Binary holding a direct `kms:Encrypt` ciphertext under the stage CMK, with encryption context `{shop, attr}` (`attr` = the attribute name), so a blob copied to another shop or attribute won't decrypt. The key policy grants each Lambda role only the attributes it uses.

## 8. Environments and deployment

| Stage | Purpose | Pey | Shopify |
|-------|---------|-----|---------|
| `local` | unit + contract tests, Pey simulator | mock only | none |
| `dev` | deployed stack, dev store, simulated webhooks | mock by default; live only by explicit opt-in (`-c peyLive=true -c codiTestPhone=…`, [ADR 010](adr/010-live-pey-outside-prod-by-opt-in.md)), always ≤ 0.01 MXN to `CODI_TEST_PHONE`, or to any buyer's phone with `-c openPayers=true` and rate limits ([ADR 015](adr/015-open-payers-on-the-demo-stack.md)) | dev store |
| `prod` | demo, judges, pilots | live | demo store + pilot stores |

- One AWS account, region `us-east-2` (Q-REGION, decided Dec 1), CLI profile `ar2p`.
- AWS budget of $20/month, `ar2p-monthly`, created by the prod stack only (PR #4), notifying the alerts topic.
- No reserved concurrency on the webhook Lambdas: the account's whole quota is 10 (open-questions C14). Restore
  after the quota is raised.
- **Shopify IP allowlist.** Required for custom-distribution installs on stores outside the maintainer's organization (since
  Nov 20, 2026). Lambda egress is dynamic, so allow AWS's ASNs (AS16509, AS14618) and the deployment's countries.
- CI (GitHub Actions): lint, type checks, unit and contract tests, `cdk synth`, gitleaks. Deploys are manual,
  by the maintainer, with the maintainer's go for prod, via `scripts/deploy_clean.sh` (clean `origin/main` worktrees of both repos; stack
  tagged `commit` / `ar2pCommit`).

## 9. Observability

- Lambda Powertools for structured JSON logs, metrics and tracing. Correlation id: `chargeId`. Log retention 14 days; prod log groups survive a stack delete (`RETAIN`), dev ones go with the stack.
  Rules: `.claude/rules/logging.md`.
- Alerts SNS topic `ar2p-checkout-{stage}-alerts` (PR #4), no subscription in code; the maintainer subscribes after deploy.
- Alarms:

  | Alarm | Status |
  |-------|--------|
  | Jobs DLQ depth > 0 → alerts | PR #1 (action added in PR #4) |
  | `ChargeNeedsAttention` Sum over 5 min > 0 → alerts | PR #4 |
  | Worker errors > 0 in 5 min | PR #7 |
  | `SweepFailures` (worker) > 0 in 15 min | PR #7 |
  | `GdprNeedsHuman` (worker) > 0 in 5 min: a data request to compile, or a compliance job not applied | S6 PR |
  | UCP API errors > 0 in 5 min | UCP PR |
  | `Tier0PushSpike`: `Tier0Pushes` (service `worker`) Sum over 1 h > 20, stage-wide | PR #42 (S21) |
  | `UcpApiTier0Refused`: `ucp.tier0.refused` log events > 50 in 5 min (metric filter) | PR #42 (S21) |
  | `UcpApiTier0LimitUnavailable`: `ucp.tier0.limit_unavailable` ≥ 1 in 5 min (tier 0 is refusing everything) | PR #42 (S21) |
  | `ShopifyWebhooks`, `PeyWebhooks`, `ExtApi`, `AppHome` errors > 0 in 5 min | ops-guards PR |
  | `webhook.signature_invalid` log events > 5 in 5 min, per webhook Lambda (metric filter, `AR2PCheckout/{stage}`) | ops-guards PR |
  | `webhook.enqueue_failed` > 0 in 5 min, per webhook Lambda (caught and answered 500, so Lambda errors miss it) | ops-guards PR |
  | Charges stuck in `PAID` (not `SETTLED`) > 2 min | the sweeper settles them (PR #7), but **no alarm yet** (Q-STUCK-PAID-ALARM) |

- **`ChargeNeedsAttention` contract** (the worker must emit exactly this): Powertools metric, unit Count, value 1
  per transition into `NEEDS_ATTENTION`, namespace `AR2PCheckout/{stage}`, dimension `service=worker`, pinned in
  code (`Metrics(service="worker")`) because the UCP Lambda also sends pushes through `worker.deps()` and flushes
  with `@worker.metrics.log_metrics`. It counts transitions, not a live stock of stuck charges.
- Throttling: stage default 50 rps / burst 100; route settings give `POST /shopify/webhooks` and
  `POST /pey/webhooks/{shopKey}` a higher 100 / 200, and `POST /s/{shopKey}/ucp/v1/checkout-sessions` 5 / 10 (each
  call creates a Shopify draft order).
- Metrics `SecondsToPaid` = `paidAt − requestedAt` and `SecondsToSettled`; `paid_via` (webhook / poll).
