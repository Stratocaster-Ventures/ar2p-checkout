# Merchant install, onboarding and admin

| | |
|---|---|
| **Status** | Install by token exchange, app home skeleton, token refresh and `app/uninstalled`: shipped (PR #6, 2026-12-01). *Conecta pey* (wizard steps 1–2: Pey key + webhook secret): shipped (PR #12, 2026-12-02). *Prueba de $0.01* (step 5: `GET`/`POST /app/api/self-test`, prod gate on real amounts): shipped (PR #22, 2026-12-08). Numbered sections with a Copiar button and success badges: shipped (PR #30, 2026-12-08). UI standard (shared self-test labels and tones, spinner while waiting, done steps fold behind one tertiary button, one primary action per step, "$0.01 MXN"): shipped (PR #35, 2026-12-12). *4 · Hazte visible para agentes* (`agents.md.liquid` generator, `GET /app/api/agents-md`): shipped (PR #36, 2026-12-12). *5 · Cobros CoDi de cualquier agente* (open-tier switch, `POST /app/api/agent-open`, agents.md open variant, `outdated` check): in PR #42 (S21). The app home now has five steps: 1 · Conecta tu llave, 2 · Webhook, 3 · Prueba de $0.01, 4 · Hazte visible para agentes, 5 · Cobros CoDi de cualquier agente. Wizard steps 3, 4, 6, progress bar, Cobros, Requieren atención and Ajustes pages: planned. |
| **Code** | `app/ar2p_checkout/app_home.py` (`GET /app*`, `POST /app/api/pey`, `POST /app/api/agent-open`, `GET /auth/patch-id-token`), `app/ar2p_checkout/pey_setup.py` (validate, live key check, encrypted save), `app/ar2p_checkout/self_test.py` (step 5; gate in `payment.self_test_blocks`), `app/ar2p_checkout/agents_md.py` (section 4: template and its open variant, merge, check), `app/ar2p_checkout/shop_tokens.py` (install, refresh, uninstall writes), `app/ar2p_checkout/shopify_webhooks.py` (`app/uninstalled`); spike [S02](../spikes/S02-install-token-exchange.md); other pages planned |
| **Related** | [reference/shopify.md §1, §3, §8, §9](../reference/shopify.md); [ADR 002](../adr/002-each-merchant-uses-its-own-pey-key.md); US-01 to US-07, US-30; [ADR 013](../adr/013-agents-md-delivery.md); [ADR 014](../adr/014-open-tier-for-any-ucp-agent.md), spike [S21](../spikes/S21-open-codi-handler.md); Q-AGENTS-MD-B, Q-AGENTS-MD-CACHE; Q-SHOP-MANUAL, Q-PCD, Q-ALLOWLIST, Q-SHOP-MULTIAPP-HMAC, Q-UNINSTALL-SKEW, Q-CLIENT-ID-CONFIG, Q-EXCHANGE-429, Q-REFRESH-ROTATION, Q-PEY-KEY-FORMAT, Q-PEY-NOT-CONFIGURED-RESEND; [ADR 010](../adr/010-live-pey-outside-prod-by-opt-in.md) |

The merchant installs the app from a custom install link, connects their own Pey key, sets up the manual payment
method, proves it works with a $0.01 self-test, publishes a CoDi section in the store's `agents.md`, and then
watches charges. The merchant-facing guide (requirements, install link, the four steps, troubleshooting) is the
[README](../../README.md#for-merchants).

## Screenshots

Local renders, not captures from Shopify Admin: `scripts/screenshot_app_home.py` renders the real page
(`app_home.render_page`) for fake `Shops` rows (shop `tienda-demo`, key ending `a1b2`, a placeholder host), loads
Polaris web components from Shopify's CDN and replaces App Bridge with a two-line `window.shopify` stub (App Bridge
runs only inside Admin). So there is no admin frame and no title bar (`s-page heading` shows there), and the buttons
are not wired. Rerun the script after changing the page.

| State | Image |
|-------|-------|
| 1. Nothing saved | ![Sin conectar](../img/admin-1-sin-conectar.png) |
| 2. Key saved, not yet verified | ![Llave guardada](../img/admin-2-llave-guardada.png) |
| 3. Key and webhook secret saved | ![Webhook listo](../img/admin-3-webhook-listo.png) |
| 4. $0.01 self-test passed (key verified; before the UI standard, so it shows the old *Conectado* badge) | ![Prueba completada](../img/admin-4-prueba-pagada.png) |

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
ship as the app home's first two numbered sections, *1 · Conecta tu llave* and *2 · Webhook* (PR #12; split and
numbered in feat/ui-polish), each with its own save button:

