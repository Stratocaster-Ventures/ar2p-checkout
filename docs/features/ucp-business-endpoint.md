# UCP business endpoint (agent path, store side)

| | |
|---|---|
| **Status** | shipped (PR #8, 2026-12-01). No `cancel` route yet. Live check of RECEIPT terms: steps in [S04](../spikes/S04-draft-orders.md). |
| **Code** | `app/ar2p_checkout/ucp/` (`api`, `auth`, `catalog`, `checkouts`, `store`, `admin`); `infra/ar2p_checkout_infra/ucp_api.py` |
| **Related** | [architecture.md §4.2](../architecture.md); [reference/shopify.md §5, §6](../reference/shopify.md#5-draft-orders-agent-path); [ADR 005](../adr/005-uncertain-push-needs-attention.md), [008](../adr/008-push-intent-lease.md), [009](../adr/009-agent-orders-complete-with-receipt-terms.md); [codi-checkout-payment](codi-checkout-payment.md); US-16; Q-UCP-* |

An AI agent, through the AR2P MCP server, searches a shop's catalog, opens a checkout over a Shopify **draft order**,
and completes it with `dev.ar2p.codi_push`. `complete` reuses the checkout path's push and settle unchanged.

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
| AC3 | Given an agent whose `UCP-Agent` `profile` isn't the configured platform, or no platform config at all | Every route except the profile answers 403, with no Shopify call (fail closed). Exception (spike S21, ADR 014 proposed): a shop with `agentOpenEnabled` serves such agents as tier open; `complete` then takes the `codi_phone` instrument alone, capped at $2,000 MXN, no rate limits yet. |
| AC4 | When `catalog/search {query}` | It returns only ACTIVE products on the Online Store, with variants available for sale, in MXN minor units, ≤ 10. Agent text can't add Shopify search filters. No variant title or description is Shopify's placeholder `Default Title`. |
| AC5 (ar2p US-02) | When `POST checkout-sessions` with variant ids and quantities | Line items, totals (subtotal, "Envío" flat shipping when a line ships, total) and links come from Shopify's draft. Any price, title or total the agent sends is ignored. Quantity must be 1–10 and there are at most 10 lines. No stock is reserved. The response is valid against UCP `checkout.json` and our `response_config.json`. |
| AC6 (ar2p US-13) | When `complete` carries a purchase authorization that fails any check | It returns `ucp.status: error` and `payment_failed` with the reason code. No order is created and no push is sent. The checks: signature, alg, kid, iss, `aud` ≠ this shop's handler, checkout binding, amount ≠ **Shopify's** draft total, currency, expired, lifetime > 600 s, phone binding ≠ the instrument phone, amount > `per_purchase`, a jti reused for a new request. |
| AC7 | When `complete` is valid | The draft becomes one payment-pending order, and one push goes to the instrument phone with the shop's own key. The response is `complete_in_progress` with `dev.ar2p.codi_approval.await_bank_approval` (valid against `await_bank_approval.json`) and no `order`. |
| AC8 (US-15) | When `complete` is repeated, in any interleaving with `get` | The response carries the same Action, and there is exactly one push, one `draftOrderComplete` and one order (property test). |
| AC9 (US-11) | When Pey's `codi.pn.payment_received` arrives (existing worker) | The order is marked paid once, and `GET` shows `completed` with `order {id, label, permalink_url}`. |
| AC10 (US-13) | Given an expired request | `GET` shows `incomplete` with the recoverable `codi_request_expired`. `complete` with a **new** authorization sends one new push for the same order. The old authorization is refused with `AUTH_REPLAYED`. |
| AC12 (ar2p US-01) | Given the variants' `inventoryItem.requiresShipping` (read with the sellability check, one query) | **No line ships** (e.g. "Prueba CoDi · un centavo" with *requires shipping* off): no address is needed; the draft has no shipping address unless the agent sent one, no shipping fee, and no `fulfillment` total; the checkout is `ready_for_complete`. **Any line ships** (physical or mixed cart) and no address yet: `incomplete` with the recoverable `missing` "Falta la dirección de envío." at `$.fulfillment`, the flat fee in the totals, and `complete` does nothing. An address sent for a cart that doesn't ship is accepted as before. |
| AC11 | Given each push outcome | `INVALID_STATE` → `incomplete` + `payment_failed` (unrecoverable). A clean 429/503 → `incomplete` (recoverable), and `complete` again re-pushes. A timeout or 5xx → `complete_in_progress` with no Action and **never** a second push (charge NEEDS_ATTENTION, ADR 005). Less than 25 s left in the invocation → no push yet, `incomplete` (recoverable). |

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
- **Refusal reasons**, sent in `messages[0].content` with code `payment_failed`: `AUTH_MISSING`, `AUTH_MALFORMED`, `AUTH_BAD_ALGORITHM`, `AUTH_UNKNOWN_KEY`, `AUTH_BAD_SIGNATURE`, `AUTH_WRONG_ISSUER`, `AUTH_WRONG_MERCHANT`, `AUTH_WRONG_CHECKOUT`, `AUTH_WRONG_AMOUNT`, `AUTH_WRONG_CURRENCY`, `AUTH_EXPIRED`, `AUTH_LIFETIME_TOO_LONG`, `AUTH_NOT_YET_VALID`, `AUTH_CLAIMS_INVALID`, `AUTH_OVER_PER_PURCHASE`, `AUTH_PHONE_MISMATCH`, `AUTH_REPLAYED`.


## Tests

`tests/ucp/test_auth.py`, `test_checkouts.py`, `test_properties.py` (any sequence of complete/get → 1 push, 1 order,
1 Action id), `test_api.py`; `tests/charges/test_repository.py`; `infra/tests/test_app_stack.py`. Every checkout
response is validated offline against the vendored UCP 2026-08-25 schemas and `ar2p`'s handler schemas
(`spec/vendor/`).
