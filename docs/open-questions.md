# Open questions

Technical unknowns for the app. Each has an owner, how we answer it, and the **default** we build toward until it's
answered, so nothing blocks. "J" = the maintainer, "A" = coding agent. IDs match the planning pack's `OPEN_QUESTIONS.md`
(ported Dec 1, 2026); Pey-only and mandate questions live in the `ar2p` repo. When a question is answered, move it to
**Answered** with the date and the decision, and update the doc that described the default.

## Shopify

| ID | Question | How we answer | Default |
|----|----------|---------------|---------|
| Q-SHOP-MANUAL | Can the app create or verify a manual payment method by API? Do dev stores accept test orders with a manual method, and is `paymentGatewayNames` exactly our method name? | Spike S3: one test order on the dev store (the method exists there since Dec 2; no order recorded yet, [S02-S04-steps.md](spikes/S02-S04-steps.md)) | The merchant adds it by hand; onboarding detects it from the first order |
| Q-SHOP-MULTIAPP-HMAC | One app instance per pilot means one client secret per app, but a delivery doesn't say which app sent it. Per-app route (`/shopify/webhooks/{clientId}`) or try each secret? | A, when the first pilot app exists | One secret, one route (PR #1). Leaning per-app route: trying N secrets weakens the 401 signal |
| Q-UNINSTALL-SKEW | Uninstall + reinstall inside 60 s: the late `app/uninstalled` (its `X-Shopify-Triggered-At` within the 60 s skew of the new `installedAt`) would wipe the new tokens. Real risk? | S02 live steps | 60 s tolerance; the merchant reopening the app re-exchanges, but the Pey key would need re-entering |
| Q-CLIENT-ID-CONFIG | The client id comes from CDK context `shopifyClientId`. With one app instance per pilot (Q-SHOP-MULTIAPP-HMAC) it must become a map keyed by `Shops.clientId`. | A, when the first pilot app exists | One app, one context value |
| Q-PUBLISHED-AT-FUTURE | We treat a product as on the Online Store by `Product.publishedAt` (PR #14; `onlineStoreUrl` is null on password-protected stores). Can a publication scheduled for the future set `publishedAt` before the product is visible? | Schedule a publication on the dev store and query it | The search filter `published_status:online_store_channel` still applies; low impact |
| Q-EXT-2026-10-DOCS | Checkout UI extensions: `@shopify/ui-extensions` has a `2026.10.x` release and we pin `api_version = "2026-10"`, but the docs index and validator only reach 2026-07. Anything in 2026-10 that breaks the block? | `shopify app build` with the CLI, then a test order on the dev store | Code uses only `s-banner`, `s-stack`, `s-text`, `orderConfirmation`, `sessionToken`, all in 2026-07 (validated) |
| Q-EXT-ENUM | Anyone can get a checkout session token for a shop without logging in, then step through numeric order GIDs on `GET /ext/charges` to read other orders' CoDi state and amount (no PII). Acceptable? | The maintainer | Accepted for the demo; later, bind to the token's checkout (or require the order's confirmation number as well) |
| Q-EXCHANGE-429 | `shopifyapp` sleeps `Retry-After` on a 429 inside the request; a long value hits the 10 s Lambda timeout. | Observe after deploy | Accept; the merchant reloads |
| Q-SHOP-WEBHOOK-VERSIONING | shopify.dev's webhook pages aren't versioned, so headers and HMAC were checked on the current page, not a 2026-10 snapshot. `shopifyapp` 1.1.0 also accepts unprefixed `shopify-hmac-sha256` / `shopify-shop-domain` headers the docs don't mention. | Re-check in S2 with a real delivery | Lowercase headers, `verify_webhook_req`, dedupe on `X-Shopify-Webhook-Id` |
| Q-SHOP-MARKPAID-PERM | Does `write_orders` give the app the `mark_orders_as_paid` permission `orderMarkAsPaid` needs? | Spike S3 | Assume yes. The $0.01 self-test (US-05) proves only the Pey side (no order is marked paid), so a missing permission shows on the first real order (`NEEDS_ATTENTION`) |
| Q-PCD | Is protected customer data Level 2 (phone, name) approval needed for a custom-distribution app, and how long does it take? | Dev Dashboard | Request it Dec 3; read the phone from the order |
| Q-ALLOWLIST | Exact IP allowlist settings for Lambda egress on installs outside the org | Dev Dashboard docs + a pilot install | Allow AWS ASNs; fall back to the demo store only |
| Q-TOML-KEYS | Exact `shopify.app.toml` keys for CLI 5.x (e.g. `compliance_topics`) | `shopify app config validate` in S2 | The TOML in [reference/shopify.md §2](reference/shopify.md#2-app-configuration) |
| Q-QR-COMPONENT | Is there a QR component in checkout UI components 2026-10? | Read the component list when the extension starts | Render a PNG with `Image` |
| Q-CDN-URLS | Current App Bridge and Polaris web components CDN URLs | shopify.dev before hard-coding | — |
| Q-META | Does Shopify-powered direct checkout in third-party AI assistants offer manual payment methods? | Test S16 (≤ 1 h, the maintainer) | Assume no; future work only |
| Q-GDPR-DELIVERY | `customers/data_request`: the planning doc says "email the merchant the data we hold". The app has no email path. Show it in the admin instead? | J | No automatic delivery (S6 PR): `gdpr.data_request` error log + `GdprNeedsHuman` alarm; the operator compiles and hands it to the merchant ([runbook §8](reference/runbook.md#8-compliance-requests-gdpr)). Admin page later |
| Q-GDPR-REINSTALL | Does Shopify still send `shop/redact` if the merchant reinstalls within 48 h of uninstalling? Not stated on "Privacy law compliance" | Reinstall on the dev store inside 48 h and watch the deliveries | A `shop/redact` for an `ACTIVE` shop deletes nothing and alarms (`gdpr.shop_redact_skipped`) |
| Q-GDPR-RETENTION | Shopify: don't complete a redaction "if you're legally required to retain data". Must charge records (amounts, Pey transaction ids) outlive `shop/redact` for Mexican tax or AML rules? | J (legal) | Delete everything on `shop/redact`; the merchant keeps its own records in Shopify and Pey |
| Q-GDPR-QUEUE | Queued `orders/create` jobs carry the raw order (buyer PII) in SQS and the DLQ (14 days) until they expire; a redact doesn't reach them | J | Left to expire; the runbook's DLQ steps never print bodies |
| Q-UCP-AGENT-AUTH | `UCP-Agent` is only a claim. Verify UCP HTTP Message Signatures (`Signature` / `Signature-Input`, keys from the platform profile) on agent routes? | J | Allowlist by profile string. Drafts don't reserve stock. Money still needs the ES256 authorization. Stage throttling (PR #8) |
| Q-S21-SHOPIFY-HANDLER | Can an app add its UCP payment handler to the shop's Shopify-managed UCP profile (`/.well-known/ucp`, `/api/ucp/mcp`)? shopify.dev documents none (S21) | J (Shopify) | No: discovery goes through agents.md only (ADR 014) |
| Q-S21-PEY-SPAM | Does pey (or Banxico's CoDi rules) restrict unsolicited request-to-pay pushes, or have a per-phone policy? | J (pey) | Our limits: 3 per 10 min and 10 per day per phone across shops, behind the merchant opt-in |
| Q-S21-PROFILE-SIGNATURES | Tier 0 verifies a claimed profile's fetch and shape, not RFC 9421 request signatures, so a profile is still a claim (anyone can name someone else's URL) | J | Profile = rate-limit key only, never trust; signatures if a "verified" tier is ever added (ADR 014) |
| Q-S21-PROFILE-SCHEMA | Profile validation is structural (`ucp.version` date, `services`, `payment_handlers`, `keys[]`), not the full `profile.json#platform_schema` (jsonschema isn't a runtime dependency); `version_unsupported` is never returned | A | Structural check; add the vendored schema if an agent sends a broken profile that passes |
| Q-S21-PROFILE-CACHE | The profile cache (5 min good, 60 s bad) is per Lambda instance, so a cold instance refetches; an agent varying the URL makes a fetch per request (bounded by the stage throttle and 4 fetch threads) | A | Per instance; move to DynamoDB if fetch volume shows up in logs |
| Q-S21-ANONYMOUS | UCP says platforms MUST send a profile, but doesn't say a business must refuse a request without one | J | Accept anonymous agents as tier 0 (ADR 014); refuse only a header that has no `profile` member |
| Q-S21-LIMITS | Are 3/10 min and 10/day per phone, 30/h per shop, 20 creates/10 min per IP and 60/h per (profile, IP) right for a live store? Counters are fixed windows (up to 2x across a boundary) | J (after the live test) | These numbers; tune by constants in `ucp/limits.py` |
| Q-S21-PEPPER | Counter keys use an HMAC key derived from the Shopify client secret; rotating the secret resets every counter (≤ 1 day of history) | J | Accept the reset; a dedicated secret if rotations become frequent |
| Q-S21-AGENT-POST | Can outside agents POST JSON to an arbitrary REST endpoint, or only call the store's MCP? | J (live test) | REST plus copy-paste JSON in agents.md. The UCP MCP binding is optional task T10 |
| Q-S21-IDEMPOTENCY-KEY | The UCP REST table marks `Idempotency-Key` "Required" while its prose says "SHOULD support idempotency"; we ignore the header | J | Ignored: `complete` is idempotent by checkout state (AC8) |
| Q-UCP-ABANDONED | An agent order whose request expired and was never resent stays payment-pending with stock committed. Cancel it with `orderCancel` after the final expiry? When? | J | Left pending; the merchant cancels by hand |
| Q-UCP-FAILED | After a Pey 4xx (FAILED), the agent path can't send a new request for the same order (`check_resend` forbids FAILED) | J | `payment_failed` **unrecoverable** (the protocol table says recoverable for `INVALID_PARAMETER`) |
| Q-UCP-FULFILLMENT | We read the address from `fulfillment.methods[type=shipping].destinations[0]` but neither advertise nor echo `dev.ucp.shopping.fulfillment`. Shipping is a flat `fulfillment` total | J | Accept the input; no fulfillment object in responses |
| Q-UCP-NO-SHIPPING | When a checkout's cart stops needing shipping on `PUT`, can `draftOrderUpdate` remove the draft's shipping line (`shippingLine: null`)? The 2026-10 docs don't say; omitting the field keeps the old line. Also: docs say `InventoryItem` needs `read_inventory` **or** `read_products`, while the validator lists both for the variants query | J (one dev-store run) | Send a $0.00 "Envío" line on update; create omits it. Rely on `read_products` (if a live store denies the field, every checkout fails: add `read_inventory`) |
| Q-UCP-IDEMPOTENCY | UCP REST requires `Idempotency-Key` / `Request-Id`. We don't store keys, so a retried **create** makes a second draft. No money moves; `complete` is idempotent by design | J | Not enforced |
| Q-UCP-REGION | `MailingAddressInput.province` (a name) is deprecated; `provinceCode` wants Shopify's zone code. Map Mexican state names to codes? | J | Code-shaped → `provinceCode`, otherwise `province` |
| Q-UCP-CATALOG-SCHEMAS | `common/types/price_range.json` 404s on ucp.dev, so catalog responses can't be fully schema-validated offline | Recheck ucp.dev | Shape per the catalog search spec page |
| Q-UCP-LATE-BOTH | A resend after expiry can leave both requests payable (pre-existing FSM rule). The second payment → NEEDS_ATTENTION and a manual refund. Look up the old transaction before resending? | J | No lookup |
| Q-AGENTS-MD-B | Would Shopify grant `write_themes` + the theme-files exemption for writing one `templates/agents.md.liquid`, and what does App Store review require of apps that edit theme code? Is there (or will there be) an app hook into `agents.md`? | The maintainer asks Shopify (draft in `docs/drafts/`, not sent by us) | Merchant pastes the file ([ADR 013](adr/013-agents-md-delivery.md)) |
| Q-AGENTS-MD-CACHE | How long does Shopify cache `/agents.md` after the merchant saves the template, and does a password-protected storefront always redirect it to `/password`? Also: the Liquid validator warns "Unknown object 'agents'" (its schema predates the object) | Save the template on the dev store and press *Verificar* | *Verificar* says "espera un minuto"; a final URL `/password` is read as password-protected |

## Pey (as it affects the app)

| ID | Question | How we answer | Default |
|----|----------|---------------|---------|
| Q-PEY-PENDING | Do PENDING pushes appear in `GET /transaction/api-key`, and does `metadata` round-trip there? Needed for lookup-before-retry. | Live L4 | No automatic retry after a timeout ([ADR 005](adr/005-uncertain-push-needs-attention.md)); "Revisa tu app bancaria" + manual resend |
| Q-PEY-KEY-FORMAT | Pey documents the API key only as an opaque bearer token (`spec/pey-openapi.json` `securitySchemes`). Is there a fixed prefix or length to validate? | Pey docs / support | 8–512 printable ASCII, no whitespace; no prefix check |
| Q-PEY-NOT-CONFIGURED-RESEND | A charge `FAILED` with `pey_not_configured` (order placed before the key was saved) has no way back: `FAILED` is terminal and there's no resend yet | J, with the admin resend (US-06) | Stays `FAILED`; the merchant charges that order by hand |
| Q-PEY-DATEPAID-UNIT | `Transaction.datePaid` / `dateCreated` are integers with no documented unit (s or ms). The self-test's seconds-to-paid wants Pey's own timing | A live $0.01 run: compare with the clock | The self-test measures with our clock (start → the poll that sees `PAID`; up to 3 s late) |
| Q-SELFTEST-WEBHOOK | Should a self-test payment's Pey webhook also prove the webhook secret works (step 2)? Today it's answered 200 and ignored; only polling passes the test | J | Polling only (decided); a webhook-secret check could be a later step |
| Q-PEY-KEY-ROTATION | A merchant saves a new Pey key while charges are still `REQUESTED` under the old one. Polling and the webhook use the stored key/secret: does `GET /transaction/{id}` find a transaction created with another key of the same account, and does the old webhook secret still verify late deliveries? | Try it with two keys on one account during a live run | Don't rotate the key while charges are pending (the onboarding copy should say so). |
| Q-PEY-RETRY | Pey webhook retry policy and ordering | Pey support + live runs | At-least-once, unordered, possibly never; the poll covers it |
| Q-PEY-EXPIRY | What does the payer see when a push isn't approved, and does it expire on Pey's side? | Live L4 | Our own expiry plus poll |
| Q-PEY-WHID | Does a Pey redelivery reuse the same `webhook-id`? | Pey support + live | Assume yes; amount check and FSM still prevent a double mark-paid |
| Q-LATE-PAID | Agent path: a push paid after its spend reservation was released isn't counted toward mandate caps | J (with the worker) | Charge → `NEEDS_ATTENTION`; decide whether to re-count it |

## Repo, CI and infra

| ID | Question | How we answer | Default |
|----|----------|---------------|---------|
| Q-AR2P-DEP | `ar2p` is a **private** GitHub repo today (checked Dec 1). How do CI and the Lambda bundler install it: a deploy key / fine-grained token as a CI secret, making `ar2p` public first, or a wheel published elsewhere? | J | [ADR 007](adr/007-ar2p-local-path-dependency.md): an opt-in local path dependency (`make ar2p-link`). CI (Dec 8): checks out `ar2p` `main` with a read-only deploy key (`AR2P_DEPLOY_KEY`), links it the same way, and fails if it is missing, so the payment tests run. Pin a git tag once `ar2p` is public (it must be, before submission) |
| Q-SCHED-DELETE-PERM | Does `ActionAfterCompletion=DELETE` on one-time schedules need `scheduler:DeleteSchedule` on the scheduler role? | First dev deploy | Not granted. If needed, schedules stay behind (harmless; the 1M-per-account cap is far away) |
| Q-STUCK-CREATED | A charge whose `orders/create` job dies in the DLQ before any push (a client guard error, Shopify down; a missing Pey key is `FAILED` now) stays `CREATED`; the sweeper can't see it (no `expiresAt`) | J | DLQ alarm only. Follow-up: a DLQ consumer that applies `PUSH_REJECTED` (no intent) or `PUSH_UNCERTAIN` (intent) |
| Q-STUCK-PAID-ALARM | US-30 wants an alarm for charges in `PAID` > 2 min; the sweeper settles them but doesn't alarm | J | No alarm yet |
| Q-NONMXN-VISIBLE | A CoDi order in another currency, or above 1,000,000 MXN, gets no charge and only an error log. Should the merchant see it in the admin? | J | Error log only |
| Q-TXN-MISMATCH | A signed payment whose `transactionId` differs from the charge's (for example a stray push) is logged at error level and not applied | J | Log only; the operator reconciles |
| Q-PHONE-FAILED | How does a `FAILED (phone_*)` charge get a phone later: a new charge via resend, or a `FAILED → CREATED` edge? | J, with the Thank-you block | Not reachable yet |
| Q-REFRESH-ROTATION | Does Shopify invalidate the previous refresh token when it rotates one? Two Lambdas refreshing at the hour mark would then race | Live check after install | The refreshed pair is written only over the pair that was refreshed; the loser uses the stored newer token (PR #7) |
| Q-UCP-UNLISTED | UCP status for Charge states the planning docs didn't map (`CREATED`, `PAID`, `SUPERSEDED`, `NEEDS_ATTENTION`, `REFUNDED_MANUAL`) | J | PR #3 defaults ([architecture.md §5](architecture.md#5-charge-state-machine)) |
| Q-BUDGET-OWNER | Budget `ar2p-monthly` is account-wide; if the `ar2p` stack also creates it, the second deploy fails. Which stack owns it? | J | This app's prod stack (PR #4) |
| Q-SETTLE-LEASE | The 60 s settle lease: a `mark_paid` slower than that can be retried by a second worker | Measure Shopify latency in S3 | 60 s (`shortcut:` in PR #3) |
| Q-CLIENT-SECRET-KMS | The Shopify client secret uses the default `aws/secretsmanager` key, while the stack rule is "Secrets Manager plus a KMS CMK" | J | Default key (PR #1); moving to the CMK needs a key-policy grant |
| Q-KILL-SWITCH | No global switch stops CoDi pushes for every shop: no flag or env var is checked by the worker or the UCP Lambda. Add one (a stage env var or a `Shops`-wide setting) that refuses new pushes but still settles payments? | J | AWS-level fallbacks only ([runbook §4.2](reference/runbook.md#42-all-shops)): disable the worker's SQS event source, set UcpApi concurrency to 0, or ask merchants to deactivate the method |
| Q-REFUND-RECORD | `REFUND_RECORDED` (`NEEDS_ATTENTION → REFUNDED_MANUAL`) exists in the FSM but no handler or page fires it; the *Requieren atención* page is planned | J, with the admin pages | The charge stays `NEEDS_ATTENTION`; the merchant records the refund in Shopify and notes it on the order ([runbook §5](reference/runbook.md#5-refunds-and-disputes)) |
| Q-AGENT-TOGGLE | `agentSalesEnabled` has no UI writer (wizard step 6 is planned), so turning agent sales on or off is a direct DynamoDB update | J, with wizard step 6 | Operator edits the `Shops` row ([runbook §4.1](reference/runbook.md#41-one-shop)) |
| Q-REGION | `us-east-1` or `mx-central-1`? | A → J | **Decided Dec 1: `us-east-2`.** The AWS project uses the new AWS experience, which fixes one Region per project (us-east-2). All our services are on its free plan; cross-Region features are not. |
| Q-GUARD-PRECHECK | The agent path checks the Pey client's stage guards before `draftOrderComplete` by calling the client's private `_guard_amount` / `_guard_phone` (`payment.guard_refuses`). `ar2p` has no public dry-run check. Add `PeyClient.check_push(centavos, phone)` in `ar2p`? | J | Use the private guards (pinned local `ar2p`, ADR 007). `push_charge` still runs the same guards at push time as the backstop |

## Contradictions to resolve

Places where the planning docs and PR code (or two docs) disagree. Ported as-is, not silently resolved.

| # | Where | Disagreement | Currently documented as |
|---|-------|--------------|-------------------------|
| C1 | Planning `ARCHITECTURE.md` §5 diagram vs PR #3 `fsm.TRANSITIONS` | The diagram has `FAILED → [*]` (terminal) and `CREATED → CREATED` on any 429/5xx. PR #3 makes `FAILED` non-terminal (`→ NEEDS_ATTENTION` on payment), adds `SUPERSEDED → PAID` and amount-mismatch edges, and retries only clean 429/503 | PR #3 ([ADR 005](adr/005-uncertain-push-needs-attention.md)) |
| C2 | Planning `TESTING.md` §2 vs PR #3 | "429/503 → retryable" for errors generally; PR #3 treats any other 5xx and timeouts as outcome-unknown, no retry | PR #3 |
| C3 | Planning `ARCHITECTURE.md` §7.1 vs PR #4 | `Checkouts` lists `expiresAt (TTL)`; PR #4 uses a separate numeric `ttl` = `expiresAt` + 7 d | PR #4 |
| C4 | Planning `ARCHITECTURE.md` §7.1 vs PR #3 README | The order record lists `headChargeId`, `settledBy`, `settleLeaseUntil`; PR #3 also writes `markAttemptedBy` | PR #3 |
| C14 | `.claude/rules/cicd-security.md` ("Reserved concurrency on the webhook Lambda") vs the AWS account | The account's whole Lambda quota is 10, and AWS refuses any reservation that leaves fewer than 10 unreserved, so prod's deploy rolled back with 10 reserved per webhook Lambda | No reservation (readiness review, Dec 8). Restore after the maintainer raises the concurrency quota. Meanwhile a webhook flood can use all 10 executions and starve the worker and UCP API (429/503 to agents); nothing is lost, because SQS, Shopify and Pey retry |
| C5 | Expiry length | `ARCHITECTURE.md` §5: `expiration` defaults to 360 s (Thank-you countdown "Vence en 5:42", Ajustes "≥ 360 s"); `OPEN_QUESTIONS.md` Q-PEY-EXPIRY default: "our own 10-min expiry"; QR uses `expiration` 600 | 360 s for pushes, 600 s for QR; needs the maintainer |
| C6 | PR #1 description vs PR #1 code | The description's flow says "PutItem IF NOT EXISTS; exists → 200; on SQS failure delete the key". The code uses a 30 s `PENDING` lease, returns **503** while another delivery is in flight, and marks `DONE` after the send. The description's IAM list (PutItem/DeleteItem) also omits the `UpdateItem` the code is granted | Code ([ADR 004](adr/004-shopify-webhook-dedupe-with-lease.md)) |
| C7 | Planning `ARCHITECTURE.md` §1 and the old `CLAUDE.md` vs reality | Docs say `ar2p` is a public repo and that this app depends on it pinned to a git tag. `ar2p` is private; PR #7 adds an opt-in local path dependency ([ADR 007](adr/007-ar2p-local-path-dependency.md)). **Dec 15, 2026:** `ar2p` is public (`Stratocaster-Ventures/ar2p`); the local path dependency stays until it ships to PyPI | Q-AR2P-DEP |
| C-PHONE | `features/codi-checkout-payment.md` (before PR #7) vs the M1 brief | The feature doc said "no valid phone → wait for the Thank-you block"; the M1 brief says "→ FAILED, visible, no push" | PR #7: `FAILED` with `phone_missing` / `phone_invalid`; the Thank-you block (US-12) will need a way back (Q-PHONE-FAILED) |
| C8 | Planning `ARCHITECTURE.md` §2 vs `SHOPIFY_APP.md` §6 | §2 calls the UCP profile "per-shop `/.well-known/ucp`-style"; §6 says it is deliberately **not** at `/.well-known/ucp` (Shopify owns that path) | [`reference/shopify.md`](reference/shopify.md) §6 |
| C9 | Planning `ARCHITECTURE.md` §2 vs PR #4 | "5-min sweeper rule" (an EventBridge rule); PR #4 builds it as an EventBridge Scheduler schedule | PR #4 |
| C10 | Planning `TESTING.md` §6 vs `SHOPIFY_APP.md` §2 | TESTING lists scopes `write_orders, mark_orders_as_paid, write_draft_orders, read_products`; the TOML has `read_orders, write_orders, read_products, write_draft_orders, read_shipping`. `mark_orders_as_paid` is a permission, not a TOML scope | The TOML; Q-SHOP-MARKPAID-PERM |
| C11 | Planning `TESTING.md` §6 vs PR #4 | "Alarm on `NEEDS_ATTENTION` > 0" reads as a stock of stuck charges; PR #4's alarm counts transitions into it over 5 min | PR #4 (stock alarm not built) |
| C12 | Planning `CLAUDE.md` §1 vs PR #1 | "Secrets: Secrets Manager plus a KMS CMK"; PR #1 stores the Shopify client secret under the default `aws/secretsmanager` key | Q-CLIENT-SECRET-KMS |
| C13 | PR #4 budget vs `ar2p` | Both stacks may create the account-wide `ar2p-monthly` budget | Q-BUDGET-OWNER |

## Answered

Answered by S21 (Dec 12, 2026):

| ID | Question | Answer |
|----|----------|--------|
| Q-S21-NEGOTIATION | The `ar2p` handler spec said the business SHOULD NOT advertise the handler to a platform that didn't negotiate `dev.ar2p.codi_approval` | Amended in the `ar2p` companion PR: an "open trust level" MAY complete with `codi_phone` alone; the business still returns the Action, SHOULD add an `info` message, and MUST cap the amount and rate-limit per phone. We return `info` `await_bank_approval` (ucp-business-endpoint AC13) |
| Q-UCP-RATE | Protocol §1.7 step 4: a per-phone rate limit (3 per 10 min) | Built for tier 0 (`ucp/limits.py`, AC15): 3/10 min and 10/day per phone across shops. The mandate tier keeps the mandate's own limits |

Planning-pack history: Q-NAME and Q-NS were decided Nov 30; see [ADR 003](adr/003-names-and-namespace.md).

Answered by the code (Dec 1, 2026):

| ID | Question | Answer |
|----|----------|--------|
| Q-UNINSTALLED-WEBHOOKS | Who ignores webhooks for an uninstalled shop? | `app/uninstalled` removes the tokens and Pey secrets (PR #6). The worker ignores `orders/create` for a non-`ACTIVE` shop and sends a paid charge it can no longer settle to `NEEDS_ATTENTION`; Pey webhooks fail verification (no secret, 401); the UCP endpoint answers non-`ACTIVE` shops as unknown (PR #7, #8). Pending charges aren't cancelled locally yet (worker `app/uninstalled` handling is planned). |
| Q-SHOP-MARKPAID-TWICE | What does a second `orderMarkAsPaid` on a paid order return (userError or no-op)? | Moot (Dec 8): the app never sends a second one. `payment.settle` re-reads the order and skips unless `PENDING`/`PARTIALLY_PAID` with the expected outstanding, and the order record's `settledBy` claim allows one call per order (`tests/payment/test_payment.py`, runs-twice tests). Shopify's own answer is still unrecorded (S3 step 5) |
| Q-PEY-KEY-UNVERIFIED | Outside prod the app home couldn't call live Pey, so a dev key was saved unverified. Allow a guarded live check on dev? | Yes, by explicit opt-in (The maintainer, Dec 2): `-c peyLive=true -c codiTestPhone=…`; the 0.01 MXN and phone guards stay ([ADR 010](adr/010-live-pey-outside-prod-by-opt-in.md)). Without it, keys are still saved unverified |

Answered offline by spike S04 (PR #8); the live check is pending ([S04](spikes/S04-draft-orders.md) "Manual steps"):

| ID | Question | Answer |
|----|----------|--------|
| Q-DRAFT | `draftOrderComplete` on 2026-10: exact arguments (payment gateway), and does the order show Paid with the right totals and taxes? | `draftOrderComplete(id)` with "due on receipt" (RECEIPT) payment terms on the draft; the order is payment-pending, and the existing settle marks it paid ([ADR 009](adr/009-agent-orders-complete-with-receipt-terms.md)) |
| Q-SHOP-DRAFT-PENDING | `draftOrderComplete(paymentPending:)` is **deprecated** in 2026-10. What replaces it for "complete unpaid, then mark paid"? Where does a manual method's `paymentGatewayId` come from? | Payment terms on the draft (`DraftOrderInput.paymentTerms`, RECEIPT template read from the shop). No `paymentGatewayId` is needed ([ADR 009](adr/009-agent-orders-complete-with-receipt-terms.md)) |
