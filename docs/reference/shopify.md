# Shopify reference

Everything Shopify-specific: versions, app config, scopes, webhooks, routes, the manual payment method, draft
orders, the extension and admin, and distribution. Ported from the planning pack's `SHOPIFY_APP.md` on Dec 1, 2026.
Facts marked "verified Nov 30" were checked on shopify.dev that day; anything else unverified is in
[open-questions.md](../open-questions.md).

## 1. Pinned versions and packages

| What | Version |
|------|---------|
| Admin GraphQL API | `2026-10` |
| Webhooks `api_version` | `2026-10` |
| Checkout UI extensions | `2026-10` (Preact + Polaris checkout web components) |
| UCP | `2026-08-25` |
| `shopifyapp` (PyPI, MIT, github.com/Shopify/shopify-app-python) | 1.1.0 |

`shopifyapp` gives us request verification, token exchange, token refresh and GraphQL helpers:
`verify_app_home_req`, `verify_checkout_ui_ext_req`, `verify_webhook_req`, `verify_app_proxy_req`,
`exchange_using_token_exchange`, `refresh_token_exchanged_access_token`, `admin_graphql_request`. These are methods
of `ShopifyApp`; the module-level functions behind the two token calls are `token_exchange` and
`refresh_access_token` (checked in the installed 1.1.0 source).

Why this shape (verified Nov 30, 2026):

