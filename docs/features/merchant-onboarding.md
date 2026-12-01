# Merchant install, onboarding and admin

| | |
|---|---|
| **Status** | planned |
| **Code** | planned: `app/ar2p_checkout/app_home/` (Jinja2 templates) |
| **Related** | [reference/shopify.md §1, §8, §9](../reference/shopify.md); [ADR 002](../adr/002-each-merchant-uses-its-own-pey-key.md); US-01 to US-06, US-30; Q-SHOP-MANUAL, Q-PCD, Q-ALLOWLIST, Q-SHOP-MULTIAPP-HMAC |

The merchant installs the app from a custom install link, connects their own Pey key, sets up the manual payment
method, proves it works with a $0.01 self-test, and then watches charges.

## Behavior

**Install.** Managed installation. On first load of `GET /app`, `verify_app_home_req` checks the ID token, token
exchange stores an expiring offline token (`accessToken`†, `refreshToken`†, `tokenExpiresAt`) and creates the `Shops`
row (`shopKey`, `status = ACTIVE`). Responses carry the headers `verify_app_home_req` returns (CSP
`frame-ancestors`).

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

**Uninstall** (`app/uninstalled`): tokens deleted, `status = UNINSTALLED`, webhooks for that shop ignored, pending
charges cancelled locally (E10).

## Edge cases

| Case | What happens |
|------|--------------|
| Invalid or revoked Pey key | `GET /transaction/api-key` fails; the key isn't saved |
| Self-test push never paid | Step 5 stays incomplete; real amounts stay blocked |
| Merchant names the manual method differently | Orders aren't detected until `manualMethodName` matches |
| Store outside Jose's org | Needs the IP allowlist (Q-ALLOWLIST) and protected customer data approval (Q-PCD) |
| Token expired | Refresh with `refresh_token_exchanged_access_token` before the call |

## Tests

Planned: ID-token verification (aud, exp, dest); token exchange and refresh with `respx`; key validation against
the Prism mock; self-test flow against the Pey simulator; uninstall (E10). UI copy checked against this doc.
