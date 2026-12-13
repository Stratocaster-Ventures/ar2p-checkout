# UCP business endpoint (agent path, store side)

| | |
|---|---|
| **Status** | shipped (PR #8, 2026-12-01). Tier 0 (any UCP agent, AC13–AC22): in PR #42 (S21). No `cancel` route yet. Live check of RECEIPT terms: steps in [S04](../spikes/S04-draft-orders.md). |
| **Code** | `app/ar2p_checkout/ucp/` (`api`, `auth`, `catalog`, `checkouts`, `store`, `admin`, `limits`, `agent_profile`); `infra/ar2p_checkout_infra/ucp_api.py` |
| **Related** | [architecture.md §4.2](../architecture.md); [reference/shopify.md §5, §6](../reference/shopify.md#5-draft-orders-agent-path); [ADR 005](../adr/005-uncertain-push-needs-attention.md), [008](../adr/008-push-intent-lease.md), [009](../adr/009-agent-orders-complete-with-receipt-terms.md), [014](../adr/014-open-tier-for-any-ucp-agent.md); [spike S21](../spikes/S21-open-codi-handler.md); [codi-checkout-payment](codi-checkout-payment.md); [merchant-onboarding §5](merchant-onboarding.md); US-16, US-17; Q-UCP-*, Q-S21-* |

An AI agent, through the AR2P MCP server, searches a shop's catalog, opens a checkout over a Shopify **draft order**,
and completes it with `dev.ar2p.codi_push`. `complete` reuses the checkout path's push and settle unchanged.

Two trust tiers share the routes ([ADR 014](../adr/014-open-tier-for-any-ucp-agent.md)):

- **Platform**: `UCP-Agent` is the configured AR2P platform. `complete` needs its ES256 purchase authorization
  (spending mandate). Unchanged.
- **Tier 0 (open)**: any other agent, or none, on a shop whose merchant turned on `agentOpenEnabled` (app home,
  step 5). `complete` takes the `codi_phone` instrument alone; the payer's approval in their bank app is the consent.
  A per-order cap and rate limits apply, and a claimed profile is verified but never raises the tier.

```
agent ──UCP-Agent──▶ /s/{shopKey}/ucp/v1
  catalog/search ─────────▶ Admin products (active, Online Store, available, MXN)
  POST checkout-sessions ─▶ draftOrderCreate(lineItems{variantId,quantity}, flat shipping if a line ships, RECEIPT terms) → Checkouts row
  GET / PUT ──────────────▶ stored snapshot / draftOrderUpdate (lease vs complete)
  …/complete ─────────────▶ verify JWS → draftOrder (Shopify's total) → draftOrderComplete → order PENDING
                            → Charge(order) → push_charge → POST /codi/pn → complete_in_progress + await_bank_approval
Pey codi.pn.payment_received → (existing) worker → orderMarkAsPaid → Charge SETTLED → GET: completed + order
```

The Admin token comes from `shop_tokens.access_token()` (refreshes the 1-hour token). A shop without a usable
token (uninstalled mid-request, dead refresh token) answers 404; a failed refresh answers 503.

## Acceptance criteria


| # | Given / When | Then |
|---|---|---|
| AC1 (ar2p US-12) | Given a shop with `agentSalesEnabled`, when `GET /s/{shopKey}/ucp/profile` | It returns a profile valid against UCP 2026-08-25 `profile.json#business_schema`. It advertises `dev.ucp.shopping` (REST, endpoint `…/s/{shopKey}/ucp/v1`), `checkout`, `catalog.search`, `dev.ar2p.codi_approval`, `dev.ar2p.spending_mandate`, and the shop's `dev.ar2p.codi_push` handler (config valid against `business_config.json`). |
| AC2 | Given a shop that is uninstalled, unknown, or has agent sales off | Every route answers 404. |
| AC3 (per tier) | Given an agent whose `UCP-Agent` `profile` isn't the configured platform (or no header, or no platform config) | Shop **without** `agentOpenEnabled`: every route except the profile answers 403 `agent_not_allowed`, with no Shopify call, no counter and no profile fetch (fail closed). Shop **with** it: the agent is served as tier 0 (AC13–AC22). The configured platform is always tier platform, on any shop. |
| AC4 | When `catalog/search {query}` | It returns only ACTIVE products on the Online Store, with variants available for sale, in MXN minor units, ≤ 10. Agent text can't add Shopify search filters. No variant title or description is Shopify's placeholder `Default Title`. |
| AC5 (ar2p US-02) | When `POST checkout-sessions` with variant ids and quantities | Line items, totals (subtotal, "Envío" flat shipping when a line ships, total) and links come from Shopify's draft. Any price, title or total the agent sends is ignored. Quantity must be 1–10 and there are at most 10 lines. No stock is reserved. The response is valid against UCP `checkout.json` and our `response_config.json`. |
| AC6 (ar2p US-13) | When `complete` carries a purchase authorization that fails any check | It returns `ucp.status: error` and `payment_failed` with the reason code. No order is created and no push is sent. The checks: signature, alg, kid, iss, `aud` ≠ this shop's handler, checkout binding, amount ≠ **Shopify's** draft total, currency, expired, lifetime > 600 s, phone binding ≠ the instrument phone, amount > `per_purchase`, a jti reused for a new request. |
| AC7 | When `complete` is valid | The draft becomes one payment-pending order, and one push goes to the instrument phone with the shop's own key. The response is `complete_in_progress` with `dev.ar2p.codi_approval.await_bank_approval` (valid against `await_bank_approval.json`) and no `order`. |
| AC8 (US-15) | When `complete` is repeated, in any interleaving with `get` | The response carries the same Action, and there is exactly one push, one `draftOrderComplete` and one order (property test). |
| AC9 (US-11) | When Pey's `codi.pn.payment_received` arrives (existing worker) | The order is marked paid once, and `GET` shows `completed` with `order {id, label, permalink_url}`. |
| AC10 (US-13) | Given an expired request | `GET` shows `incomplete` with the recoverable `codi_request_expired`. `complete` with a **new** authorization sends one new push for the same order. The old authorization is refused with `AUTH_REPLAYED`. |
| AC12 (ar2p US-01) | Given the variants' `inventoryItem.requiresShipping` (read with the sellability check, one query) | **No line ships** (e.g. "Prueba CoDi · un centavo" with *requires shipping* off): no address is needed; the draft has no shipping address unless the agent sent one, no shipping fee, and no `fulfillment` total; the checkout is `ready_for_complete`. **Any line ships** (physical or mixed cart) and no address yet: `incomplete` with the recoverable `missing` "Falta la dirección de envío." at `$.fulfillment`, the flat fee in the totals, and `complete` does nothing. An address sent for a cart that doesn't ship is accepted as before. |
| AC11 | Given each push outcome | `INVALID_STATE` → `incomplete` + `payment_failed` (unrecoverable). A clean 429/503 → `incomplete` (recoverable), and `complete` again re-pushes. A timeout or 5xx → `complete_in_progress` with no Action and **never** a second push (charge NEEDS_ATTENTION, ADR 005). Less than 25 s left in the invocation → no push yet, `incomplete` (recoverable). |

| AC13 (US-17) | Tier 0: an anonymous agent (no `UCP-Agent`) or one with a valid profile | profile → search → create → `complete` with one `codi_phone` instrument and no mandate → one push to that phone with the shop's own key → `complete_in_progress` with the `await_bank_approval` Action **and** an `info` message `await_bank_approval` ("Pide al comprador que apruebe la solicitud de pago CoDi en su app bancaria…") → Pey webhook → `GET` shows `completed` with `order`. |
| AC14 | Tier 0, Shopify's draft total > the cap (`TIER0_MAX_CENTAVOS`, default 200000 = $2,000 MXN, stack context `tier0MaxCentavos`) | `payment_failed` (unrecoverable) "Este total necesita un agente con reglas de gasto (AR2P).", no order, no push, no rate budget spent. A total equal to the cap passes. |
| AC15 | Tier 0 `complete`, before any order or push, in this order | Per checkout 3 pushes in total; per phone 3 per 10 min and 10 per day, across shops; per shop 30 per hour. The first full one answers `rate_limited` with no order and no push: phone or shop → recoverable "Demasiadas solicitudes de cobro CoDi para este {celular\|tienda}; intenta más tarde."; checkout → **unrecoverable** "Este checkout ya envió 3 solicitudes de cobro CoDi; crea un nuevo checkout." Attempts are counted, refused ones included. |
| AC16 | Tier 0 `POST checkout-sessions` | 20 creates per 10 min per source IP (API Gateway `requestContext.http.sourceIp`; `X-Forwarded-For` is never read) → HTTP 429 `rate_limited` "Demasiados checkouts desde esta conexión; intenta en 10 minutos." with `Retry-After: 600`. |
| AC17 | Tier 0 with a `UCP-Agent` profile, **after** it verifies (AC18) | 60 requests per hour per (claimed profile URL, source IP) (search, create, update, complete; `GET` polling is not counted) → HTTP 429 `rate_limited` "Este agente hizo demasiadas solicitudes; intenta en una hora." with `Retry-After: 3600`. Keying on the IP too means naming someone else's profile can't lock it out; an unverified profile spends nothing. |
| AC18 | Tier 0 with a `UCP-Agent` profile (UCP 2026-08-25 overview, "Fetching") | We fetch it: https on 443, a DNS name, no redirects, every resolved address public (checked, then connected to by IP with Host and SNI), 3 s for the whole fetch (DNS, connect and every read share one deadline, checked inside the read loop, so a server that drips bytes can't hold the fetch thread), 128 KiB raw. We validate `ucp.version` (a date), `ucp.services`, `ucp.payment_handlers` and optional `keys[]`. Failure → `invalid_profile_url` 400, `profile_unreachable` 424 or `profile_malformed` 422, as the spec requires (MUST reject). Results are cached per instance: 5 min if good, 60 s if bad. A header with no `profile` member → 400 `invalid_profile_url`. |
| AC19 | Counter store error (DynamoDB throttled, missing table, no `RATE_LIMITS_TABLE`) | Fail closed: create/search answer 503 `upstream_unavailable`; `complete` answers `payment_failed` (recoverable) "No pudimos enviar la solicitud ahora; intenta de nuevo en un minuto." with no order, no push. |
| AC20 | Tier 0 request | Logs `ucp.tier0.request` (route, shop, `agentHost` or `anonymous`, `ipClass` `ipv4`/`ipv6`, never the IP); `ucp.tier0.push` (masked phone `55******78`, checkout, charge); `ucp.tier0.refused` (reason: `phone10m`, `phoneday`, `shophour`, `checkout`, `ip`, `profile`, or the profile error code); `ucp.tier0.limit_unavailable`. Metric `Tier0Pushes` → alarm `Tier0PushSpike` (> 20 in an hour, stage-wide). Metric filters on the UCP log group → alarms `UcpApiTier0Refused` (> 50 refusals in 5 min) and `UcpApiTier0LimitUnavailable` (≥ 1 in 5 min). |
| AC22 | A checkout created by one tier, then used by the other (`tier` stored on the `Checkouts` row at create; rows from before S21 are platform) | `GET`, `PUT` and `complete` answer 404 `not_found`. A client that names the platform's profile URL (a claim until the JWS at complete) skips the tier-0 IP limit at create, so its checkouts can't be completed as tier 0. On an open shop the profile and tier-0 checkouts advertise `max_amount` = the tier-0 cap. |
| AC21 | Tier 0 `complete` repeated | Same as AC8: one push, one order; the counters are spent once (a repeat returns before the limits). |

## Edge cases
- A crash after `draftOrderComplete`: the retry re-reads `draftOrder.order`.
- A draft whose terms aren't RECEIPT is never completed (Shopify would mark it paid).
- Order outstanding ≠ the authorized amount → no push.
- `update` and `complete` are mutually exclusive.
- Shopify `userErrors` → a business error, not a 503.
- Another shop's checkout id → 404. `PUT` after `complete` → 409. No address and a line that ships → `incomplete`.
- `PUT` that turns a non-shipping cart into one that ships (or back) recomputes: the fee and the `missing` message
  appear (or go). Going back sends a $0 shipping line, since an update without `shippingLine` would keep the old fee
  (Q-UCP-NO-SHIPPING). A checkout stored before `ships` existed is read as shipping (it needs an address, as before).
- Unknown `requiresShipping` (field absent) → treated as shipping: the safe side asks for an address.
- `orders/create` for the agent order is ignored by the checkout path.
- Prod, shop without a passed $0.01 self-test (US-05), total > 0.01 MXN → `complete` answers `store_not_configured`
  (unrecoverable, "Esta tienda aún no termina su configuración de CoDi.") before the draft is completed: no order,
  no push. No gate outside prod.
- A push the shop's own Pey client would refuse (total above `PEY_MAX_LIVE_AMOUNT` or a phone other than
  `CODI_TEST_PHONE` outside prod, or no Pey key saved) → `complete` answers `payment_failed` (unrecoverable, "Esta
  tienda no puede cobrar este pedido con CoDi ahora.") **before** the draft is completed: no order, no charge, no push.
  It logs `ucp.guard_refused` with `reason` `guard_refused` or `pey_not_configured`. Before Dec 12 the draft became an
  order first and the push was refused afterwards, which left an unpaid order behind (readiness F2). We chose to check
  first rather than cancel the order afterwards: a check adds no Shopify mutation and creates nothing to clean up. The
  check runs the client's own guards, so the cap and the allowlist live in one place. Repeating `complete` refuses
  the same way.
- Tier 0, the live guards: `PEY_MAX_LIVE_AMOUNT=0.01` and `CODI_TEST_PHONE` stay in force outside prod, so on dev
  only the test phone at $0.01 can receive a tier-0 push (the guard refusal comes before the order, as above).
- Tier 0 with `agentSalesEnabled` off: every route answers 404, flag or not.
- Tier 0 counters are fixed windows: across a window boundary up to twice a limit can pass. The per-checkout counter
  is one counter for the checkout's life (7 days).
- Counter keys are `{limit}#{HMAC(subject)}#{window}`; the HMAC key is derived from the app's client secret, so
  the table never holds a phone or an IP.
- A tier-0 agent that claims the AR2P platform's profile URL is the platform tier: without the platform's JWS,
  `complete` refuses (`AUTH_MISSING`).
- Catalog: Shopify gives a product without options one variant titled `Default Title`. The variant's `title` becomes
  the product title. Every variant's `description` is the product's description, or its title when that's empty. An
  agent never reads `Default Title` aloud (Dec 12 rehearsal).


## Platform contract (for the MCP side)

- **Profile:** `https://{APP_HOST}/s/{shopKey}/ucp/profile` (not `/.well-known/ucp`, see C8). REST base: `https://{APP_HOST}/s/{shopKey}/ucp/v1`.
- **Routes:** `POST /catalog/search`, `POST /checkout-sessions`, `GET|PUT /checkout-sessions/{id}`, `POST /checkout-sessions/{id}/complete`.
- **Header:** every call except the profile sends `UCP-Agent: profile="<UCP_PLATFORM_PROFILE>"`. The match is exact.
- **Handler id (`aud`):** `codi_push_` + the shop subdomain, lowercased, with non-`[a-z0-9]` → `_`. Example: `ar2p-demo-mx.myshopify.com` → `codi_push_ar2p_demo_mx`. Read it from the profile's or checkout's `payment_handlers["dev.ar2p.codi_push"][0].id`.
- **Create/update body:** `line_items[].item.id` = variant gid, plus `quantity`. `fulfillment.methods[{type: "shipping", destinations: [postal address, address_country "MX"]}]`, optional: needed only when a line ships (Shopify `requiresShipping`); without it such a cart answers `incomplete` + `missing` (recoverable), so the agent asks and `PUT`s the address. A cart where nothing ships has no `fulfillment` total. `address_region`: a code goes to `provinceCode`, a name to `province`.
- **Complete body:**
  - `payment.instruments` = exactly one: `{handler_id, type: "codi_phone", credential: {type: "codi_phone", phone_number: "<10 digits>"}}`
  - `"dev.ar2p.spending_mandate": {"authorization": "<compact JWS>"}`
- **JWS header:** `alg: ES256`, and `kid` in the configured JWKS.
- **JWS claims:**
  - `iss` = `UCP_PLATFORM_ISSUER`
  - `aud` = the handler id
  - `sub` matches `mdt_[0-9A-Za-z]+`
  - `jti` is non-empty, and new for each new CoDi request on the checkout
  - `iat` and `exp` are integers, with `exp − iat ≤ 600`, `exp > now`, and `iat ≤ now + 60`
  - `checkout` is exactly `{"type": "dev.ucp.shopping.checkout", "id": "<checkout id>"}`
  - `amount` is an integer equal to the checkout's `total` (Shopify's, re-read at complete)
  - `currency` = `"MXN"`
  - `phone_binding` = `"sha256:" + hex(sha256(sub + ":" + phone10))`
  - `mandate_limits.per_purchase` is an integer ≥ `amount`
- **Key config:** CDK context → env, public data only: `ucp_platform_profile`, `ucp_platform_issuer`, `ucp_platform_jwks` (`{"keys":[{kty:EC, crv:P-256, alg:ES256, kid, x, y}]}`). These keys are not published in the business profile: there, `keys[]` is for the business's own keys.
- **Tier 0 (any agent):** same routes and bodies, no `dev.ar2p.spending_mandate`, `UCP-Agent` optional. The store's
  agents.md (when the flag is on) gives the exact steps. Poll `GET` every 2–3 s; never `complete` while
  `complete_in_progress`.
- **Refusal reasons**, sent in `messages[0].content` with code `payment_failed`: `AUTH_MISSING`, `AUTH_MALFORMED`, `AUTH_BAD_ALGORITHM`, `AUTH_UNKNOWN_KEY`, `AUTH_BAD_SIGNATURE`, `AUTH_WRONG_ISSUER`, `AUTH_WRONG_MERCHANT`, `AUTH_WRONG_CHECKOUT`, `AUTH_WRONG_AMOUNT`, `AUTH_WRONG_CURRENCY`, `AUTH_EXPIRED`, `AUTH_LIFETIME_TOO_LONG`, `AUTH_NOT_YET_VALID`, `AUTH_CLAIMS_INVALID`, `AUTH_OVER_PER_PURCHASE`, `AUTH_PHONE_MISMATCH`, `AUTH_REPLAYED`.


## Tests

`tests/ucp/test_auth.py`, `test_checkouts.py`, `test_properties.py` (any sequence of complete/get → 1 push, 1 order,
1 Action id), `test_api.py`; `tests/charges/test_repository.py`; `infra/tests/test_app_stack.py`. Tier 0:
`tests/ucp/test_open_tier.py` (the scripted anonymous and verified-profile agent end to end; flag off; cap boundary
and override; each rate limit; `X-Forwarded-For` ignored; counter store down; no limiter; each bad profile, cached;
a verified profile stays tier 0; idempotent complete; the platform path counts and fetches nothing) and
`tests/ucp/test_agent_profile.py` (URL rules, special-use addresses incl. IPv4-mapped IPv6, connect-by-IP with Host,
redirects, size cap, compression, malformed shapes, the deadline, the cache, the counters' windows and pepper). Every checkout
response is validated offline against the vendored UCP 2026-08-25 schemas and `ar2p`'s handler schemas
(`spec/vendor/`).
