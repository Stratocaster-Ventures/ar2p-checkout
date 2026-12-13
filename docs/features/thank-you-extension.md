# Thank-you / Order status block

| | |
|---|---|
| **Status** | Read-only block (states Requested / Paid / Expired / Failed) and `GET /ext/charges`: shipped (PR #16, Dec 8), deployed on dev; the storefront install waits on `shopify app deploy`. TypeScript, shop name, Preparando / refunded / unreachable states, "¿Qué es CoDi?" and vitest UI-state tests: shipped (PR #30, Dec 8), also waiting on `shopify app deploy`. UI standard (shared status labels and tones, "Pagar con CoDi (pey)" amount line, "$X MXN", three-step payer flow, spinner while waiting): in PR (feat/ui-standard-shopify), waits on `shopify app deploy`. Needs-phone, resend and QR: planned. |
| **Code** | `extensions/thank-you-codi/` (Preact + TypeScript, Shopify-hosted: `src/ThankYou.tsx` renders, `src/screen.ts` maps the API answer to a UI state, `src/config.ts` holds the API URL); `app/ar2p_checkout/ext_api.py` |
| **Related** | [reference/shopify.md §3](../reference/shopify.md#3-routes); [codi-checkout-payment.md](codi-checkout-payment.md); US-10 to US-15 |

The buyer sees the CoDi request's live state right after placing the order: confirm a phone, "Revisa tu celular"
with a countdown, resend, QR (P1), and "Pagado".

## Shipped first: the read-only block (Dec 8)

The push is already sent by `orders/create` (codi-checkout-payment.md) with the phone from the order, so the block
only has to show its state. `GET /ext/charges?order_id=<order GID>` (`ext_api.py`):

- Verifies the session token with `verify_checkout_ui_ext_req`. The shop comes only from its `dest`.
- Accepts `gid://shopify/Order/<n>` and `gid://shopify/OrderIdentity/<n>`. The live Thank-you page sends
  `OrderIdentity` (`OrderConfirmationApi.order.id`, seen Dec 13 on #1019) with the same `<n>` as the Admin order id;
  until Dec 13 the API answered it with 400, so the block never showed. It
  reads the order's head charge, `Charges` `GetItem` only, and returns `{status, amountCentavos, expiresAt?}`:
  `pending` (CREATED: not sent yet, so the block never asks to approve), `requested`, `paid`, `checking` (NEEDS_ATTENTION:
  money may or may not have moved, so the copy is neutral, never "paid" or "failed"), `expired`, `failed`,
  `refunded`, or `none` (not a CoDi order yet). No phone, no Pey ids. Every answer carries
  `Access-Control-Allow-Origin: *`, because the extension runs on another origin and the bearer token authenticates.
- It can't trigger a push, so the abuse limits below (60 min, ≤ 3 sends) only matter for the planned send/resend
  routes.

The block polls every 3 s while `requested`, until `expiresAt` + 1 min (or 15 min with no expiry), and for up to
60 s while `none`/`pending` (orders/create and the push may land after the page renders). After 5 consecutive
errors it stops and, if it already knows this is a CoDi order, shows the "No pudimos consultar tu pago" banner.
Publishing needs the `network_access` request approved in the Dev Dashboard.

**What shows when** (`screen.ts`, exact strings in the table below):

- `loading` (no answer yet) and `none` show **nothing**: the block renders on every Thank-you page and can't tell a
  CoDi order from a card order until the API answers, so a card buyer never sees CoDi copy. For the same reason,
  errors before the first CoDi answer stay silent.
- Every banner's heading is the shared status label and tone ([glossary, UI standard](../glossary.md#ui-standard)):
  `pending`/`requested`/`checking` → **Esperando aprobación** (`info`), `paid` → **Pagado** (`success`), `expired` →
  **Expiró** (`warning`), `failed` → **No se pudo cobrar** (`critical`). `refunded` keeps **Pago devuelto** (`info`).
  The specific reason is the body text. With an amount, the first line is "Pagar con CoDi (pey) · **$1,234.56 MXN**".
- `pending` shows a spinner and "Preparando tu solicitud CoDi…", never an ask to approve (the push isn't sent).
- `requested` adds the three steps "Revisa tu celular → Aprueba en tu banco → Listo", a spinner, the countdown and
  "¿Qué es CoDi?".
- The shop name comes from the Shop API (`shopify.shop.name`). An unknown status shows nothing.
- "Pagado" is a success banner (the banner's own icon), with no text glyph. A paid state stays shown even if a later
  poll fails.
- **Not built, and why:** *Folio {last6}*: `GET /ext/charges` returns no reference (`ext_api.view`: status, amount,
  expiry only), so the block shows none; it needs a backend field first. *Reenviar*: no resend endpoint exists yet
  (`ext_api` is read-only), so there is no button.

**API URL.** One constant, `API_URL` in `src/config.ts`, set to the dev stage's `ExtApiUrl`. Shopify CLI documents
no build-time environment for UI extensions, so a prod build changes that one line (to the prod stack's `ExtApiUrl`
output) before `shopify app deploy`.

**No screenshots, on purpose.** Checkout UI extensions render only inside Shopify's checkout, with Shopify's
components and the store's branding; a local mock of that chrome would look real and not be. The table below is
the honest picture: each row is one `screen.ts` result, unit-tested in `screen.test.ts`. A capture from a dev-store
order comes once the extension is installed (`shopify app deploy`).

<a id="copy-as-shipped"></a>
**Copy as shipped (exact strings):**

| State | Copy |
|-------|------|
| `pending` | **Esperando aprobación** (info) · "Pagar con CoDi (pey) · **{$total MXN}**" · "Preparando tu solicitud CoDi…" · spinner |
| `requested` | **Esperando aprobación** (info) · "Pagar con CoDi (pey) · **{$total MXN}**" · **Revisa tu celular → Aprueba en tu banco → Listo** · "Abre tu app bancaria y autoriza la solicitud de pago CoDi de **{Tienda}**. Nadie mueve tu dinero sin tu aprobación." · spinner + "Vence en m:ss" · ¿Qué es CoDi? |
| `paid` | **Pagado** (success) · "Pagar con CoDi (pey) · **{$total MXN}**" · "Recibimos tu pago CoDi. Tu pedido ya está pagado." |
| `checking` | **Esperando aprobación** (info) · "Pagar con CoDi (pey) · **{$total MXN}**" · "Estamos verificando tu pago. La tienda te contactará si hace falta algo." |
| `expired` | **Expiró** (warning) · "Pagar con CoDi (pey) · **{$total MXN}**" · "No se realizó ningún cargo. Contacta a la tienda para recibir una nueva solicitud." |
| `failed` | **No se pudo cobrar** (critical) · ("Pagar con CoDi (pey) · **{$total MXN}**" if known) · "No pudimos enviar la solicitud CoDi. Verifica tu número o activa CoDi en tu app bancaria." · ¿Qué es CoDi? |
| `refunded` | **Pago devuelto** (info) · "Pagar con CoDi (pey) · **{$total MXN}**" · "La tienda registró la devolución de tu pago CoDi. Si tienes dudas, contáctala." |
| 5 errors in a row (known CoDi order, not paid) | **No pudimos consultar tu pago** (warning) · "Revisa tu app bancaria o contacta a la tienda." |
| Help (`s-details`, collapsed) | ¿Qué es CoDi? · "Pagos digitales de Banco de México, sin comisión, desde tu app bancaria." |

## Behavior (full design)

- Targets: `purchase.thank-you.block.render` (the order may not exist yet; the id comes from
  `OrderConfirmationApi`) and `customer-account.order-status.block.render` (later visits).
- API version `2026-10`, Preact + Polaris checkout web components. Capability `network_access = true`, requested in
  Dev Dashboard → App → Settings → Access requests (auto-approved per the docs).
- Calls `GET /ext/charges`, `POST /ext/charges`, `POST /ext/charges/{id}/resend`, `POST /ext/charges/{id}/qr` with
  the extension session token as a Bearer header. The backend answers with `Access-Control-Allow-Origin: *`.
- The backend verifies the token with `verify_checkout_ui_ext_req` and trusts only its claims (`dest` = shop). The
  order id in the body is untrusted, so the backend enforces, or nobody could stop strangers triggering pushes:
  - the order belongs to `dest`;
  - it was created < 60 min ago;
  - it uses the CoDi gateway and is unpaid;
  - ≤ 3 sends per order;
  - the phone can change only on the first send or after an expiry.
- While the order isn't found yet, poll every 2 s for up to 30 s. While open, the status call may poll Pey at most
  once per 5 s per charge.

**UI states.** Spanish copy, short and clear, matching the Banxico wording: say plainly it's a payment request, who
requests it, and the exact amount.

| State | Copy |
|-------|------|
| Needs phone | **Paga con CoDi** · "Te enviaremos una solicitud de pago CoDi de **{Tienda}** por **${total}**." Field: "Celular registrado en CoDi (10 dígitos)" · Button **Enviar solicitud** |
| Requested | **Esperando aprobación** · "Abre tu app bancaria y autoriza la solicitud de pago CoDi de **{Tienda}** por **${total}**." · Countdown "Vence en 5:42" · Link "¿No te llegó? Reenviar" (after 60 s) · Link "Pagar con QR" (desktop, P1) |
| Paid | **Pagado** · "Recibimos tu pago CoDi. Folio {codiId-last6}." (the folio needs a reference field in `GET /ext/charges` first) |
| Expired | **Expiró** · "No se realizó ningún cargo." · Button **Reenviar solicitud** |
| Failed | **No se pudo cobrar** · "No pudimos enviar la solicitud CoDi. Verifica tu número o activa CoDi en tu app bancaria." |
| Help (collapsible) | "¿Qué es CoDi? Pagos digitales de Banco de México, sin comisión, desde tu app bancaria." |

**QR (P1):** `POST /codi/qr` with the exact amount and `expiration` 600, then render `qrString`. If checkout UI
components `2026-10` have no QR component, render a PNG (`generateImage: true`, or our own endpoint) with `Image`.

## Edge cases

| Case | What happens |
|------|--------------|
| Order id for another shop, or > 60 min old, or already paid | Refused, no push |
| Fourth send | Refused |
| Resend before 60 s on `REQUESTED` | Refused (FSM cooldown) |
| Buyer changes the phone mid-request | Allowed only after an expiry |
| Extension loads before the order exists | Polls 2 s × 30 s, then shows a fallback |

## Tests

- `tests/charges/test_ext_api.py` (read-only `GET /ext/charges`): requested → paid with only state, amount and
  expiry returned; another shop's order is invisible; missing, malformed or wrongly signed session tokens get
  nothing; only order GIDs are accepted; CORS preflight without a token; CORS headers on every answer; every Charge
  state maps to a view.
- `extensions/thank-you-codi/src/screen.test.ts` (vitest, `npm test`; CI job `extension` also runs
  `npm run typecheck`): a table-driven test maps every status to its shared label, tone,
  spinner and "$X MXN" amount; `loading`/`none` show nothing (even after errors), `pending` never asks to approve,
  `requested` with the shop in bold plus steps, countdown and help, no expiry → no countdown, past expiry → 0:00,
  money format, the unreachable banner, paid stays paid after errors, unknown status → nothing.
- Planned (with send/resend): each server-side limit; resend cooldown; screenshots in the PR.
