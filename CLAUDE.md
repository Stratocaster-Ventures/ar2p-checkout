# CLAUDE.md

AR2P Checkout is the Shopify app of a Hackatón México 2026 entry and the Pey Shopify bounty deliverable (if it
wins, the IP goes to Pey, so keep it separable). It adds "Pagar con CoDi (pey)" to Shopify checkout: the order is
created with a manual payment method, we send a CoDi push through the merchant's own Pey key, show a QR on the
Thank-you page, and mark the order paid when Pey's webhook arrives. It also serves the AR2P protocol
(`dev.ar2p.codi_push`) so AI agents can buy through draft orders. It depends on the open core `ar2p` (the Python
package, pinned to a git tag) and talks to the AR2P MCP server only over the public protocol.

The planning pack lives one level up, in `../docs/`. Read `../docs/README.md`, `../docs/CLAUDE.md` (the
non-negotiables, which win over anything here) and `../docs/SHOPIFY_APP.md` before your first change.

## Tech stack

Python 3.12, uv (workspace), ruff, mypy `--strict`, pytest + hypothesis + respx + moto, pydantic v2, httpx,
`shopifyapp`. AWS Lambda + API Gateway (HTTP API) + DynamoDB + SQS + EventBridge Scheduler, all through AWS CDK
(Python). The checkout UI extension (Preact, built by Shopify CLI, hosted by Shopify) is the one TypeScript part.
Shopify Admin API and checkout extensions pinned to `2026-10`.

## Layout

```
app/ar2p_checkout/   Lambda handlers and domain code (app home, webhooks, extension API, UCP API, worker)
extensions/          Shopify checkout UI extension (Thank-you block), when it lands
infra/               CDK app, stack AR2PCheckoutApp-{stage}
spec/                pinned pey-openapi.json
docs/architecture/   ADRs; docs/spikes/ for spike write-ups
```

## Commands

```
make install     uv sync + lefthook hooks
make check       lint + typecheck + test + synth: the gate before every PR
make fmt         ruff fix + format
make test        pytest (never touches the network, real money or a real store)
make synth       cdk synth for stage dev (no AWS credentials needed)
make up | down   DynamoDB Local on :8000, Pey mock (Prism) on :4010
make secrets     gitleaks over the git history
```

## Critical rules

- **Real money, no sandbox.** Never call `https://api.pey.mx` from tests, CI or a dev server. Live calls only
  through the live-test script, at 0.01 MXN, to `CODI_TEST_PHONE`, after Jose says "go live".
- **Secrets.** Never print, log or commit Pey keys, Pey webhook secrets, the Shopify client secret or Shopify
  access/refresh tokens. Per-shop secrets are KMS-encrypted attributes in DynamoDB.
- **Phones.** No real number in the repo. Tests `0000000000`, prose `55XXXXXXXX`, logs `55******78`.
- **Each merchant's own key.** A charge always uses the shop's own Pey key and pays the shop's own account. Never
  `bankAccountId`.
- **Verify every inbound request.** Shopify webhook HMAC, app-home ID token, extension session token, Pey Standard
  Webhooks signature. Dedupe by `X-Shopify-Webhook-Id` and Pey `webhook-id`. Return 2xx fast and queue the work.
- **Idempotency.** `orderMarkAsPaid` and every side effect must be safe to run twice; prove it with a test.
- **Money** is `Decimal` and integer centavos at boundaries. Never `float`. Reject non-MXN.
- **No invented APIs.** Pey fields from `spec/pey-openapi.json` and `../docs/PEY_API.md`; Shopify fields from
  shopify.dev for `2026-10`. Unknowns go to `../docs/OPEN_QUESTIONS.md` with a safe default.
- **Spanish for merchant- and buyer-facing copy**, following `../docs/SHOPIFY_APP.md` §7. English for code.
- **Don't name other companies' agentic or payment products.** Shopify, Pey, Banxico, AWS, UCP, AP2, MCP are fine.

## Process

Same as `ar2p`: brainstorm → spike → spec → plan → `plan-premortem` → subagent-driven implementation →
`agentic-testing` → `production-readiness-assessment` → PR. One feature per PR, conventional commits, stacked when
the parent hasn't merged. Jose merges.

## Further reading

- `../docs/SHOPIFY_APP.md`: scopes, webhooks, flows, extension, admin, distribution, copy
- `../docs/ARCHITECTURE.md`: charge state machine, DynamoDB model (§7.1), money and phone rules
- `../docs/PEY_API.md`: Pey endpoints, webhooks, gotchas
- `../docs/TESTING.md`: test layers, simulator, E1–E12 scenarios, readiness checklist
