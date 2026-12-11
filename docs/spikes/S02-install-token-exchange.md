# S2: install, token exchange and app home on Lambda

Dec 1, 2026. Offline half done by the agent (PR `feat/install-token-exchange`).

**Live status (Dec 8):** the install works. `AR2PCheckoutApp-dev` is deployed, the app was installed on the dev store
`ar2p-demo-mx` on Dec 2 from the repo's `shopify.app.toml` (PR #10), the embedded app home loads and the shop is saved
with its tokens. Not recorded: the uninstall/reinstall timing (Q-UNINSTALL-SKEW) and refresh rotation
(Q-REFRESH-ROTATION).

## Question

Can a Python Lambda behind API Gateway be a Shopify embedded app with managed install: verify the App Bridge ID
token, get an offline Admin API token by token exchange, keep it KMS-encrypted per shop, serve the app home with
the right CSP, and forget the shop on `app/uninstalled`? Does `2026-10` hand out expiring offline tokens?

## What I verified offline

| Claim | How |
|-------|-----|
| `shopifyapp` 1.1.0 covers ID-token verify, token exchange, refresh and the patch-ID-token page | Read the installed package: `ShopifyApp.verify_app_home_req`, `exchange_using_token_exchange`, `refresh_token_exchanged_access_token`, `app_home_patch_id_token`. The module-level names are `token_exchange` / `refresh_access_token`, not the ones the original plan listed. |
| What `verify_app_home_req` checks | Source: HS256 only (so `alg: none` fails), 10 s leeway on `exp`/`nbf`, `aud` = client id. It does **not** require `exp`/`nbf`, compare `iss` with `dest`, check `dest` is a myshopify domain, or compare the `shop` query param. `app_home.py` adds those four. |
| ID-token rules | shopify.dev "ID tokens" (Dec 1): HS256 with the client secret; `exp` future, `nbf` past, `aud` = client id, `iss` and `dest` hostnames match; 401 before calling the token endpoint. Tokens live 1 minute. |
| Token exchange request | shopify.dev "Access tokens": `grant_type=urn:ietf:params:oauth:grant-type:token-exchange`, `subject_token_type=…:id_token`, `requested_token_type=urn:shopify:params:oauth:token-type:offline-access-token`, `expiring=1`. Test `test_first_load_exchanges_and_stores_encrypted_expiring_token` asserts the body. |
| **Expiring offline tokens are required for us** | shopify.dev "Access tokens": "All apps created on or after December 1, 2026 must use expiring offline access tokens." Our app instances are created on/after today, so we always request `expiring=1`. Lifetimes: access token 1 h (`expires_in` 3600), refresh token 90 days. |
| Concurrent exchanges are safe | Same page: a new exchange retires the previous expiring offline token, but the retired one "stays valid until its `expires_in` duration ends". Refresh: the presented refresh token stays usable until the new one is used (or 30 days). So last-writer-wins on the Shops row never leaves a dead token. |
| App Bridge + Polaris tags | shopify.dev "Versioning for web components" (Dec 1): `<meta name="shopify-api-key">`, `https://cdn.shopify.com/shopifycloud/app-bridge.js` (unversioned), `https://cdn.shopify.com/shopifycloud/polaris-1.js` (stable Polaris 1 channel). Both URLs return 200. |
| CSP | `verify_app_home_req` returns `Content-Security-Policy: frame-ancestors https://{shop}.myshopify.com https://admin.shopify.com;` for document requests; we pass it through (`test_page_shell_and_csp`, `test_csp_names_the_token_shop_not_another`). |
| Managed install TOML | shopify.dev "App configuration": `embedded = true`, `application_url`, `[access_scopes] scopes`, and `use_legacy_install_flow` omitted or `false` = managed install. |
| Polaris markup | `s-page heading`, `s-section heading`, `s-paragraph` are in the App Home component catalog. The toolkit's validator couldn't run locally (missing `typescript`), so the markup is checked by reading the catalog only. |

## Decisions