1. *Llave de API de pey*: a password field. Pey allows **one webhook URL per API key** (checked Dec 2), so the copy
   asks for a key made only for this store, separate from any other integration.
2. *Webhook*: shows `https://{APP_HOST}/pey/webhooks/{shopKey}` (`APP_HOST` = the request's API Gateway domain)
   with the steps "portal.pey.mx → Desarrollador → ⚙ en tu llave → URL del Webhook", a **Copiar** button
   (`navigator.clipboard.writeText`, then the App Bridge toast "URL copiada"; if the browser refuses, an error
   toast asks to select and copy it by hand), plus a password field for the webhook secret (`whsec_…`).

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
  The app-home role may `Encrypt` the Pey attributes; it may `Decrypt` only `peyApiKey` (for the $0.01
  self-test, step 5), never `peyWebhookSecret`.
- **Response and page.** 200 `{keyStatus, secretStatus}`: the copy strings below, never a secret. The page shows the
  same strings on load as subdued text under each heading. A saved step (verified or not) shows a success badge
  **Listo** and folds its detail (`s-box display="none"`) behind one tertiary button (*Cambiar llave*, *Ver URL y
  cambiar secreto*); an unsaved step shows its detail with its one primary button. Each section's button sends only
  its own field (`{apiKey}` or `{webhookSecret}`); the response updates both steps. Section 3 shows the self-test
  status badge from the [UI standard](../glossary.md#ui-standard) (`app_home.SELF_TEST_LABELS`), with a spinner
  while pending, and folds behind *Repetir prueba* once it has passed (on load and when the poll returns `passed`). Logs: `shop.pey_configured` (booleans only) or `shop.pey_setup_refused` (a code).

**Orders before the key exists.** The worker's `push_charge` moves the charge to `FAILED` with error
`pey_not_configured` (a warning log, no push intent, no SQS retry, no DLQ). After the key is saved, new orders push
normally; the `FAILED` charge stays `FAILED` and the merchant charges that order by hand until a resend exists
(Q-PEY-NOT-CONFIGURED-RESEND).
3. *Método de pago manual*: instructions with the exact name and a "Ya lo creé" checkbox. The first real order
   confirms it.
4. *Bloque en la página de agradecimiento*: link to the checkout editor.
5. *Prueba de $0.01* (PR #22, shown as section *3 · Prueba de $0.01*; see the section below): the merchant enters **their own** phone; we send $0.01 with
   their key, poll Pey until it's paid, and show **Pagado** with the seconds it took. Catches `INVALID_STATE` (CoDi not
   enabled) before go-live. In prod, real amounts are allowed only after this passes.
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
| Self-test push never paid | `EXPIRED` after 390 s; in prod real amounts stay blocked (see *Prueba de $0.01*) |
| Merchant names the manual method differently | Orders aren't detected until `manualMethodName` matches |
| Store outside the maintainer's org | Needs the IP allowlist (Q-ALLOWLIST) and protected customer data approval (Q-PCD) |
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
| AC22 | — | `cdk synth` | the app-home role may `kms:Encrypt` `peyApiKey`/`peyWebhookSecret` and has no `kms:Decrypt` for `peyWebhookSecret` (`peyApiKey` since the self-test, AC37); route `POST /app/api/pey` exists |
| AC23 | `-c peyLive=true` on dev without `codiTestPhone` | `cdk synth` | fails; with a phone, worker and app home get `PEY_LIVE=1` + `CODI_TEST_PHONE`, the 0.01 MXN cap stays; prod ignores `peyLive` (ADR 010) |

## *Prueba de $0.01* (step 5, US-05)

**User story.** As a merchant, I send myself a $0.01 CoDi request with my own Pey key before real sales, so a key
without CoDi (or a wrong setup) fails on me, not on a buyer.

**Routes** (app home, authenticated exactly like `POST /app/api/pey`: bearer ID token, same claim checks; a request
without the bearer header → 405):

- `POST /app/api/self-test` `{phone}` starts one. Order of checks: phone normalizes to 10 digits (else 400); shop
  `ACTIVE` with a saved `peyApiKey` (else 409); a test still `PENDING` before its deadline → 200 with its pending
  status and **no new push**. `POST` never polls Pey: a poll's retries could use up the 25 s Lambda before the push
  (readiness N1, Dec 12). A `PENDING` test past its deadline is claimed over. Its CoDi request has already expired
  at the bank, and the page's `GET` polls a live one; build the shop's client with `worker.pey_client(shop)` (so the
  dev simulator, the `peyLive` opt-in, the 0.01 MXN cap and the allowed-phone guard apply unchanged; a guard
  refusal → 409); claim the slot with **one conditional `UpdateItem`** (below); then `POST /codi/pn` for
  `0.01`, concept `Prueba AR2P`, `numRef` from `Shops.numRefSeq` (same counter as charges, bumped in the claim),
  expiration 360 s, `metadata {chargeId: selftest_<hex>, shop, ref: "selftest"}`.
- `GET /app/api/self-test` reports the status. While `PENDING` with a transaction id, it polls Pey with
  `GET /transaction/{id}` (a read; no webhook path for the self-test): `PAID` for 0.01 → `PASSED`. Past the
  deadline (start + 360 s + 30 s) still unpaid → `EXPIRED`. The page polls every 3 s while pending.

**The claim** (`Shops` row, conditional on `status = ACTIVE`, `peyApiKey` present, no `PENDING` test before its
deadline, and ≤ 5 starts in the Mexico City (UTC−6) day): sets `selfTestId`, `selfTestStatus = PENDING`,
`selfTestStartedAt`, `selfTestDeadline` (epoch s), `selfTestDay`, `selfTestStarts`; removes the previous
`selfTestTxnId`, `selfTestError`, `selfTestSecondsToPaid`; `ADD numRefSeq 1`. Two concurrent clicks: one wins, the
other sees the pending test. A sixth start that day → 429. Failed and expired attempts count.

**Outcomes of the push.** Accepted → `selfTestTxnId` stored (conditional on the same `selfTestId`). Pey
`INVALID_STATE` → `FAILED` (`INVALID_STATE`). Pey 401/403 → `FAILED` (`key_rejected`). Retryable (429/503 after
the client's own retries) → `FAILED` (`pey_unavailable`; Pey rejected it, nothing was sent). Other Pey 4xx →
`FAILED` (`push_refused`). **Outcome unknown** (`PeyOutcomeUnknown`, ADR 005) → stays `PENDING` without a
transaction id: never resent; at the deadline it becomes `EXPIRED` and the merchant may start a new one (a push
that did go out is a $0.01 request to their own phone, paid into their own account).

**Passing** (`PENDING` → `PASSED`, conditional on `selfTestId` + `PENDING`, so two polls write once): sets
`selfTestPassedAt` (epoch s) and `selfTestSecondsToPaid` (our clock: start → the poll that saw `PAID`, so up to
3 s late; Pey's `datePaid` unit is undocumented). Re-running after a pass is allowed and never clears
`selfTestPassedAt`. Saving a **new** Pey key resets the test (all `selfTest*` but the daily count): the pass
proves that key, and a test in flight under the old key can no longer pass.

**Never stored:** the phone (not even encrypted). Logs carry `mask_phone()` only: `shop.self_test_started`,
`shop.self_test_passed`, `shop.self_test_failed`, `shop.self_test_expired`, `shop.self_test_uncertain`,
`shop.self_test_superseded`, `shop.self_test_poll_failed`.

**The gate** (`payment.self_test_blocks`): **only when `STAGE == "prod"`**, a shop without `selfTestPassedAt`
can't be charged more than 0.01 MXN. Shopify path: `push_charge` moves the charge `CREATED → FAILED` with error
`self_test_required` before any client is built or any push intent claimed. UCP path: `complete` refuses with
`store_not_configured` (unrecoverable) before the draft is completed, so no order and no push. Outside prod there
is no gate: the client is capped at 0.01 MXN (`peyLive`, ADR 010) or talks to a Pey double that moves no money
(ADR 011).

**Pey's webhook for the self-test payment** arrives at `/pey/webhooks/{shopKey}` like any other: a
`selftest_…` `chargeId` is answered 200 and not queued (it matches no charge; queueing it would retry into the DLQ).

### Acceptance criteria (self-test)

| # | Given | When | Then |
|---|-------|------|------|
| AC24 | an `ACTIVE` shop with a key, a valid bearer token, phone `0000000000` | `POST /app/api/self-test` | one `POST /codi/pn` for `0.01` with the shop's client; the row is `PENDING` with `selfTestTxnId`; 200 "Revisa tu celular → Aprueba en tu banco → Listo"; the phone is nowhere in the row or the logs (masked only) |
| AC25 | AC24 | `POST` again (double click), or two in a row | no second push; 200 pending |
| AC26 | a pending test that Pey reports `PAID` | `GET` twice | one `PENDING → PASSED` write; `selfTestPassedAt`, `selfTestSecondsToPaid`; "Cobro de $0.01 MXN recibido en N s." |
| AC27 | Pey answers `INVALID_STATE` | `POST` | `FAILED`; "Tu cuenta CoDi aún no está activa en pey…"; Pey's message never shown |
| AC28 | the push outcome is unknown | `POST`, then `GET` | stays `PENDING`, one push, no resend; past the deadline `GET` → `EXPIRED`, and a new `POST` may start |
| AC29 | 5 starts today | a 6th `POST` | 429, no push |
| AC30 | a bad phone, no key, or an inactive shop | `POST` | 400 / 409 / 409, no push, no write |
| AC31 | a bad ID token, or no bearer header | `POST`/`GET` | 401 / 405 |
| AC32 | `STAGE=prod`, no `selfTestPassedAt`, an order > 0.01 MXN | `orders/create` job (any deliveries) | `FAILED (self_test_required)`, no push intent, no Pey call; with a pass, or for 0.01, it pushes |
| AC33 | `STAGE=prod`, no pass | UCP `complete` | `store_not_configured`, draft not completed, no push |
| AC34 | `STAGE≠prod`, no pass | an order | pushes as before (no gate) |
| AC35 | a pass, or a test in flight, then a new key saved | `GET`, the page, a poll that sees `PAID` | status `none`, no pass (gate closed again in prod); daily count kept; a secret-only save keeps the pass |
| AC38 | a pending test whose poll answers 401/403/404 | `GET` before / after the deadline | `PENDING` / `EXPIRED` (`poll_failed`), then a new `POST` starts; a retryable error (503, network) stays `PENDING` even past the deadline |
| AC36 | Pey's webhook for a `selftest_…` charge | `POST /pey/webhooks/{shopKey}` | 200, nothing queued |
| AC37 | — | `cdk synth` | app home may `kms:Decrypt` `peyApiKey` (still never `peyWebhookSecret`); routes `GET`/`POST /app/api/self-test`; same Pey env as the worker |

### Edge cases (self-test)

| Case | What happens |
|------|--------------|
| Double click / two tabs | The conditional claim lets one push; the other gets the pending status |
| Merchant never approves | `EXPIRED` after 390 s; they can send another (cap 5 per day) |
| Pey times out on the push | `PENDING` with no transaction id until the deadline, then `EXPIRED`; never resent (ADR 005) |
| Poll fails, retryable (Pey 429/5xx, network) | Stays `PENDING`, even past the deadline: the next poll retries and Pey's answer decides |
| Poll fails, permanent (401/403/404: key revoked or rotated, unknown id) | `PENDING` until the deadline, then `EXPIRED` (`selfTestError = poll_failed`), so a new `POST` can start (it then shows the push's own error, e.g. "pey rechazó la llave…") |
| Shop uninstalled | `GET` and `POST` → 409 "Abre la app de nuevo…"; no Pey call |
| Paid after the deadline | If a poll sees `PAID` before marking `EXPIRED`, it passes; once `EXPIRED`, a late payment is ignored (it's $0.01 to themselves) |
| Phone not 10 digits | 400 "Escribe tu celular de 10 dígitos." |
| Dev without `peyLive` or a Pey double | The client's live guard refuses → 409 "La prueba no está disponible en este entorno." |
| Dev with `peyLive` and a phone other than `CODI_TEST_PHONE` | The client's phone guard refuses → `FAILED` "Ese número no puede recibir la prueba en este entorno." |
| New key saved (pass or test in flight) | The test is reset: `selfTestPassedAt`, `selfTestStatus`, `selfTestId`, `selfTestTxnId`, `selfTestError`, `selfTestSecondsToPaid` removed (the page shows no result; prod blocks real amounts again). A test pushed with the old key can't pass: its id is gone, so its poll never runs and a push that returns mid-swap stores nothing (`shop.self_test_superseded`). `selfTestDay` / `selfTestStarts` stay, so the daily cap holds. A secret-only save keeps everything |

### Copy (self-test, exact strings)

| Where | Text |
|-------|------|
| Section heading | 3 · Prueba de $0.01 |
| Step text | Te enviamos un cobro de $0.01 MXN con tu propia llave. Apruébalo en tu app bancaria. |
| Step note (subdued) | Las ventas reales se activan cuando la prueba se completa. |
| Status badge (label · tone) | none: no badge · `pending`: Esperando aprobación · info, with a spinner · `passed`: Pagado · success · `expired`: Expiró · warning · `failed`: No se pudo cobrar · critical |
| Fold button after a pass | Repetir prueba |
| Phone field | Tu celular (10 dígitos) |
| Button (primary) | Enviar prueba de $0.01 MXN |
| Pending (status text) | Revisa tu celular → Aprueba en tu banco → Listo |
| Passed (status text) | Cobro de $0.01 MXN recibido en {n} s. |
| Expired | La prueba venció sin aprobarse. Envía otra. |
| Failed: `INVALID_STATE` | Tu cuenta CoDi aún no está activa en pey. Actívala en portal.pey.mx y vuelve a intentar. |
| Failed: key rejected | pey rechazó la llave. Revisa que esté activa y cópiala de nuevo. |
| Failed: Pey unavailable | No pudimos enviar la prueba: pey no respondió. Intenta de nuevo en unos minutos. |
| Failed: guard (non-prod phone) | Ese número no puede recibir la prueba en este entorno. |
| Failed: other | pey no aceptó la prueba. Revisa tu número e intenta de nuevo. |
| Error: bad phone | Escribe tu celular de 10 dígitos. |
| Error: no key | Primero guarda tu llave de API de pey (paso 1). |
| Error: daily cap | Ya enviaste 5 pruebas hoy. Intenta de nuevo mañana. |
| Error: not available here | La prueba no está disponible en este entorno. |
| Error: network / unknown | No pudimos enviar la prueba. Intenta de nuevo. |

## *Hazte visible para agentes* (section 4, US-07)

**Why.** Shopify gives every store a zero-install agent surface: `/.well-known/ucp`, an MCP endpoint and `/agents.md`
(spike S19 in the `ar2p` repo). Its profile can't list our handler, so agents don't learn the store takes CoDi. A
theme file `templates/agents.md.liquid` replaces Shopify's managed `/agents.md` (and `/llms.txt`, `/llms-full.txt`);
it renders with only `request` and `agents` in scope, and an app can't inject into it, so the merchant pastes it
([ADR 013](../adr/013-agents-md-delivery.md); one-click write assessed there, not built).

**The template** (`agents_md.template(ucp_profile_url)`, pure): Shopify's documented default built from the `agents`
object (store name and URL, UCP discovery, MCP endpoint, UCP versions, read-only browsing, sitemap, currency), then our
section between `<!-- ar2p:start -->` and `<!-- ar2p:end -->`: *## Pagar con CoDi (AR2P)*, in Spanish plus one English
paragraph for agents. It says (a) any agent can build the cart on the store's own UCP/MCP endpoint and give the
shopper `continue_url`, where they pick "Pagar con CoDi (pey)" and approve in their bank app; (b) agents with the AR2P
MCP server (`https://app.ar2p.dev/mcp`) can pay in-chat within the shopper's spending rules, with this shop's AR2P UCP
profile `https://{APP_HOST}/s/{shopKey}/ucp/profile` and handler `dev.ar2p.codi_push`. With the section 5 switch on
(`agentOpenEnabled`), the section is the **open variant** instead (`section(url, handler_id, open=True)`, same
markers): the REST steps any UCP agent follows to pay with CoDi itself (profile, optional `catalog/search`, create
`checkout-sessions`, `complete` with one `codi_phone` instrument whose `handler_id` is this shop's
`codi_push_{shop}`, poll every ~3 s until `completed` without completing again while `complete_in_progress`, tell the
buyer to approve in their bank app), plus "No compartas enlaces de pago", the `UCP-Agent` header, a line on the
per-order cap and per-phone limits (no numbers), and the `continue_url` hand-off as the alternative. The endpoint is
the profile URL with `/profile` replaced by `/v1`. The instrument JSON is the `ar2p` handler spec's step 4 shape. The
off variant is byte-for-byte the pre-S21 section. No PII, phones or secrets:
the file is public and cached. `agents_md.merge(existing, url)` inserts our section or replaces only what's between
the markers (twice = same output); `template` is `merge` over Shopify's default.

**The page.** Section 4 shows the explanation, the template in a read-only `s-text-area` with a **Copiar** button
(toast "Plantilla copiada"), three numbered steps (`s-ordered-list`) and one primary button, **Verificar**. On load
the page runs the check quietly: if our section is live, the step shows **Listo** and folds behind *Ver plantilla*.

**Verificar** (`GET /app/api/agents-md`, served by the existing `GET /app/{proxy+}` route; same bearer ID token and
claim checks as `POST /app/api/pey`; no bearer or not `GET` → 405; bad token → 401, no fetch): the server GETs
`https://{shop}/agents.md` with httpx (5 s timeout, follows up to 5 redirects to the primary domain, no credentials)
and answers 200 `{status, message}`, `Cache-Control: no-store`:

| Result | When | `status` |
|--------|------|----------|
| Listo | 200 and our section (marker to marker, whitespace and line endings normalized) equals the one for the shop's current `agentOpenEnabled` | `done` |
| Other version | 200 with our start marker, but the section differs (the switch changed since the paste, or an older template) | `outdated` |
| Storefront password | the final URL is `/password` (checked before the body) | `password` |
| Not there yet | 200 without the marker (Shopify's default, or the merchant's own file) | `missing` |
| Error | timeout, network error, any other status | `error` |

The handler loads the shop's row (`shop_tokens.get`) to build the expected section. On load, `outdated` shows its
message without a click. Nothing is stored; the result is recomputed each time. Log: `shop.agents_md_checked` with `result` only.

### Acceptance criteria (section 4)

| # | Given | When | Then |
|---|-------|------|------|
| AC39 | an installed shop | `GET /app` | section *4 · Hazte visible para agentes* with the template for this shop's `shopKey`, read-only, Copiar, 3 steps, one primary *Verificar* |
| AC40 | the store serves our section | `GET /app/api/agents-md` | 200 `done`, "Tu tienda ya les dice a los agentes que aceptas CoDi." |
| AC41 | a password-protected storefront | `GET /app/api/agents-md` | 200 `password` with the password message, even if that page contained the marker |
| AC42 | a bad ID token, a query `id_token`, or `POST` | `/app/api/agents-md` | 401 / 405 / 405, the storefront is never fetched |
| AC43 | a file with the merchant's own text and an old AR2P section | `merge` (once or twice) | the text outside the markers is unchanged; one AR2P section with the new URL |

### Edge cases (section 4)

| Case | What happens |
|------|--------------|
| The merchant switches themes | The new theme has Shopify's default; the page load check shows the step open again ("missing" after *Verificar*) |
| `agents.md.liquid` already exists | The copy says to replace its content (A can't merge in the editor); `merge` keeps foreign text for a future one-click write |
| Just saved, still the old file | Shopify caches `/agents.md`; "missing" says to wait a minute (Q-AGENTS-MD-CACHE) |
| Store has a custom primary domain | The myshopify URL redirects; we follow it (≤ 5 redirects) |
| `agentSalesEnabled` off | Our profile URL answers 404, so agents with the AR2P connector can't pay; (a), the link-out, still works |
| Liquid validator | The template validates (`templates`, theme context) with "Unknown object 'agents'" warnings: the validator's schema predates the object (Q-AGENTS-MD-CACHE) |

### Copy (section 4, exact strings)

| Where | Text |
|-------|------|
| Section heading | 4 · Hazte visible para agentes |
| Text | Los agentes de IA leen el archivo agents.md de tu tienda. Agrega esta plantilla para que sepan que aceptas Pagar con CoDi (pey). |
| Note (subdued) | La plantilla conserva lo que Shopify ya publica para agentes y agrega una sección de CoDi. Si cambias de tema, vuelve a agregarla. |
| Text area label | Plantilla agents.md.liquid |
| Copy button / toast / error toast | Copiar / Plantilla copiada / No pudimos copiar. Selecciona el texto y cópialo. |
| Step 1 | En tu admin, abre Tienda online → Temas → ⋯ en tu tema publicado → Editar código. |
| Step 2 | En Templates, elige Nuevo archivo, escribe agents.md.liquid, pega la plantilla y guarda. Si el archivo ya existe, reemplaza su contenido. |
| Step 3 | Vuelve aquí y presiona Verificar. |
| Button (primary) / fold button | Verificar / Ver plantilla |
| Badge when done (success) | Listo |
| `done` | Tu tienda ya les dice a los agentes que aceptas CoDi. |
| `missing` | Aún no encontramos la sección de CoDi en tu agents.md. Si acabas de guardarla, espera un minuto y vuelve a verificar. |
| `password` | Tu tienda tiene contraseña, así que los agentes no pueden leer tu agents.md. Quítala en Tienda online → Preferencias cuando abras tu tienda. |
| `error` / network | No pudimos revisar tu tienda. Intenta de nuevo. |
| `outdated` | Tu agents.md tiene otra versión de la sección de CoDi. Copia la plantilla de nuevo y guárdala. |

## *Cobros CoDi de cualquier agente* (section 5, S21)

**Why.** [ADR 014](../adr/014-open-tier-for-any-ucp-agent.md): any UCP agent, not only the AR2P platform, may
complete a checkout with the `codi_phone` instrument alone, but only on a shop that opted in, because the pushes go
out under the merchant's name and Pey key. Off by default.

**The page.** Section 5 holds one Polaris `s-switch` (label and `details` below), checked from the stored
`agentOpenEnabled` (`BOOL`; missing = off). If `agentSalesEnabled` isn't true, a subdued line says agent sales
aren't active yet. On change the page POSTs, shows the response `message` as a toast, puts the returned template into
section 4's text area, reopens section 4 with "Tu plantilla cambió: cópiala de nuevo en agents.md.liquid.", and on
any error reverts the switch and shows the error as an error toast.

**`POST /app/api/agent-open`** (Bearer-only like `POST /app/api/pey`; same ID-token and claim checks; not `POST`
or no bearer → 405; bad token → 401). Body `{"enabled": true|false}`: anything but a JSON bool → 400 `bad_body`,
nothing written. One conditional `update_item` on the `Shops` row, `SET agentOpenEnabled, agentOpenChangedAt`
(ISO), `ConditionExpression status = ACTIVE` (uninstalled or never installed → 409 `shop_not_active`, no row
created). Twice = same state (last write wins). 200 `{enabled, template, message}`: `template` is the full
`agents.md.liquid` for the new state. Log `shop.agent_open_changed` with `enabled` (and `shop`);
`shop.agent_open_refused` on 409. Existing grants (Shops `GetItem`/`UpdateItem`) cover it.

### Acceptance criteria (section 5)

| # | Given | When | Then |
|---|-------|------|------|
| AC44 | an installed shop that never opted in | `GET /app` | section 5 with the switch off; the agents.md template is the pre-S21 section |
| AC45 | an installed shop | `POST /app/api/agent-open` `{"enabled": true}` | `agentOpenEnabled = true`, `agentOpenChangedAt` set; 200 with the open-variant template; the page renders the switch on |
| AC46 | the switch on | `POST` `{"enabled": false}` | `agentOpenEnabled = false`; the template is the pre-S21 one again |
| AC47 | a non-bool `enabled`, `GET`, a query `id_token`, or an uninstalled shop | `/app/api/agent-open` | 400 / 405 / 405 / 409, nothing written |
| AC48 | the live agents.md has our section for the other switch state | `GET /app/api/agents-md` | 200 `outdated` |

### Copy (section 5, exact strings)

| Where | Text |
|-------|------|
| Section heading | 5 · Cobros CoDi de cualquier agente |
| Switch label | Permitir que cualquier agente compatible con UCP envíe solicitudes de cobro CoDi |
| Switch details | El comprador aprueba cada pago en su banco y aplican límites: un tope por pedido y un máximo de solicitudes por celular. |
| Note when agent sales are off (subdued) | Las ventas con agentes aún no están activas en esta tienda. |
| Toast: on / off | Cobros CoDi de cualquier agente activados. / Cobros CoDi de cualquier agente desactivados. |
| Section 4 status after a change | Tu plantilla cambió: cópiala de nuevo en agents.md.liquid. |
| Error: not a bool (400) | Indica si quieres activar o desactivar los cobros de cualquier agente. |
| Error: shop not active (409) / network | Abre la app de nuevo desde tu admin de Shopify. / No pudimos guardar. Intenta de nuevo. |

## Copy (exact strings)

| Where | Text |
|-------|------|
| Section 1 heading | 1 · Conecta tu llave |
| Section 1 text | Crea en portal.pey.mx una llave de API solo para esta tienda y pégala aquí. |
| Section 1 note (subdued) | pey permite una URL de webhook por llave: no uses la de otra integración. |
| Key field | Llave de API de pey |
| Section 1 button (primary) / fold button | Guardar llave / Cambiar llave |
| Section 2 heading | 2 · Webhook |
| Section 2 text | Copia esta URL y pégala en portal.pey.mx → Desarrollador → ⚙ en tu llave → URL del Webhook. |
| Copy button / toast / error toast | Copiar / URL copiada / No pudimos copiar. Selecciona la URL y cópiala. |
| Section 2 text after the URL | Luego pega aquí el secreto del webhook que te muestra pey. |
| Secret field | Secreto del webhook (whsec_…) |
| Section 2 button (primary) / fold button | Guardar secreto / Ver URL y cambiar secreto |
| Badge on a saved step (success) | Listo |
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
  the webhook URL, last 4 and "Secreto guardado" only, both steps folded with their "Listo" badge; 11 invalid bodies → 400 and no write; 9 bad ID tokens and a
  mismatched `?shop` → 401; a query `id_token` can't write (405); uninstalled / never installed → 409; logs never
  contain the key or secret; prod and dev with `PEY_LIVE=1` verify with `GET /transaction/api-key` against
  `https://pey.test` (200 → verified, 401/403 → 400, 404 → 503, nothing saved); dev without it makes no HTTP call.
- `tests/payment/test_payment.py`: no Pey key → one `FAILED (pey_not_configured)` transition across redeliveries,
  no push intent; a key saved later serves a new order while the old charge stays `FAILED`.
- `tests/test_app_home.py` (moto DynamoDB/KMS/Secrets Manager, respx for Shopify): first load exchanges and stores
  an encrypted expiring token (a blob won't decrypt under another shop); page shell and CSP per shop (the three
  numbered sections, every step open with no badge before any save, one primary button per step, the Copiar button); reload with a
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
- `tests/test_self_test.py` (moto DynamoDB/KMS/Secrets Manager, respx against `https://pey.test`, the real
  `worker.pey_client`): one 0.01 push with concept `Prueba AR2P` and a `selftest_` chargeId, the phone nowhere in
  the row; double click and racing claims → one push; `PAID` polled twice → one `PASSED` write; `PAID` for
  another amount isn't a pass; `INVALID_STATE` / 401 / other 4xx → our Spanish copy, never Pey's; outcome unknown
  → stays pending, never resent, expires at the deadline and a new one may start; unpaid past the deadline →
  `EXPIRED` after one last poll; a retryable poll failure (503, network) stays pending even past the deadline; a
  permanent one (401/403/404) waits for the deadline, then `EXPIRED` and a new start works; a new key resets the
  test (status `none` on `GET` and the page, the daily count kept), an old-key test can't pass after the swap, and
  a swap during the push is logged, not a 500; the page shows the "Pagado" badge (and folds the step) only after a pass, "Esperando aprobación" with a spinner while pending; a table-driven test maps every self-test status to its label and tone; `GET` on an uninstalled shop → 409; 6th start of the day → 429, yesterday's count
  resets; 6 bad phones → 400 and nothing written; no key / uninstalled → 409; dev without a double or opt-in →
  409 by the client's guard; a phone other than `CODI_TEST_PHONE` outside prod → refused before sending; prod
  sends the shop's own decrypted key; 9 bad ID tokens → 401; a query `id_token` can't start or poll (405); a
  secret-only save keeps the pass; the page shows step 5 and the stored status; logs mask the
  phone.
- `tests/payment/test_payment.py`: prod without a pass → `FAILED (self_test_required)` once across
  redeliveries, no push intent, and a new order pushes after a pass; prod allows 0.01 without a pass; no gate on
  dev or without `STAGE`. `tests/ucp/test_checkouts.py`: prod without a pass → `store_not_configured`, no draft
  completion, no push; with a pass it pushes. `tests/payment/test_pey_webhooks.py`: a `selftest_` payment is
  acked and not queued. `infra/tests/test_app_stack.py`: app home may Decrypt `peyApiKey` (never
  `peyWebhookSecret`), the self-test routes, timeout 25 s, the worker's Pey env (cap, double, opt-in).
- `tests/test_agents_md.py` (respx for the storefront, moto for the page): the template references every `agents`
  property and no other global, carries the marker pair once, the shop's profile URL, the handler and the MCP URL,
  and no phone- or secret-shaped text; `merge` is idempotent, replaces only our section and keeps foreign text, and
  appends when there are no markers; `GET /app/api/agents-md` → `done` / `missing` / `password` (redirect to
  `/password`, even with the marker on that page) / `error` (timeout, 503, 404), follows a primary-domain redirect;
  9 bad ID tokens → 401 and a query token or `POST` → 405, with no fetch; the page shows section 4 with this shop's
  `shopKey`. `tests/test_app_home.py`: four numbered sections, four primary buttons.
- S21 (`tests/test_agents_md.py`): the off variant equals a verbatim snapshot of the pre-S21 section; the open
  variant has the profile URL, the `/v1` catalog, create, complete and get routes, `dev.ar2p.codi_push`, the handler
  id, `codi_phone`, `complete_in_progress`, the `UCP-Agent` line, `continue_url` and "no compartas enlaces de pago",
  no 10-digit number and no Liquid tag; its complete JSON parses into one instrument of the handler spec's shape;
  `merge` switches variants both ways and is idempotent; `check` → `done` / `outdated` for all four (stored, pasted)
  combinations, `done` with CRLF and trailing spaces, `missing` for either flag. (`tests/test_app_home.py`): section
  5 renders off by default with the agent-sales note; `POST true` stores `BOOL true` + `agentOpenChangedAt`, returns
  the open template, twice → same, the page renders it checked; `POST false` returns the pre-S21 template; 5
  non-bool bodies → 400 and nothing written; `GET` or a query token → 405; unknown or uninstalled shop → 409 and no
  row created.
- Planned: pending charges on uninstall (E10). UI copy checked against this doc.
