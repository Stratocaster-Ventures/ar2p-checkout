# Merchant install, onboarding and admin

| | |
|---|---|
| **Status** | Install by token exchange, app home skeleton, token refresh and `app/uninstalled`: shipped (PR #6, 2026-12-01). *Conecta pey* (wizard steps 1–2: Pey key + webhook secret): in PR (feat/pey-key-setup). Wizard steps 3–6, progress bar, Cobros, Requieren atención and Ajustes pages: planned. |
| **Code** | `app/ar2p_checkout/app_home.py` (`GET /app*`, `POST /app/api/pey`, `GET /auth/patch-id-token`), `app/ar2p_checkout/pey_setup.py` (validate, live key check, encrypted save), `app/ar2p_checkout/shop_tokens.py` (install, refresh, uninstall writes), `app/ar2p_checkout/shopify_webhooks.py` (`app/uninstalled`); spike [S02](../spikes/S02-install-token-exchange.md); other pages planned |
| **Related** | [reference/shopify.md §1, §3, §8, §9](../reference/shopify.md); [ADR 002](../adr/002-each-merchant-uses-its-own-pey-key.md); US-01 to US-06, US-30; Q-SHOP-MANUAL, Q-PCD, Q-ALLOWLIST, Q-SHOP-MULTIAPP-HMAC, Q-UNINSTALL-SKEW, Q-CLIENT-ID-CONFIG, Q-EXCHANGE-429, Q-REFRESH-ROTATION, Q-PEY-KEY-FORMAT, Q-PEY-NOT-CONFIGURED-RESEND; [ADR 010](../adr/010-live-pey-outside-prod-by-opt-in.md) |

The merchant installs the app from a custom install link, connects their own Pey key, sets up the manual payment
method, proves it works with a $0.01 self-test, and then watches charges.

## Behavior

**Install.** Managed installation. On `GET /app`, `verify_app_home_req` checks the ID token (HS256, `aud`,
`exp`/`nbf`), and we also require `exp` and `nbf`, a `*.myshopify.com` `dest`, `iss` on the same host as `dest`, and
`?shop` = `dest` (else 401). A document request without a valid ID token gets a 302 to `/auth/patch-id-token`. If the
shop has no `ACTIVE` row with a token valid for more than 5 minutes, a token exchange (offline, `expiring=1`, 5 s
timeout) gets an **expiring offline token**: the access token lasts 1 h and the refresh token 90 days. It's stored
on the `Shops` row: `accessToken`† and `refreshToken`† (KMS-encrypted, context `{shop, attr}`), `tokenExpiresAt`,
`refreshTokenExpiresAt`, `scopes`, `clientId`, `status = ACTIVE`, `installedAt` (epoch s), and once only `shopKey`
and `createdAt`. A reinstall keeps the same `shopKey`. An exchange that began before an uninstall that landed first
isn't stored (503; a reload starts over). The page (the *Conecta pey* section below) loads App Bridge and Polaris
`polaris-1.js` from Shopify's CDN, with the CSP `frame-ancestors https://{shop} https://admin.shopify.com`. That
CSP sets no `script-src`, so the page's small save script is inline; every server value is HTML-escaped and
responses are written with `textContent`.

**Token refresh.** Background work (the worker, the UCP endpoint) gets Admin tokens only through
`shop_tokens.access_token(shop, app)`. It refreshes 5 minutes before expiry
(`refresh_token_exchanged_access_token`) and stores the new pair only over the pair it refreshed and only while the
shop is `ACTIVE`. A refusal no retry fixes (`invalid_grant`, `refresh_token_expired`, `invalid_client`) raises
`ShopNotActiveError`: the merchant must open the app again.

**Configuración inicial** (onboarding wizard with a progress bar; `Shops.onboardingStep`, planned). Steps 1–2
ship as one *Conecta pey* section on the app home (in PR):

1. *Llave de API de pey*: a password field. Pey allows **one webhook URL per API key** (checked Dec 2), so the copy
   asks for a key made only for this store, separate from any other integration.
2. *Webhook*: shows `https://{APP_HOST}/pey/webhooks/{shopKey}` (`APP_HOST` = the request's API Gateway domain)
   with the steps "portal.pey.mx → Desarrollador → ⚙ en tu API Key → URL del Webhook", plus a password field for
   the webhook secret (`whsec_…`). No copy button yet: the URL is selectable text.

*Save* (`POST /app/api/pey`, JSON `{apiKey, webhookSecret}`, either may be empty but not both):

- **Auth.** `Authorization: Bearer <shopify.idToken()>`, checked by the same `verify_app_home_req` plus our claim
  checks as `GET /app` (`exp`/`nbf` required, myshopify `dest`, `iss` = `dest`, `?shop` = `dest`). Bad token →
  401. A request without the bearer header (an `id_token` in the query) or not a `POST` → 405, nothing written.
  The bearer token is the CSRF defense. No token exchange on this route.
- **Validation** (after trimming): key = 8–512 printable ASCII characters, no whitespace (Pey documents no key
  format, so no prefix check; Q-PEY-KEY-FORMAT); secret = `whsec_` + standard base64 (padding optional, as the
  Standard Webhooks verifier accepts) that decodes to ≥ 16 bytes, ≤ 500 characters. Anything
  invalid → 400 with a Spanish message, nothing saved (one bad field fails the whole save).
- **Live key check** only where the worker's own client may reach live Pey (`pey_setup.pey_live()`: `STAGE=prod`,
  or a non-prod stage deployed with `-c peyLive=true`, [ADR 010](../adr/010-live-pey-outside-prod-by-opt-in.md)):
  `GET /transaction/api-key` through `ar2p`'s `PeyClient` (moves no money). Pey 401/403 → 400 "pey rechazó la
  llave…"; any other failure → 503; nothing saved either way. Otherwise (dev without the opt-in) the key is saved
  with `peyKeyVerified = false` and the page says "Se verificará con la prueba de $0.01".
- **Storage.** One conditional `UpdateItem` on the `Shops` row, only while `status = ACTIVE` (else 409; a shop
  that never installed gets no row): `peyApiKey`† and/or `peyWebhookSecret`† (KMS `Encrypt`, context
  `{shop, attr}`, `shop_tokens.encrypt`), and with a key `peyKeyLast4`, `peyKeyVerified`; always
  `peyConfiguredAt` (ISO). Saving again overwrites (last write wins); saving only the secret keeps the stored key.
  The app-home role may `Encrypt` the Pey attributes but never `Decrypt` them.
- **Response and page.** 200 `{keyStatus, secretStatus}`: the copy strings below, never a secret. The page shows the
  same strings on load. Logs: `shop.pey_configured` (booleans only) or `shop.pey_setup_refused` (a code).

**Orders before the key exists.** The worker's `push_charge` moves the charge to `FAILED` with error
`pey_not_configured` (a warning log, no push intent, no SQS retry, no DLQ). After the key is saved, new orders push
normally; the `FAILED` charge stays `FAILED` and the merchant charges that order by hand until a resend exists
(Q-PEY-NOT-CONFIGURED-RESEND).
3. *Método de pago manual*: instructions with the exact name and a "Ya lo creé" checkbox. The first real order
   confirms it.
4. *Bloque en la página de agradecimiento*: link to the checkout editor.
5. *Prueba de $0.01*: the merchant enters **their own** phone; we send $0.01 with their key, wait for the webhook,
   and show ✓ with the seconds it took. Catches `INVALID_STATE` (CoDi not enabled) before go-live. Real amounts are
   allowed only after this passes.
6. *Ventas con agentes* (optional): a toggle, the flat shipping price, and the UCP endpoint and handler id shown
   read-only.

**Cobros**: table with date, order, amount, state badge, phone ••••XX78, CoDi folio, seconds to pay. Filters:
Pendientes, Pagados, Requieren atención. Actions: Reenviar, Verificar estado (poll), Reconciliar (sweep
`GET /transaction/api-key`).

**Requieren atención**: duplicate, late or mismatched payments, with refund instructions: "Devuelve el pago desde tu
app bancaria (CoDi permite devolver pagos recibidos) y registra el reembolso en Shopify." Link to the order. Recording
the refund moves the charge to `REFUNDED_MANUAL`.

**Ajustes**: payment method name, auto-send, expiration (≥ 360 s), concept prefix, agent shipping.

**Uninstall** (`app/uninstalled`): applied in the Shopify webhook Lambda after HMAC and dedupe. `status =
UNINSTALLED`, `uninstalledAt` set, and `accessToken`, `refreshToken`, `peyApiKey` and `peyWebhookSecret` removed;
`shopKey`, `createdAt` and settings are kept. It applies only if the current install is older than the event's
`X-Shopify-Triggered-At` (+ 60 s skew), so a late uninstall from a previous install can't wipe a reinstall
(Q-UNINSTALL-SKEW). A failed write answers 500 so Shopify retries. Afterwards the worker ignores that shop's orders,
Pey webhooks fail verification, and the UCP endpoint answers 404. Cancelling pending charges locally (E10) is
planned.

## Edge cases

| Case | What happens |
|------|--------------|
| Malformed key or webhook secret | 400 with a Spanish message; nothing saved (also when only one field is bad) |
| Invalid or revoked Pey key (prod) | `GET /transaction/api-key` answers 401/403 → 400; Pey down or other error → 503; nothing saved |
| Key saved on dev without `peyLive` | Saved with `peyKeyVerified = false`; the $0.01 self-test (step 5) is the first real check. With `-c peyLive=true` dev checks it like prod |
| The key is shared with another integration | Pey allows one webhook URL per key: setting ours would cut the other integration off (or vice versa). The copy asks for a dedicated key |
| Saved twice, or only the secret re-saved | Last write wins; a secret-only save keeps the stored key and its last 4 |
| Shop `UNINSTALLED` or never installed | 409 "Abre la app de nuevo…"; no write, no row created |
| `id_token` in the query instead of a bearer header | 405, nothing saved (a link alone can't write) |
| CoDi order before any key | Charge `FAILED` (`pey_not_configured`), no retry storm; later orders work, that one stays `FAILED` |
| Self-test push never paid | Step 5 stays incomplete; real amounts stay blocked |
| Merchant names the manual method differently | Orders aren't detected until `manualMethodName` matches |
| Store outside Jose's org | Needs the IP allowlist (Q-ALLOWLIST) and protected customer data approval (Q-PCD) |
| Token expired | Refresh with `refresh_token_exchanged_access_token` before the call |

## Acceptance criteria (install, PR #6)

| # | Given | When | Then |
|---|-------|------|------|
| AC1 | a valid ID token for shop S and no `Shops` row | `GET /app` | one token exchange (`expiring=1`); the row is `ACTIVE` with KMS-encrypted `accessToken`/`refreshToken`, `tokenExpiresAt`, `refreshTokenExpiresAt`, a 22-char `shopKey`; 200 HTML with CSP for S + admin.shopify.com |
| AC2 | S has a token valid > 5 min | `GET /app` again | no Shopify call |
| AC3 | an ID token that is expired, not yet valid, wrong `aud`, wrong secret, `alg: none`, `iss` ≠ `dest`, non-myshopify `dest`, or missing `exp`/`nbf` | `GET /app` (Bearer) | 401, no exchange, no row |
| AC4 | `?shop=` differs from the token's `dest` | `GET /app` | 401 |
| AC5 | a document request without or with a stale `id_token` | `GET /app` | 302 to `/auth/patch-id-token?…&shopify-reload=…` (no `id_token` in the Location) |
| AC6 | the token exchange fails (5xx) | `GET /app` | 500, no row; the next load succeeds and stores one row |
| AC7 | the token is within 5 min of expiry (or two loads race) | `GET /app` | re-exchange; same `shopKey` and `createdAt`; newest token stored |
| AC8 | `app/uninstalled` for S (any number of deliveries) | webhook | `UNINSTALLED`; `accessToken`, `refreshToken`, `peyApiKey`, `peyWebhookSecret` removed; `shopKey` and settings kept; 200 |
| AC9 | an uninstall whose `X-Shopify-Triggered-At` is older than the current install (−60 s skew) | webhook | no change |
| AC10 | the uninstall write fails | webhook | 500 and the dedupe lease is released; Shopify's retry applies it |
| AC11 | an uninstalled shop is reinstalled | `GET /app` | `ACTIVE` again, same `shopKey` |
| AC12 | a token exchange began before an `app/uninstalled` that lands first | the exchange returns | the token isn't stored, the row stays `UNINSTALLED`, 503 (a reload starts over) |

## Acceptance criteria (*Conecta pey*, steps 1–2)

| # | Given | When | Then |
|---|-------|------|------|
| AC13 | an `ACTIVE` shop, a valid bearer ID token, a well-formed key and `whsec_…` secret, stage ≠ prod without `peyLive` | `POST /app/api/pey` | 200; `peyApiKey`/`peyWebhookSecret` KMS-encrypted with `{shop, attr}`; `peyKeyLast4`, `peyKeyVerified = false`, `peyConfiguredAt`; no Pey call; body has only the status strings |
| AC14 | the same request again | `POST /app/api/pey` | 200, same state (last write wins) |
| AC15 | stage = prod, or dev with `peyLive=true`, and Pey answers 200 / 401 / other | `POST /app/api/pey` | saved with `peyKeyVerified = true` / 400, nothing saved / 503, nothing saved |
| AC16 | a malformed key or secret, or an empty body | `POST /app/api/pey` | 400 with the Spanish message; row unchanged |
| AC17 | any of the 9 bad ID tokens of AC3, or `?shop` ≠ `dest` | `POST /app/api/pey` | 401; row unchanged |
| AC18 | the shop is `UNINSTALLED` or has no row | `POST /app/api/pey` | 409; nothing written |
| AC19 | a saved key and secret | `GET /app` | the page shows the webhook URL with `shopKey`, "••••{last4}" and "Secreto guardado", never a secret |
| AC20 | no `peyApiKey` on the shop | a CoDi `orders/create` job (any number of deliveries) | one transition to `FAILED` (`pey_not_configured`), no push, the job succeeds (no retry) |
| AC21 | AC20 happened, then a key is saved | a new CoDi order | pushed normally; the earlier charge stays `FAILED` |
| AC22 | — | `cdk synth` | the app-home role may `kms:Encrypt` `peyApiKey`/`peyWebhookSecret` but has no `kms:Decrypt` for them; route `POST /app/api/pey` exists |
| AC23 | `-c peyLive=true` on dev without `codiTestPhone` | `cdk synth` | fails; with a phone, worker and app home get `PEY_LIVE=1` + `CODI_TEST_PHONE`, the 0.01 MXN cap stays; prod ignores `peyLive` (ADR 010) |

## Copy (exact strings)

| Where | Text |
|-------|------|
| Section heading | Conecta pey |
| Step 1 text | Paso 1. En portal.pey.mx crea una llave de API solo para esta tienda y pégala aquí. pey permite una sola URL de webhook por llave, así que no uses la llave de otra integración. |
| Key field | Llave de API de pey |
| Step 2 text | Paso 2. Copia esta URL y pégala en portal.pey.mx → Desarrollador → ⚙ en tu API Key → URL del Webhook. Luego pega aquí el secreto del webhook que te muestra pey. |
| Secret field | Secreto del webhook (whsec_…) |
| Button | Guardar |
| Toast after save | Guardado |
| Key status: none / verified / unverified | Aún no has guardado tu llave. / Llave guardada: ••••{last4}. Verificada con pey. / Llave guardada: ••••{last4}. Se verificará con la prueba de $0.01. |
| Secret status: none / saved | Aún no has guardado el secreto. / Secreto guardado |
| Error: empty | Pega tu llave de API de pey o el secreto del webhook. |
| Error: bad key | La llave de API no es válida. Cópiala completa desde portal.pey.mx, sin espacios. |
| Error: bad secret (no `whsec_` prefix, or not base64) | El secreto del webhook no es válido. Cópialo completo desde portal.pey.mx (empieza con whsec_). |
| Error: Pey refused the key (prod) | pey rechazó la llave. Revisa que esté activa y cópiala de nuevo. |
| Error: Pey unreachable (prod) | No pudimos verificar la llave con pey. Intenta de nuevo en unos minutos. |
| Error: shop not active | Abre la app de nuevo desde tu admin de Shopify. |
| Error: network / unknown | No pudimos guardar. Intenta de nuevo. |

## Tests

- `tests/test_pey_setup.py` (moto DynamoDB/KMS, respx): saves both secrets encrypted under `{shop, attr}` (another
  attribute or shop won't decrypt), twice → same state, never echoed; secret-only save keeps the key; the page shows
  the webhook URL, last 4 and "Secreto guardado" only; 11 invalid bodies → 400 and no write; 9 bad ID tokens and a
  mismatched `?shop` → 401; a query `id_token` can't write (405); uninstalled / never installed → 409; logs never
  contain the key or secret; prod and dev with `PEY_LIVE=1` verify with `GET /transaction/api-key` against
  `https://pey.test` (200 → verified, 401/403 → 400, 404 → 503, nothing saved); dev without it makes no HTTP call.
- `tests/payment/test_payment.py`: no Pey key → one `FAILED (pey_not_configured)` transition across redeliveries,
  no push intent; a key saved later serves a new order while the old charge stays `FAILED`.
- `tests/test_app_home.py` (moto DynamoDB/KMS/Secrets Manager, respx for Shopify): first load exchanges and stores
  an encrypted expiring token (a blob won't decrypt under another shop); page shell and CSP per shop; reload with a
  fresh token skips the exchange; exchange retry is safe; 9 bad ID tokens → 401 and no exchange; `?shop` must match
  `dest`; document requests bounce to the patch page; reinstall keeps `shopKey`; logs never contain tokens or the
  secret; an exchange that began before an uninstall isn't stored; `access_token` fresh / refresh + rotation /
  refused after uninstall.
- `tests/test_shopify_webhooks.py`: uninstall twice → one effect; a late uninstall keeps the reinstall's tokens;
  unknown shop → no row; a failed write → 500 and the retry applies it.
- `infra/tests/test_app_stack.py`: the key policy grants each role only its attributes (app home: Encrypt on the
  Pey secrets, no Decrypt); the app-home role's DynamoDB and secret grants; the app-home routes exist, including
  `POST /app/api/pey`; `peyLive` off by default and on prod, env on worker + app home when on, synth fails without
  `codiTestPhone` or with `pey_base_url` (ADR 010). `tests/payment/test_worker.py`: a dev client with `PEY_LIVE=1`
  still refuses 0.02 MXN and any phone but `CODI_TEST_PHONE`.
- Planned: self-test flow against the Pey simulator; pending charges on
  uninstall (E10). UI copy checked against this doc.