- **No payments extension.** Payments extensions need an approved Payments Partner, and the program is
  invitation-only. Custom payment extensions exist only for eligible Shopify Plus merchants. So CoDi enters as a
  **manual payment method** plus this app, which sends the CoDi request and marks the order paid with
  `orderMarkAsPaid`, the documented use of that mutation ("orders created with manual payment methods … payments
  received outside the standard checkout").
- **No React Router or Remix template.** The bounty requires Python Lambdas, so we use `shopifyapp` and keep the
  Shopify CLI only for app config (`shopify.app.toml`), extensions and `shopify app deploy`. A minimal `package.json`
  and `shopify.web.toml` make `shopify app dev` work with a Python dev server.
- **Expiring offline tokens.** Required for Admin API calls by public apps created on or after Apr 1, 2026, and by
  **all other apps created on or after Dec 1, 2026**. Request `expiring=1` (the `shopifyapp` default). The access
  token expires after 1 h (`expires_in` 3600) and the refresh token after 90 days. Store `refreshToken`,
  `tokenExpiresAt` and `refreshTokenExpiresAt`; refresh 5 min before expiry (`shop_tokens.access_token`).

## 2. App configuration

`shopify.app.toml` (one file per app instance, because custom distribution is one store per app; see §9). The repo's
root `shopify.app.toml` is the **dev** instance (Dec 2, 2026): Dev Dashboard app "AR2P Checkout", installed on the
dev store `ar2p-demo-mx.myshopify.com`, pointing at the `AR2PCheckoutApp-dev` API. Push changes with
`shopify app deploy --allow-updates` (validate first with `shopify app config validate`). The checkout dev stack must
be deployed with the same id: `cdk deploy -c stage=dev -c shopifyClientId=<client_id>` (prod also needs
`ucp_platform_profile`, `ucp_platform_issuer` and `ucp_platform_jwks`, and refuses to synth without them); the client secret is in
Secrets Manager `/dev/ar2p-checkout/shopify-client-secret`. Lambdas cache it per container, so after rotating it,
force new containers (e.g. `aws lambda update-function-configuration --description ...`). The shape:

```toml
client_id = "<from Dev Dashboard>"
name = "AR2P Checkout"
application_url = "https://{APP_HOST}/app"
embedded = true

[access_scopes]
scopes = "read_orders,write_orders,read_customers,read_products,write_draft_orders,read_shipping,read_legal_policies,read_payment_terms,write_payment_terms"

[auth]
redirect_urls = ["https://{APP_HOST}/auth/callback"]   # unused with managed install; keep valid

[webhooks]
api_version = "2026-10"

  [[webhooks.subscriptions]]
  topics = ["orders/create", "orders/cancelled"]
  uri = "https://{APP_HOST}/shopify/webhooks"

  [[webhooks.subscriptions]]
  topics = ["app/uninstalled"]
  uri = "https://{APP_HOST}/shopify/webhooks"

  [[webhooks.subscriptions]]
  compliance_topics = ["customers/data_request", "customers/redact", "shop/redact"]
  uri = "https://{APP_HOST}/shopify/webhooks"     # same route; HMAC + topic header route it

[app_proxy]                                    # optional P2: status page on the merchant domain
# url = "https://{APP_HOST}/proxy" ; subpath = "codi" ; prefix = "apps"
```

- Check the exact TOML keys with `shopify app config validate` (CLI 5.x).
- `orderMarkAsPaid` also needs the permission `mark_orders_as_paid`. Confirm the app gets it with `write_orders`.
- **Protected customer data:** reading `order.phone`, names and addresses needs protected customer data access
  (Level 2 for phone and address), requested in Dev Dashboard → API access, with the reason "to send the CoDi payment
  request to the buyer's phone". Fine on dev stores; request it for pilot apps (Q-PCD).

### Scopes

| Scope | Why |
|-------|-----|
| `read_orders`, `write_orders` | Re-read the order, `orderMarkAsPaid`, metafields, notes, tags |
| `read_customers` | The worker's phone fallback `customer{defaultPhoneNumber}` when the order, shipping and billing have no phone (pickup or digital orders). Without it Shopify denies the whole order query (found Dec 2, first live `orders/create`) |
| `read_products` | UCP `catalog/search` |
| `write_draft_orders` | Agent path: `draftOrderCreate/Update/Complete/Delete` |
| `read_shipping` | Agent shipping (P1 calculated rates) |
| `read_legal_policies` | UCP checkout `links` to the store's policies (`shop.shopPolicies`, PR #8) |
| `read_payment_terms` | Agent drafts: read the RECEIPT payment terms template (PR #8, [ADR 009](../adr/009-agent-orders-complete-with-receipt-terms.md)); `write_payment_terms` requested up front (Dec 2) so S04 live step 2 can't force a reinstall; drop it if that step shows it's unused |

### Webhook topics

| Topic | Use |
|-------|-----|
| `orders/create` | Start a CoDi charge if the order used our manual method |
| `orders/cancelled` | A `REQUESTED` charge → `SUPERSEDED`, no new request |
| `app/uninstalled` | Delete tokens and Pey secrets, ignore that shop's webhooks (PR #6); cancel pending charges locally (planned) |
| `customers/data_request`, `customers/redact`, `shop/redact` | Mandatory compliance topics ([GDPR webhooks](../features/gdpr-webhooks.md)): `shop/redact` deletes the shop's rows, `customers/redact` strips PII from the listed orders' rows, `customers/data_request` is logged and alarmed for a human (S6 PR). Payload fields per "Privacy law compliance", searched for 2026-10 Dec 8 |

Webhook delivery facts (shopify.dev, verified Nov 30; these pages aren't versioned, see Q-SHOP-WEBHOOK-VERSIONING):

- Signature header `X-Shopify-Hmac-Sha256`: base64 HMAC-SHA256 of the **raw** body, keyed with the client secret.
- `X-Shopify-Webhook-Id` is per delivery (dedupe on it). `X-Shopify-Event-Id` is shared across subscriptions and is
  only for correlation.
- Other headers we read: `X-Shopify-Topic`, `X-Shopify-Shop-Domain`, `X-Shopify-API-Version`,
  `X-Shopify-Triggered-At`.
- Shopify allows 5 s per request and retries 8 times over 4 h.
- Compliance topics must get a 2xx, and a 401 on an invalid HMAC.

## 3. Routes

API Gateway HTTP API. `$default` stage throttled at 50 rps / 100 burst (PR #1); later routes share it.

| Route | Lambda | Auth / verification | Does | Status |
|-------|--------|---------------------|------|--------|
| `GET /app`, `GET /app/*` | `app_home` | `verify_app_home_req` (ID token). Token exchange on first load, storing the expiring offline token | Server-rendered admin pages (§8) | PR #6 (skeleton) |
| `GET /auth/patch-id-token` | `app_home` | — | Token-refresh bounce page required by `shopifyapp` | PR #6 |
| `POST /app/api/pey` | `app_home` | ID token in `Authorization: Bearer` (`shopify.idToken()`), `verify_app_home_req` + the same claim checks as `GET /app`; no bearer → 405 | Save the shop's Pey key and webhook secret (KMS-encrypted), live key check in prod, or on dev with `peyLive` (ADR 010) | in PR (feat/pey-key-setup) |
| `POST /app/api/self-test`, `GET /app/api/self-test` | `app_home` | same (bearer only; no bearer → 405) | Start the $0.01 self-test with the shop's own client / report its status, polling `GET /transaction/{id}` while pending (merchant-onboarding.md, US-05) | in PR #22 |
| `GET /app/api/agents-md` | `app_home` (the `GET /app/{proxy+}` route) | same (bearer only; no bearer or not `GET` → 405) | GET `https://{shop}/agents.md` (5 s, follows redirects) and report `done` / `missing` / `password` / `error` for our `<!-- ar2p:start -->` marker (merchant-onboarding.md section 4, US-07; [ADR 013](../adr/013-agents-md-delivery.md)) | in PR #36 |
| `POST /app/api/*` (others) | `app_home` | same | Resend, reconcile | planned |
| `POST /shopify/webhooks` | `shopify_webhooks` | `verify_webhook_req` (HMAC; 401) + dedupe on `X-Shopify-Webhook-Id` | Enqueue to SQS; 200 within 5 s; unknown topic → 200, ignored | PR #1 |
| `POST /pey/webhooks/{shopKey}` | `pey_webhooks` | Standard Webhooks with that shop's secret + dedupe on `webhook-id` | Enqueue a `PEY_PAID` job | PR #7 |
| `GET /ext/charges`, `POST /ext/charges`, `POST /ext/charges/{id}/resend`, `POST /ext/charges/{id}/qr` | `ext_api` | `verify_checkout_ui_ext_req` (session token; `dest` = shop) + CORS `Access-Control-Allow-Origin: *` | Thank-you block API (§7) | planned |
| `GET /s/{shopKey}/ucp/profile`, `/s/{shopKey}/ucp/v1/...` | `ucp_api` | `UCP-Agent` header required; platform allowlist (P0: only the AR2P platform profile) | UCP business endpoint (§6); no cancel route yet | PR #8 |
| SQS `jobs` | `worker` | — | All side effects and state transitions | PR #7 |
| Scheduler (one-time + 5-min sweeper) | via SQS `jobs` (`EXPIRY_CHECK`, `SWEEP`) | — | Expiry polling | sweeper schedule in PR #4; timers and jobs in PR #7 |

## 4. The manual payment method

There's no Admin API to create a manual payment method (to our knowledge; Q-SHOP-MANUAL), so the merchant does it by
hand in onboarding:

1. Settings → Payments → **Manual payment methods** → *Create custom payment method*.
   - Name: **`Pagar con CoDi (pey)`**. Must match the shop setting `manualMethodName` exactly.
   - Additional details: "Recibirás una solicitud de pago CoDi en tu celular. Autorízala en tu app bancaria."
   - Payment instructions: "Revisa tu app bancaria para autorizar el pago CoDi."
2. Make the phone field **required** at checkout: Settings → Checkout → Customer contact / shipping address phone.
3. In the checkout editor, add the **Thank-you** block ("AR2P Checkout CoDi") at the top of the Thank-you page, and
   the Order status block.

The app detects our orders by `"Pagar con CoDi (pey)"` in `order.paymentGatewayNames`. The order fields the worker
re-reads (GraphQL, because webhook payloads may redact customer data):
`id name phone shippingAddress{phone} billingAddress{phone} customer{defaultPhoneNumber{phoneNumber}} paymentGatewayNames totalOutstandingSet{shopMoney{amount currencyCode}} displayFinancialStatus cancelledAt`
(PR #7; `Customer.phone` is deprecated in 2026-10). The worker gets the Admin token from `shop_tokens.access_token()`,
which refreshes the 1-hour expiring offline token.
Mark paid with `orderMarkAsPaid(input:{id})` only if `displayFinancialStatus` is `PENDING` or `PARTIALLY_PAID`.
Order metafields: `ar2p_checkout.charge_id`, `ar2p_checkout.numref`. Tag on payment: `codi-pagado`.

## 5. Draft orders (agent path)

```
create_checkout  → nodes(ids){... on ProductVariant{availableForSale product{status publishedAt}
                                                    inventoryItem{requiresShipping}}}
                 → draftOrderCreate(input:{lineItems:[{variantId, quantity}], shippingAddress?, email,
                    shippingLine:{title:"Envío", price:<shop.agentShippingFlat>} only if a line ships,
                    tags:["ar2p-agent"],
                    paymentTerms:{RECEIPT template}, presentmentCurrencyCode: MXN})
                    → read totals (subtotal, shipping, taxes, total) → UCP totals (minor units)
update_checkout  → draftOrderUpdate(...)  (nothing ships: shippingLine at $0.00, Q-UCP-NO-SHIPPING)
complete         → mandate auth verify → Pey client guard check (refused: no order) → draftOrderComplete(id)
                   → order payment-pending
                   → Charge(order) → POST /codi/pn → complete_in_progress + Action
on PAID          → existing settle: orderMarkAsPaid → checkout completed {order:{id, label, permalink_url}}
```

- **No stock is held before authorization:** no `reserveInventoryUntil` (PR #8).
- **The `paymentPending` answer (S04, [ADR 009](../adr/009-agent-orders-complete-with-receipt-terms.md)).**
  `draftOrderComplete(paymentPending:)` is deprecated in 2026-10. The replacement is "due on receipt" payment
  terms on the draft (`DraftOrderInput.paymentTerms`, template from `paymentTermsTemplates(paymentTermsType:
  RECEIPT)`, read from the shop). The completed order is payment-pending, and the existing settle marks it paid.
  **Danger:** a draft completed with neither terms nor a payment amount is marked paid immediately, so the app
  refuses to complete any draft whose terms aren't `RECEIPT`. No `paymentGatewayId` is needed. The live check is
  in [S04](../spikes/S04-draft-orders.md).
- **Shipping:** P0 is a flat "agent shipping" price in Ajustes, charged only when a line's
  `InventoryItem.requiresShipping` is true (readable with `read_products` or `read_inventory`; we have
  `read_products`). A variant becomes non-shipping in the admin (product → *This is a physical product* off) or with
  `inventoryItemUpdate(id, input:{requiresShipping:false})` (`write_inventory`, which the app doesn't request). P1: `draftOrderCalculate` → `availableShippingRates`.
- **App Store policy:** creating orders off-checkout with draft orders conflicts with App Store requirement 1.1.2
  (no bypassing checkout). It's acceptable for **custom distribution** pilots. The compliant alternative is the
  handoff path (S17): a cart permalink, then the normal checkout, then the CoDi manual method.

## 6. UCP business endpoint (per shop)

- Base `https://{APP_HOST}/s/{shopKey}/ucp/v1`; profile `https://{APP_HOST}/s/{shopKey}/ucp/profile`. Not at the
  merchant's `/.well-known/ucp`, because Shopify owns that path on the store domain (a documented deviation). P2:
  expose it through the App Proxy at `{shop}/apps/codi/ucp`.
- Subset of the UCP 2026-08-25 REST binding: `POST /catalog/search` (Admin `products(query:)`: ACTIVE, published
  on the Online Store, variants available for sale, MXN minor units, ≤ 10 results; the agent's text is sanitized so
  it can't add Shopify search filters, and the filters are re-checked on the results), `POST /checkout-sessions`,
  `GET|PUT /checkout-sessions/{id}`, `POST /checkout-sessions/{id}/complete` (PR #8).
  `POST /checkout-sessions/{id}/cancel` is not built yet.
- Responses carry `ucp` (`version`, `status`), `id`, `line_items`, `status`, `currency`, `totals`, `links` (required
  per `checkout.json`), `payment_handlers` with `checkout_binding`, `actions` when awaiting approval, and `order` when
  completed. `links` include the store's terms, privacy and refund policy URLs (`shop.shopPolicies`).
- Tests validate responses against the official UCP schemas, fetched by version.

## 7. Thank-you / Order status extension

`extensions/thank-you-codi` (planned). See [features/thank-you-extension.md](../features/thank-you-extension.md)
for targets, auth, server-side limits, UI states and copy.

## 8. Merchant admin (App home, embedded)

Server-rendered HTML from the `app_home` Lambda, with `<meta name="shopify-api-key">`, the App Bridge script
(`https://cdn.shopify.com/shopifycloud/app-bridge.js`, unversioned) and the Polaris web components script
(`https://cdn.shopify.com/shopifycloud/polaris-1.js`, the stable Polaris 1 channel), both checked on shopify.dev
Dec 1, 2026. PR #6 ships the shell page; the *Conecta pey* section (onboarding steps 1–2) is in PR; the other pages are planned. Return the headers from `verify_app_home_req` (CSP `frame-ancestors`). Pages:
[features/merchant-onboarding.md](../features/merchant-onboarding.md).

## 9. Distribution, pilots, IP allowlist

- **Custom distribution = one store per app** (or one Plus organization). The distribution method **can't be
  changed** after you pick it.
  - Dev store app: `AR2P Checkout Dev`, in the maintainer's org.
  - Each pilot merchant gets its **own app instance** (`AR2P Checkout – {Tienda}`) with its own `client_id`, secret
    and `shopify.app.{pilot}.toml` (`shopify app config link`), all pointing at the same backend.
  - So the backend supports many apps (`AppCredentials` map `client_id → secret`, `Shops.clientId`). How a webhook
    tells which app sent it is Q-SHOP-MULTIAPP-HMAC.
  - An App Store listing later would be a **separate** public app.
- **IP allowlist** (since Nov 20, 2026, for custom apps on stores outside your organization): allow AWS ASNs
  (AS16509, AS14618) and the deployment countries in Dev Dashboard → Settings → Manage IP allowlist. Failing requests
  get `403`. Test before inviting pilots.
- Install link: Dev Dashboard → Distribution → *Manage custom install link* → store domain → Generate. The maintainer sends it;
  the agent never does.

## 10. Direct checkout in other channels (test S16)

Shopify announced (Nov 11, 2026) Shopify-powered direct checkout inside a third-party AI assistant, on by default
for eligible stores selling to several countries including Mexico. Unknown: whether it offers manual payment
methods (Q-META). The maintainer tests it once (≤ 1 h). If "Pagar con CoDi (pey)" appears, the checkout path works unchanged;
if not, record the finding and build nothing.