1. **Direct KMS `Encrypt`/`Decrypt` with the stage CMK**, encryption context `{shop, attr}` (attribute name; same contract as the payment branch's `shops.py`), not a local data
   key. Every per-shop secret is far under KMS's 4 KB limit, and it needs no crypto library. A blob copied to
   another shop or attribute fails to decrypt (tested). The key policy lets only the app-home role use the key, and
   only with both context keys present. Docs that say "envelope-encrypted" should say "KMS-encrypted".
2. **Exchange only when needed**: no row, not `ACTIVE`, or the token expires within 5 minutes. Otherwise a page
   load does no Shopify call.
3. **`app/uninstalled` is applied in the webhook Lambda**, after HMAC and dedupe, with one conditional
   `UpdateItem`: `status = UNINSTALLED`, `uninstalledAt`, and `accessToken`, `refreshToken`, `peyApiKey`,
   `peyWebhookSecret` removed. `shopKey`, `createdAt` and settings stay, so a reinstall keeps its Pey webhook URL.
   It still enqueues the message for the worker (cancel pending charges, E10). If the write fails: 500 and the
   dedupe lease is released, so Shopify's retry applies it.
4. **Reinstall guard**: the uninstall applies only if `installedAt ≤ X-Shopify-Triggered-At + 60 s`, so a late
   uninstall from a previous install can't wipe a reinstall's tokens. 60 s absorbs clock skew; an uninstall and
   reinstall within the same minute is the remaining gap (Q-UNINSTALL-SKEW).
5. **Background refresh** (`shop_tokens.access_token`) refreshes with the stored refresh token when the access token is
   within 5 minutes of expiry, and writes the rotation only while the shop is still `ACTIVE`.

## Manual steps for the maintainer (install done Dec 2; kept for a fresh store)

Prerequisite: S2–S4 step 0 in `S02-S04-steps.md` (CLI login, app `AR2P Checkout Dev`, dev store, `shopify app
config link`). Never paste the client secret on a command line; read it with `read -rs`.

1. Create the client secret in Secrets Manager if S2 webhooks didn't already (`S02-S04-steps.md` §S2.1).
2. Deploy dev with the public client id from Dev Dashboard → `AR2P Checkout Dev` → Settings:
   `cd infra && npx aws-cdk@2 deploy -c stage=dev -c shopifyClientId=<client id>`. Note `AppHomeUrl` and
   `ShopifyWebhooksUrl`.
3. In `shopify.app.toml`:
   - `application_url = "<AppHomeUrl>"` (ends in `/app`), `embedded = true`
   - `[access_scopes] scopes = "read_orders,write_orders,read_products,write_draft_orders,read_shipping"` and no
     `use_legacy_install_flow` (or `= false`)
   - `[auth] redirect_urls = ["<API base>/auth/callback"]` (unused with managed install, but required)
   - `[build] automatically_update_urls_on_dev = false` so `shopify app dev` doesn't rewrite the URL
   - webhook subscriptions as in `S02-S04-steps.md` §0.6, including `app/uninstalled`
4. `shopify app config validate`, then `shopify app deploy`.
5. Install on the dev store (Dev Dashboard → Installs, or open the app from the store admin). Expect:
   - the admin shows "AR2P Checkout" with the "Configura AR2P Checkout" card, inside the Shopify admin frame;
   - CloudWatch `/aws/lambda/…AppHomeFunction…`: `"event":"shop.installed"` with `"expiring":true`. If you see a
     `302` to `/auth/patch-id-token` followed by a 200, that's the normal bounce.
6. Check the row (values are ciphertext; don't decrypt on the command line):
   `aws dynamodb get-item --table-name <Shops> --key '{"shop":{"S":"<store>.myshopify.com"}}' --projection-expression "#s,shopKey,tokenExpiresAt,refreshTokenExpiresAt,scopes,installedAt" --expression-attribute-names '{"#s":"status"}'`.
   **Record**: `tokenExpiresAt` ≈ now + 1 h, `refreshTokenExpiresAt` ≈ now + 90 days, `scopes` as requested.
7. Reload the app twice within the hour. Expect no new `shop.installed` (no exchange).
8. Browser devtools on the app iframe: response header `Content-Security-Policy: frame-ancestors
   https://<store>.myshopify.com https://admin.shopify.com;`. Open `<AppHomeUrl>` directly in a tab: expect a
   302 to `/auth/patch-id-token` and no page (no token outside the admin).
9. Uninstall from the store admin. Expect `"event":"shop.uninstalled","applied":true` in the webhooks Lambda log,
   and the row with `status = UNINSTALLED` and no `accessToken`/`refreshToken`.
10. Reinstall. Expect `ACTIVE` again with the **same** `shopKey`.
11. **Record** in this file: the exact `expires_in` / `refresh_token_expires_in` seen, whether the first load
    needed the bounce, the Lambda durations (cold and warm), and any TOML key the CLI rejected.

## Open questions

| ID | Question | Default until answered |
|----|----------|------------------------|
| Q-UNINSTALL-SKEW | Uninstall + reinstall inside 60 s: the late uninstall would wipe the new tokens. Real risk? | 60 s tolerance; the merchant reopening the app re-exchanges, but the Pey key would need re-entering |
| Q-CLIENT-ID-CONFIG | The client id comes from CDK context `shopifyClientId`. With one app instance per pilot (Q-SHOP-MULTIAPP-HMAC) it must become a map keyed by `Shops.clientId`. | One app, one context value |
| Q-EXCHANGE-429 | `shopifyapp` sleeps `Retry-After` on a 429 inside the request; a long value hits the 10 s Lambda timeout. | Accept; the merchant reloads |
| Q-UNINSTALLED-WEBHOOKS | "Webhooks for an uninstalled shop are ignored" is the worker's job (it reads `Shops.status`); not in this PR. | Worker PR |
| Q-CLIENT-SECRET-KMS (C12) | The client secret itself still uses the default `aws/secretsmanager` key. Unchanged here; the per-shop tokens use the CMK. | Default key |
