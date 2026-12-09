# CLAUDE.md

**AR2P Checkout** is a Shopify app (Pey Shopify bounty deliverable; private, keep it separable). It adds
"Pagar con CoDi (pey)" to Shopify checkout as a manual payment method: on `orders/create` we send a CoDi push with
the **merchant's own** Pey key, and mark the order paid when Pey confirms. It also serves a per-shop UCP endpoint
(`dev.ar2p.codi_push`) so AI agents can buy through draft orders. It depends one-way on the open core `ar2p`.

## Map

```
app/ar2p_checkout/   Lambda handlers and domain code (webhooks, charges FSM, worker, app home, ext API, UCP API)
extensions/          Shopify checkout UI extension (Thank-you block, `thank-you-codi/`)
infra/               CDK app, stack AR2PCheckoutApp-{stage}
spec/                pinned pey-openapi.json
docs/                the docs: start at docs/README.md
.claude/rules/       rules by area (docs, money, secrets, logging, testing, CI/CD); skills in .claude/skills/
```

## Commands

```
make install     uv sync + lefthook hooks
make check       lint + typecheck + test + synth: the gate before every PR (read the exit code, not a pipe)
make fmt         ruff fix + format
make test        pytest (never touches the network, real money or a real store)
make synth       cdk synth for stage dev (no AWS credentials needed)
make up | down   DynamoDB Local on :8000, Pey mock (Prism) on :4010
make secrets     gitleaks over the git history
```

## Critical rules

- **Real money, no sandbox.** Never call `https://api.pey.mx` from tests, CI or a dev server. There is no standalone
  live-test script: live calls happen only on a stack deployed with `-c peyLive=true` (ADR 010) or in prod, through
  the app's $0.01 self-test or a dev-store order, at 0.01 MXN, to `CODI_TEST_PHONE`, after the maintainer says
  "go live".
- **Secrets.** Never print, log or commit Pey keys, `whsec_…` secrets, the Shopify client secret or tokens.
  Per-shop secrets are KMS-encrypted attributes in DynamoDB. Check env vars with `test -n`, never `env`.
- **Phones.** No real number anywhere: tests `0000000000`, prose `55XXXXXXXX`, logs `55******78`.
- **Each merchant's own key**; never `bankAccountId` ([ADR 002](docs/adr/002-each-merchant-uses-its-own-pey-key.md)).
- **Verify every inbound request** (Shopify HMAC, ID token, extension session token, Pey Standard Webhooks), dedupe
  by `X-Shopify-Webhook-Id` / Pey `webhook-id`, return 2xx fast and queue.
- **Idempotency.** Every transition is conditional on `state` + `version`; `orderMarkAsPaid` at most once; an
  uncertain push is never re-sent blindly ([ADR 005](docs/adr/005-uncertain-push-needs-attention.md)). Prove "runs
  twice → one effect" with a test.
- **Money** is `Decimal`, integer centavos at boundaries, never `float`. MXN only.
- **No invented APIs.** Pey fields from `spec/pey-openapi.json` + `ar2p`'s `docs/reference/pey-api.md`; Shopify from
  shopify.dev `2026-10`; UCP `2026-08-25`. Unknowns → `docs/open-questions.md` with a safe default.
- **Spanish** for merchant- and buyer-facing copy (exact strings in the feature docs). English for code.
- **Don't name other companies' agentic or payment products.** Shopify, Pey, Banxico, AWS, UCP, AP2, MCP are fine.
- **Git.** Branch + PR; never push to `main`, force-push or `--no-verify`. The maintainer merges.

## When you change X, update Y (in the same PR)

| Change | Update |
|--------|--------|
| Feature behavior / edge cases / tests | `docs/features/<feature>.md` (+ its Status row) |
| What a merchant, shopper or operator can do | `docs/user-stories.md` (`US-NN`) |
| Route, state, transition, table, GSI, alarm, metric | `docs/architecture.md` |
| Shopify scope, topic, field, mutation, version | `docs/reference/shopify.md` |
| A decision between real alternatives | new `docs/adr/NNN-*.md` |
| An unknown or a contradiction | `docs/open-questions.md` |

Full rule: `.claude/rules/docs.md`. What else a PR owes: `docs/conventions/definition-of-done.md`.

## Process

Brainstorm → spike (`docs/spikes/`) → spec → plan → `plan-premortem` → subagent-driven implementation →
`agentic-testing` → `production-readiness-assessment` → PR (`/create-pr`, `ship-loop`). One feature per PR,
conventional commits, stacked when the parent hasn't merged.

## Where docs live

Everything about this app: `docs/` (index `docs/README.md`). Pey API, the open protocol, the mandate and the MCP
server: the `ar2p` repo's `docs/`. The workspace planning pack (`../docs/`) is frozen history, not a source.
