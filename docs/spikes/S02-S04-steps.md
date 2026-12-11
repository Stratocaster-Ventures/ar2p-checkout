# S2–S4: manual steps for the maintainer (dev store + Shopify CLI)

Prepared Nov 30, 2026 by the agent.

**Status (Dec 8, from the repo history and docs):**

| Step | Done | Evidence / what's left |
|------|------|------------------------|
| 0. Dev store, CLI, app config | Yes (Dec 2) | Dev store `ar2p-demo-mx` in MXN, "Pagar con CoDi (pey)" created by hand, phone required; `shopify.app.toml` linked and released (PR #10); [reference/shopify.md](../reference/shopify.md) §2 |
| S2. Install, token exchange, webhook intake | Install yes (Dec 2) | `AR2PCheckoutApp-dev` deployed and the app installed on the dev store; the app home loads and the shop row has its tokens. The `shopify app webhook trigger` checks (steps 3–5) have no recorded result. Write-up: [S02-install-token-exchange.md](S02-install-token-exchange.md) (this replaces the planned `S02-shopifyapp-lambda.md`) |
| S3. Manual method → `orderMarkAsPaid` | No | No test order recorded yet, so the exact `paymentGatewayNames` string and a live `orderMarkAsPaid` are unverified (Q-SHOP-MANUAL stays open). The planned `S03-manual-payment-method.md` was never written; record results in this file's S3 section. The worker never calls `orderMarkAsPaid` twice, so step 5 no longer blocks anything (Q-SHOP-MARKPAID-TWICE, answered by the code) |
| S4. Draft orders | Offline only | [S04-draft-orders.md](S04-draft-orders.md): verified against the 2026-10 docs and validator; the live check is still pending |

They need the maintainer's Shopify login and the dev store.

The CLI commands and flags below come from shopify.dev "Shopify CLI → app" (`app config link`, `app config
validate`, `app deploy`, `app execute`, `app graphiql`, `app webhook trigger`). The GraphQL fields come from the
Admin API `2026-10` reference. Anything marked **(unverified)** wasn't in the docs I could read. Check it with
`shopify app graphiql` autocomplete before you rely on it.

Never paste the client secret on a command line or into a file in the repo. Read it with `read -rs` so it stays out
of shell history.

## 0. Once (≈ 15 min)

1. Run `shopify version`. If the CLI is missing, install it: `npm i -g @shopify/cli@latest`.
2. Run `shopify auth login`.
3. In the Dev Dashboard, open the app `AR2P Checkout Dev`. Note its client id. Keep the client secret in your
   password manager.
4. Set up the dev store:
   - Currency MXN.
   - 2–3 products priced from $1 to $649.
   - Settings → Payments → Manual payment methods → *Create custom payment method* named exactly
     `Pagar con CoDi (pey)`, with the details and instructions from [`docs/reference/shopify.md`](../reference/shopify.md) §4.
   - Settings → Checkout → phone **required**.
5. In the repo root (a fresh branch, e.g. `chore/shopify-app-config`), run `shopify app config link` and pick
   `AR2P Checkout Dev`. It writes `shopify.app.toml` (or `shopify.app.<name>.toml`).
6. Edit the generated TOML to match [`docs/reference/shopify.md`](../reference/shopify.md) §2:
   - `[access_scopes] scopes = "read_orders,write_orders,read_products,write_draft_orders,read_shipping"`
   - `[webhooks] api_version = "2026-10"`
   - Point **all** subscriptions (including `compliance_topics`) at `https://<api-id>.execute-api.<region>.amazonaws.com/shopify/webhooks`
     (the `ShopifyWebhooksUrl` output from step S2.2; fill it in after that deploy). One route handles every topic.
7. Run `shopify app config validate`. Fix any key the CLI rejects, and note the fix in the S2 write-up so
   `docs/reference/shopify.md` §2 can be updated.

## S2: `shopifyapp` on Lambda, webhook HMAC (this PR's half)

The app-home ID token and token exchange half needs the `app_home` Lambda, which hasn't been built yet. Run that
half when its PR lands. This part proves webhook intake against real Shopify signatures.

1. Create the client secret in Secrets Manager. It's a plain string, not JSON:
   ```sh
   read -rs SHOPIFY_CLIENT_SECRET   # paste, Enter
   printf %s "$SHOPIFY_CLIENT_SECRET" | aws secretsmanager create-secret \
     --name /dev/ar2p-checkout/shopify-client-secret --secret-string file:///dev/stdin
   ```
2. Deploy dev (your call, per CLAUDE.md): `cd infra && npx aws-cdk@2 deploy -c stage=dev`. Copy the
   `ShopifyWebhooksUrl` output.
3. Run a signed sample delivery from the CLI. The flag can come from the env, which keeps it out of shell history:
   ```sh
   SHOPIFY_FLAG_CLIENT_SECRET="$SHOPIFY_CLIENT_SECRET" shopify app webhook trigger \
     --topic orders/create --api-version 2026-10 --address "<ShopifyWebhooksUrl>"
   ```
   Expect 200, and a CloudWatch log line `"event":"webhook.queued"` in `/aws/lambda/...ShopifyWebhooks...`.
4. Run the same command with a wrong secret (`SHOPIFY_FLAG_CLIENT_SECRET=wrong`). Expect 401 and
   `"event":"webhook.signature_invalid"`.
5. Run it with `--topic customers/redact`, then `--topic shop/redact`. Expect 200 and queued.
6. Run `shopify app deploy` to push the TOML (scopes and subscriptions) to Shopify. Then install the app on the dev
   store from Dev Dashboard → Installs.
7. **Record:** response codes; whether `X-Shopify-Webhook-Id`, `X-Shopify-Event-Id` and `X-Shopify-API-Version`
   arrive as expected (they show in the queued message in SQS: `aws sqs receive-message`); and the Lambda duration
   (it must stay well under Shopify's 5 s).

## S3: manual payment method → `orderMarkAsPaid`

1. On the dev store storefront (use the storefront password if it asks), buy a $1 product. At payment, pick
   **Pagar con CoDi (pey)**. For the phone, use a fake test number such as `0000000000`. If checkout rejects it,
   use any obviously fake 10-digit number, never a real one.
2. Check that the `orders/create` webhook reached the Lambda (`webhook.queued` with `topic=orders/create`).
3. Read the order. Get the id from the admin URL `.../orders/<n>`:
   ```sh
   shopify app execute --store <dev-store>.myshopify.com --version 2026-10 --query '
   query($id: ID!) { order(id: $id) {
     id name paymentGatewayNames displayFinancialStatus cancelledAt phone
     totalOutstandingSet { shopMoney { amount currencyCode } }
     shippingAddress { phone } billingAddress { phone } customer { phone } } }' \
     --variables '{"id":"gid://shopify/Order/<n>"}'
   ```
   **Record:**
   - the exact `paymentGatewayNames` string (accents and parentheses), which answers Q-SHOP-MANUAL;
   - `displayFinancialStatus` (expected `PENDING`);
   - whether phone and address come back or are redacted (protected customer data, Q-PCD).
4. Mark the order paid:
   ```sh
   shopify app execute --store <dev-store>.myshopify.com --version 2026-10 --query '
   mutation($id: ID!) { orderMarkAsPaid(input: {id: $id}) {
     order { id displayFinancialStatus } userErrors { field message } } }' \
     --variables '{"id":"gid://shopify/Order/<n>"}'
   ```
   Expect `displayFinancialStatus: PAID` and empty `userErrors`. If it fails, record the error verbatim. The
   mutation needs `write_orders` plus the `mark_orders_as_paid` permission.
5. Run step 4 again on the same order. **Record** what a second `orderMarkAsPaid` returns: a userError, or a no-op?
   The worker's idempotency depends on it.
6. Cancel a second test order in the admin. Check that `orders/cancelled` reaches the Lambda.
7. Fallback if 4 fails: look up `orderCreateManualPayment` in GraphiQL (`shopify app graphiql`) and try it.

## S4: draft orders (agent path)

1. Get a variant id: `shopify app execute ... --query '{ productVariants(first: 3) { nodes { id title price } } }'`.
2. Create a draft order:
   ```sh
   shopify app execute --store <dev-store>.myshopify.com --version 2026-10 --query '
   mutation($input: DraftOrderInput!) { draftOrderCreate(input: $input) {
     draftOrder { id totalPriceSet { shopMoney { amount currencyCode } } }
     userErrors { field message } } }' --variables '{"input": {
       "lineItems": [{"variantId": "gid://shopify/ProductVariant/<v>", "quantity": 1}],
       "shippingLine": {"title": "Envío", "priceWithCurrency": {"amount": "50.00", "currencyCode": "MXN"}},
       "presentmentCurrencyCode": "MXN",
       "reserveInventoryUntil": "<now + 15 min, ISO 8601 UTC>",
       "email": "agent-test@example.com",
       "tags": ["ar2p-agent"] }}'
   ```
   `shippingLine.price` is deprecated in 2026-10. Use `priceWithCurrency`.
3. Read the totals breakdown. These fields are **(unverified)**, so check them in GraphiQL first:
   `subtotalPriceSet`, `totalTaxSet`, `totalShippingPriceSet`.
4. Complete it **without** `paymentPending`, which is deprecated in 2026-10:
   ```sh
   ... --query 'mutation($id: ID!) { draftOrderComplete(id: $id) {
     draftOrder { id order { id name displayFinancialStatus } } userErrors { field message } } }'
   ```
   (`draftOrder.order` is **(unverified)**.) **Record:**
   - whether the order is `PAID` straight away;
   - which gateway it shows;
   - whether totals, taxes and shipping match step 3.
5. Variant B: complete with `paymentGatewayId`. Find out where a manual method's gateway id comes from; the docs
   don't say. **Record** it, or "not found". Q-DRAFT needs a new default anyway, because `paymentPending` is
   deprecated.
6. Check the inventory reservation: does the variant's available quantity drop after step 2, and come back after
   `reserveInventoryUntil`?
7. Delete a leftover draft: `draftOrderDelete(input: {id})`. **(unverified)** shape, so check it in GraphiQL.

## After the spikes

- Update [`docs/open-questions.md`](../open-questions.md) rows Q-SHOP-MANUAL, Q-DRAFT and Q-PCD with what you found.
- Update `docs/reference/shopify.md` §2 if the TOML keys differed, and §5 if the draft-order flow changes.
