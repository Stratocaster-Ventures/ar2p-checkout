# Run your own AR2P Checkout

How to deploy this Shopify app to your own AWS account and Shopify app. Day-2 operations (secret rotation, stuck
charges, switching Pey modes) are in the [runbook](runbook.md).

> **Real money, no sandbox.** pey has no test environment: a live call moves real money and sends a real CoDi request
> to a real phone. Outside prod the stack fails closed: the Pey client refuses the live API unless you deploy with
> `-c peyLive=true`, and then caps every charge at 0.01 MXN (`PEY_MAX_LIVE_AMOUNT=0.01`, set by the stack) and charges
> only the phone in `codiTestPhone`. Keep it that way until you mean it. On `prod` there is no cap: each shop is
> charged real amounts once its $0.01 self-test passes.

## 1. How it depends on `ar2p`

This app depends one way on the open core [`ar2p`](https://github.com/Stratocaster-Ventures/ar2p):

- **Build time.** The Pey client, Standard Webhooks verification and the Pey simulator are the `ar2p` Python
  library. It isn't on PyPI yet, so `make ar2p-link` symlinks `vendor/ar2p` to a local `ar2p` checkout, and
  `cdk synth` bundles it into the Lambda code ([ADR 007](../adr/007-ar2p-local-path-dependency.md)).
- **Run time, agent path only.** Agents that pay in the chat come through the AR2P platform (the `AR2PPlatform-{stage}`
  stack from `ar2p`: MCP server and mandate pages). This app's UCP endpoint accepts a purchase only with a purchase
  authorization signed by that platform, so it needs the platform's public profile URL, issuer and signing key
  (the `ucp_platform_*` flags below). The normal Shopify checkout path doesn't need the platform.

## 2. Prerequisites

- An **AWS account** with credentials in the environment, and CDK bootstrapped once in your Region
  (`npx aws-cdk@2 bootstrap`).
- **Python 3.12** and **uv**; **lefthook** and **gitleaks** (git hooks); **Docker** (for `make up`).
- **Node 22**: for the CDK CLI (`npx aws-cdk@2`) and the Shopify CLI. The Thank-you block is the only Node code
  (`extensions/thank-you-codi/`, built and hosted by Shopify).
- A **Shopify Partner account** and an app in the **Dev Dashboard**, with a dev store to install it on.
- A **pey account** with CoDi enabled and an API key per store (request access from pey). Merchants paste their
  own key in the app home; it never goes in deploy config.
- For the agent path: a deployed `ar2p` platform ([its self-host guide](https://github.com/Stratocaster-Ventures/ar2p/blob/main/docs/reference/self-host.md)).

## 3. Clone, install, check

```sh
git clone https://github.com/Stratocaster-Ventures/ar2p
git clone https://github.com/Stratocaster-Ventures/ar2p-checkout
cd ar2p-checkout
make ar2p-link AR2P=../ar2p   # symlinks vendor/ar2p and syncs the `ar2p` dependency group
make install                  # uv sync + lefthook hooks
make check                    # lint, types, tests, cdk synth -c stage=dev (no AWS credentials needed)
```

Without `make ar2p-link`, `cdk synth` stops with "vendor/ar2p is missing" and the money-path tests skip.

## 4. Register the Shopify app

1. In the Dev Dashboard, create the app. Note its client id (public) and client secret (secret).
2. Store the client secret in Secrets Manager **before the first deploy**. The stack imports
   `/{stage}/ar2p-checkout/shopify-client-secret` by name; it's a plain string with no trailing newline:

   ```sh
   read -rs SHOPIFY_CLIENT_SECRET   # paste, Enter
   printf %s "$SHOPIFY_CLIENT_SECRET" | aws secretsmanager create-secret \
     --name /dev/ar2p-checkout/shopify-client-secret --secret-string file:///dev/stdin
   unset SHOPIFY_CLIENT_SECRET
   ```

3. Deploy the stack (§5), then run `scripts/app_toml.sh <stage> <config-name> <client_id>`. It fills
   [`shopify.app.example.toml`](../../shopify.app.example.toml) from the stack outputs (`AppHomeUrl` host for
   `application_url`, `[auth] redirect_urls` and the webhook `uri`s) into `shopify.app.<config-name>.toml`, and sets
   `API_URL` in `extensions/thank-you-codi/src/config.ts` to the `ExtApiUrl` output. The repo's `shopify.app.toml` is
   the maintainer's dev instance; the shape is in [shopify.md §2](shopify.md#2-app-configuration).
4. Push config and extension: `shopify app config validate --config <config-name>`, then
   `shopify app deploy --config <config-name> --allow-updates`. Publishing the
   Thank-you block needs the network access request approved in the Dev Dashboard.
5. Request protected customer data access (the app reads the order's phone) in the Dev Dashboard
   ([shopify.md §2](shopify.md#2-app-configuration), Q-PCD).
6. Install on your store: Dev Dashboard → Distribution → *Manage custom install link* → store domain → Generate.
   Custom distribution is one store per app ([shopify.md §9](shopify.md#9-distribution-pilots-ip-allowlist)).
   Then follow the merchant steps in the [README](../../README.md#for-merchants).

## 5. Deploy

Deploy only with the script, never from a working tree:

```sh
AR2P=/path/to/ar2p scripts/deploy_clean.sh <stage> -c shopifyClientId=<client_id> [-c key=value ...]
```

`<stage>` is `dev` or `prod` (stack `AR2PCheckoutApp-<stage>`). The script fetches `origin/main` of **both**
repos into fresh detached worktrees, links `vendor/ar2p`, runs `make check`, synthesizes, uploads missing assets,
deploys with `--require-approval broadening`, tags the stack `commit=<sha>` and `ar2pCommit=<sha>`, and removes
the worktrees. It sets `stage`, `gitSha` and `ar2pSha` itself; don't pass them. A change that broadens IAM or KMS
stops without a TTY after printing its diff; rerun with `CDK_REQUIRE_APPROVAL=never` only after reading it.

### Context flags

All values are public; secrets stay in Secrets Manager. Every redeploy needs every flag the stack runs with: a
bare redeploy drops them ([runbook §6.3](runbook.md#63-stop-live-pey-on-dev-then-go-back-to-the-simulator)).

| Flag | What it does |
|------|--------------|
| `shopifyClientId` | The app's public client id. Without it the app home answers 500. Required on prod |
| `ucp_platform_profile` | The AR2P platform's UCP profile URL (`https://<PLATFORM_HOST>/.well-known/ucp`). Agents must send it in `UCP-Agent`. Required on prod |
| `ucp_platform_issuer` | The platform's issuer, `https://<PLATFORM_HOST>`, checked against the purchase authorization's `iss`. Required on prod |
| `ucp_platform_jwks` | The platform's public signing key as a JWKS (`{"keys":[…]}`, the `keys[]` of its profile). Required on prod |
| `peyLive=true` + `codiTestPhone=<10 digits>` | Non-prod only: live pey, capped at 0.01 MXN, only that phone ([ADR 010](../adr/010-live-pey-outside-prod-by-opt-in.md)). Synth fails without the phone |
| `pey_base_url=https://…` | Non-prod only: talk to a pey test double; fake key, no money moves ([ADR 011](../adr/011-pey-double-gets-a-fake-key.md)). Exclusive with `peyLive` |
| `peySimTokenSecretArn=arn:…` | With `pey_base_url`: the hosted double's bearer token secret (`ar2p`'s `PeySimTokenSecretArn` output) |

With none of the Pey flags, a non-prod stack refuses live pey and saves keys unverified
([runbook §6.2](runbook.md#62-which-pey-the-dev-stack-talks-to)). Prod ignores all three. Synth refuses a prod
stack without the four required flags.

The UCP flags never move when the platform adds a custom domain: `PLATFORM_HOST` stays the platform's execute-api
host.

## 6. After the first deploy

- Subscribe to the alerts SNS topic.
- Point `shopify.app.toml` at the stack outputs and `shopify app deploy` (§4).
- Register the store with the platform so the MCP server lists it: `ar2p`'s `scripts/register_merchant.py` with the
  store's profile URL (`UcpProfileUrlTemplate` output with the shop's `shopKey`). See `ar2p`'s
  [mcp-server.md §7](https://github.com/Stratocaster-Ventures/ar2p/blob/main/docs/features/mcp-server.md#7-merchant-registry).
- Check what's running: `aws cloudformation describe-stacks --stack-name AR2PCheckoutApp-<stage> --query 'Stacks[0].Tags'`.
