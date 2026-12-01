# Merchant install, onboarding and admin

| | |
|---|---|
| **Status** | Install by token exchange, app home skeleton, token refresh and `app/uninstalled`: shipped (PR #6, 2026-12-01). Onboarding wizard, Cobros, Requieren atención and Ajustes pages: planned. |
| **Code** | `app/ar2p_checkout/app_home.py` (`GET /app*`, `GET /auth/patch-id-token`), `app/ar2p_checkout/shop_tokens.py` (install, refresh, uninstall writes), `app/ar2p_checkout/shopify_webhooks.py` (`app/uninstalled`); spike [S02](../spikes/S02-install-token-exchange.md); pages planned |
| **Related** | [reference/shopify.md §1, §8, §9](../reference/shopify.md); [ADR 002](../adr/002-each-merchant-uses-its-own-pey-key.md); US-01 to US-06, US-30; Q-SHOP-MANUAL, Q-PCD, Q-ALLOWLIST, Q-SHOP-MULTIAPP-HMAC, Q-UNINSTALL-SKEW, Q-CLIENT-ID-CONFIG, Q-EXCHANGE-429, Q-REFRESH-ROTATION |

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
isn't stored (503; a reload starts over). The page is an HTML shell ("Configura AR2P Checkout") with App Bridge
and Polaris `polaris-1.js` from Shopify's CDN and the CSP `frame-ancestors https://{shop} https://admin.shopify.com`.

**Token refresh.** Background work (the worker, the UCP endpoint) gets Admin tokens only through
`shop_tokens.access_token(shop, app)`. It refreshes 5 minutes before expiry
(`refresh_token_exchanged_access_token`) and stores the new pair only over the pair it refreshed and only while the
shop is `ACTIVE`. A refusal no retry fixes (`invalid_grant`, `refresh_token_expired`, `invalid_client`) raises
`ShopNotActiveError`: the merchant must open the app again.

**Configuración inicial** (onboarding wizard with a progress bar; `Shops.onboardingStep`):

1. *Llave de API de pey*: paste field, validated with `GET /transaction/api-key` (moves no money). Stored
   KMS-encrypted; only the last 4 characters are shown.
2. *Webhook*: shows `https://{APP_HOST}/pey/webhooks/{shopKey}` with a copy button and steps ("portal.pey.mx →
   Desarrollador → ⚙ → Crear webhook"), plus a paste field for the webhook secret, stored KMS-encrypted.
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
| Invalid or revoked Pey key | `GET /transaction/api-key` fails; the key isn't saved |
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

## Tests

- `tests/test_app_home.py` (moto DynamoDB/KMS/Secrets Manager, respx for Shopify): first load exchanges and stores
  an encrypted expiring token (a blob won't decrypt under another shop); page shell and CSP per shop; reload with a
  fresh token skips the exchange; exchange retry is safe; 9 bad ID tokens → 401 and no exchange; `?shop` must match
  `dest`; document requests bounce to the patch page; reinstall keeps `shopKey`; logs never contain tokens or the
  secret; an exchange that began before an uninstall isn't stored; `access_token` fresh / refresh + rotation /
  refused after uninstall.
- `tests/test_shopify_webhooks.py`: uninstall twice → one effect; a late uninstall keeps the reinstall's tokens;
  unknown shop → no row; a failed write → 500 and the retry applies it.
- `infra/tests/test_app_stack.py`: the key policy grants each role only its attributes; the app-home role's
  DynamoDB and secret grants; the app-home routes exist.
- Planned: key validation against the Prism mock; self-test flow against the Pey simulator; pending charges on
  uninstall (E10). UI copy checked against this doc.
