# Testing reference

The app's part of the planning pack's `TESTING.md` (ported Dec 1, 2026). Technique: `.claude/skills/writing-valuable-tests/`,
`.claude/skills/agentic-testing/`. Rules: `.claude/rules/testing.md`. The Pey simulator, Pey client contract tests and
mandate tests live in the `ar2p` repo.

Pey has no sandbox, so there are four layers: **unit**, **contract** (against `spec/pey-openapi.json`),
**simulated end-to-end** (Pey simulator / Prism, DynamoDB Local or moto), and **live $0.01** (manual, the maintainer present).
CI never touches real money or `PEY_API_KEY`.

Tooling: `pytest`, `pytest-asyncio`, `hypothesis`, `respx`, `moto[dynamodb,sqs]` or DynamoDB Local (`make up`,
`:8000`), Prism mock of the Pey OpenAPI (`:4010`).

## 1. Unit tests (every commit)

| Area | Must cover | Where today |
|------|-----------|-------------|
| Charge FSM | Every allowed transition; every forbidden transition raises; duplicate webhook is a no-op; late payment after EXPIRED → PAID; amount mismatch → NEEDS_ATTENTION; paid twice → flagged | `tests/charges/` (PR #3) |
| numRef | Atomic counter per shop; no duplicates under concurrency; never 0 | `tests/charges/test_concurrency.py`, `test_repository.py` (PR #3) |
| Shopify HMAC | Webhook HMAC valid / wrong secret / tampered / missing / non-base64; base64 bodies; duplicate id; enqueue failure | `tests/test_shopify_webhooks.py` (PR #1) |
| ID token / session token | App-home ID token (aud, exp, dest); extension session token | planned |
| Pey webhook verify | Valid signature, wrong secret, tampered body, old timestamp, replayed `webhook-id`, amount ≠ charge | planned (verifier in `ar2p`) |
| Money / phone / concept | Through `ar2p` utils; app tests cover the Shopify decimal string → centavos edge and MXN-only | planned |
| UCP mapping | Charge state → UCP checkout status and messages | `tests/charges/test_fsm.py` (PR #3) |
| Infra | No IAM `*`; PITR + RETAIN on prod only; table keys and GSIs; DLQ + alarms; KMS key policy; scheduler role | `infra/tests/test_app_stack.py` (PR #1, #4) |

Coverage target: ≥ 90% on the charge FSM, ≥ 70% overall. PR #3 measured 98% on `ar2p_checkout.charges`.

**Idempotency proof:** every side-effecting handler has a "runs twice → one effect" test (duplicate delivery,
settle twice, create twice, concurrent resends).

## 2. Contract tests

- Every Pey request the app builds is validated against `spec/pey-openapi.json`; every response example parses.
- Shopify GraphQL documents are checked against the `2026-10` schema (fields only from the pinned version).
- UCP responses are validated against the official `2026-08-25` schemas.

## 3. Simulated end-to-end (app scenarios)

| ID | Scenario | Expected |
|----|----------|----------|
| E1 | Dev-store order with the manual method → push (sim) → webhook | Order Paid in Shopify within 10 s. Timeline note added. Thank-you shows "Pagado". |
| E2 | Same, but the webhook is never delivered | Poll marks Paid. Metric `paid_via=poll`. |
| E3 | No payment | EXPIRED at the deadline. Order stays pending. Resend works once. Admin shows "Vencido". |
| E4 | Duplicate and out-of-order webhooks | One transition. One `orderMarkAsPaid` call. |
| E5 | Agent path: MCP `create_checkout` → `pay_with_codi` → sim pays | Draft order completed → order Paid. Status `completed`. |
| E10 | Uninstall app | Tokens deleted. Webhooks to that shop ignored. Pending charges cancelled locally. |
| E11 | Pey 429 on create | Backoff. User-facing "inténtalo en un minuto". No duplicate push. |
| E12 | Timeout on create (sim phone `…0006`) | No second push ([ADR 005](../adr/005-uncertain-push-needs-attention.md)). |

E6–E9 (mandate refusals) are `ar2p` scenarios. Simulator knobs by phone suffix (`…0001` pays after N s, `…0002`
never pays, `…0003` pays twice, `…0004` 429, `…0005` 503, `…0006` timeout then success, `…0007` webhook 3× out of
order, `…0008` webhook never delivered) are documented with the simulator in `ar2p`.

E1, E2, E3 (without resend), E4, E11 and E12 run locally with `scripts/e2e_checkout_payment.py` (PR #7): the Pey
simulator in-process, DynamoDB Local (`E2E_DDB_URL`), respx-mocked Admin GraphQL. Each `orders/create` is delivered
twice.

Local today: `scripts/e2e_shopify_webhooks.py` (PR #1) drives the webhook Lambda over HTTP with DynamoDB Local and an
in-process moto server, and refuses to run if any boto3 endpoint resolves to `amazonaws.com`.

## 4. Live $0.01 (the maintainer present; never in CI)

Preconditions: CoDi enabled on the key and the receiving account `ACTIVE`; `PEY_API_KEY` in the shell only;
`PEY_MAX_LIVE_AMOUNT=0.01`; `CODI_TEST_PHONE` set to the maintainer's own number (prose placeholder `55XXXXXXXX`).

| # | Step | Record |
|---|------|--------|
| L4 | Don't approve a push | Whether it stays PENDING forever and shows in `/transaction/api-key` (Q-PEY-PENDING) |
| L6 | Dev-store order with the manual method → Paid by itself | Milestone M1; video it |
| L7 | Agent path at a `$0.01` test product | Milestone M2; video it |
| L8 | Refund the test payments from the bank app | Whether the store side needs manual action |

Log each run in `docs/live-runs.md` (Mexico City time, amount, `transactionId` prefix, seconds to paid, anomalies).
Never the full phone or the key.

## 5. Production-readiness checklist (app rows)

- [ ] `prod` deployed with CDK from a clean checkout; `cdk diff` empty after deploy.
- [ ] Per-shop Pey key KMS-encrypted; nothing in env files, repos or logs; gitleaks over full history clean.
- [ ] Webhook signature verification and replay protection on; endpoints return 2xx fast and queue.
- [ ] Idempotency: Pey `webhook-id`, Shopify `X-Shopify-Webhook-Id`, Shopify mutations.
- [ ] Expiry, poll and sweeper running; DLQ alarm; alarm on `NEEDS_ATTENTION`.
- [ ] Structured JSON logs with PII redaction; retention 14 days.
- [ ] API Gateway throttling on public endpoints.
- [ ] IAM least privilege; reserved concurrency on the webhook Lambda.
- [ ] GDPR webhooks implemented (S6 PR: worker redacts; data requests compiled by hand, runbook §8); expiring
      offline tokens with refresh; minimal scopes.
- [ ] Privacy notice published and linked from the admin.
- [ ] Real amounts only for shops with a verified $0.01 self-test.
- [ ] Runbook ([runbook.md](runbook.md)): key rotation, disable switch (per shop and global), refund via bank app,
      disputes. Written; stays open until a global disable switch (Q-KILL-SWITCH) and a refund record (Q-REFUND-RECORD)
      exist.
