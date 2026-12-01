---
name: production-readiness-assessment
description: Use when someone asks whether a change is safe to merge or ship, whether edge cases are covered, what the blast radius is, whether money can move twice or to the wrong phone, whether a doc is now stale, or whether a feature is actually complete. A pre-merge / pre-release "is this production ready?" review of a diff, branch or PR. Required per PR for anything that touches money, webhooks, mandates or IAM.
---

# Production Readiness Assessment (PRA)

A structured safety review of a change before it merges or ships. It answers: **is it safe to merge, are edge cases
covered, what's the blast radius, can it move money wrongly, is there a doc gap, does it conflict with existing
behavior, and is anything else this change owes still missing.** The verdict is split into **safe to MERGE** vs.
**safe to USE in production** (with real money), which are not the same thing.

**Core principle: investigate, don't speculate.** The value is in facts you verify against the code (who calls it,
what the guard actually does, whether the conditional update really conditions on `version`), not in questions
handed back to the asker.

## The Iron Rule: Answer, Don't Ask

Every question the review raises, **you answer by looking**. Hand back a question only when the answer needs
something outside the repo (a product decision, a Pey behavior not in `pey-openapi.json`, Jose's intent). Those go
to `docs/open-questions.md`.

| You're about to write… | Instead |
|---|---|
| "Is the webhook deduped?" | Read the handler; report "dedupes on `webhook-id` via conditional put at `file:line`" or the gap. |
| "Is this field in the Pey spec?" | `grep` `spec/pey-openapi.json`; report present or invented. |
| "Does anything call this?" | `grep` callers across `packages/`, `services/`, `app/`, `infra/`; report reachability. |
| "Is the transition idempotent?" | Read the DynamoDB `ConditionExpression`; report what it conditions on. |
| "Does the guard block live calls in tests?" | Read the client's guard source and the test fixtures; report its real behavior. |

If your draft contains "does…?", "confirm…", "check whether…" aimed at the asker, go run that check.

## Method

Work through the dimensions in order. Investigate first, then state a finding with a severity and `file:line`.

1. **Establish the diff with the right base.** `git diff origin/main...HEAD` (three-dot, merge-base) or
   `gh pr diff <n>`. Never two-dot: when main has moved, it shows main's newer commits inverted and you will
   "find" reverts that never happened. A changed file outside the feature means re-check the base first.

2. **Blast radius.**
   - Reachability: grep callers of every new/changed export, handler, and CDK construct.
   - Additive vs. mutating: did a shared signature, table key, queue message shape or IAM grant change?
   - Shared state: for a changed DynamoDB table, SQS message or EventBridge schedule, name every reader and writer and
     the concrete effect on each.

3. **Correctness & edge cases.** Enumerate the input/state space: empty/oversized input, duplicate or out-of-order
   events, already-in-target-state, partial success, Pey 4xx / 429 / 5xx / timeout, Lambda retry after a side
   effect, two concurrent invocations. For each: covered (cite the test or guard) or a gap.

4. **Money safety (Blocker if any fails on a reachable path).**

   | Risk | What to verify |
   |---|---|
   | **Double charge** | A Lambda/SQS retry or a timeout on `POST /codi/pn` cannot send a second push. Timeout → look up our `chargeId` before retrying. At most one `REQUESTED` charge per order/checkout. |
   | **Idempotency** | Every state transition is a conditional update on `state` + `version`. Shopify mutations (`orderMarkAsPaid`) can't run twice. A test runs the handler twice and asserts one effect. |
   | **Webhook replay / forgery** | Standard Webhooks signature verified with the right shop's secret; timestamp tolerance enforced; `webhook-id` deduped with TTL; amount on the webhook equals the charge amount, else `NEEDS_ATTENTION`. Shopify HMAC verified on raw body. |
   | **Mandate bypass** | Phone and amount come from the stored mandate, **never** from tool input or the request body. Per-purchase, per-period and allowlist checks run server-side before any Pey call. Spend reservation is atomic under concurrency. |
   | **Live call reachable from tests/CI** | No path from tests or CI to `https://api.pey.mx`. `PEY_BASE_URL` defaults to the mock/simulator outside the live-test script. `PEY_MAX_LIVE_AMOUNT` and `CODI_TEST_PHONE` guards present and tested. |
   | **Money as float** | `Decimal` in Python, integer centavos at boundaries, 2-decimal number only at the Pey edge. No `float(` on an amount. |
   | **Invented API** | Every Pey field exists in `spec/pey-openapi.json`; every Shopify field exists at the pinned version. Otherwise it's in `docs/open-questions.md`. |

5. **Security, secrets & PII.** No key, `Authorization` header, `whsec_…`, Shopify token, CLABE or full phone in
   logs, errors, fixtures, docs or commits. Phones masked `55******78`. IAM least privilege: no `*` actions or
   resources on DynamoDB, Secrets Manager, KMS. Public endpoints throttled.

6. **Conflicts with existing behavior.** Does it duplicate or contradict an existing flow, or diverge from the
   precedent it claims to follow? Before reporting "this reverts X", confirm with the three-dot diff and
   `git merge-base --is-ancestor <fix> HEAD`. A branch that is merely behind main reverted nothing.

7. **Documentation & completeness.** Find the `docs/*.md` that describe the changed surface (`grep` the endpoint,
   table, event or field name across `docs/`), not just the directory you edited. Then check the owed-artifacts
   table in `docs/conventions/definition-of-done.md` (open questions, `cdk diff`, runbook, alarms) and report what is
   owed but absent. **Docs updated per `.claude/rules/docs.md`:** the feature doc's behavior, edge cases, tests and
   Status row; the user stories (`US-NN`) it changes; an ADR for any decision with alternatives; `architecture.md`
   for routes, states, tables or alarms; `reference/shopify.md` for Shopify fields. Each missing one is a finding.

8. **Production-readiness checklist** (for a release cut or the pre-freeze review; per-PR only the rows the diff
   touches). Mark each covered / gap / n.a.:
   - [ ] `prod` deploys with CDK from a clean checkout; `cdk diff` empty after deploy.
   - [ ] Pey key per shop in Secrets Manager under a KMS CMK; nothing in env files, repos or logs; gitleaks over full
         history is clean.
   - [ ] Webhook signature verification and replay protection on; endpoint returns 2xx fast and queues the work.
   - [ ] Idempotency everywhere: Pey `webhook-id`, Shopify webhook id, Shopify mutations.
   - [ ] Expiry timer, poll and sweeper running; DLQ alarm; alarm on `NEEDS_ATTENTION` > 0.
   - [ ] Structured JSON logs with PII redaction; retention 14 days.
   - [ ] Rate limits on public endpoints (API Gateway throttling + per-phone and per-mandate limits).
   - [ ] IAM least privilege; reserved concurrency on the webhook Lambda.
   - [ ] Shopify GDPR webhooks; expiring offline tokens with refresh; minimal scopes.
   - [ ] Privacy notice published and linked.
   - [ ] Real-money guard: real amounts only for shops with a verified self-test; mandate caps apply.
   - [ ] Runbook: key rotation, disable switch (per shop and global), refund via bank app, dispute handling.

## Output Shape

1. **Verdict, split two ways:** Safe to MERGE? (blast radius, reachability, additive-ness) / Safe to USE with real
   money? (edge cases, money safety, security). Say explicitly when they differ.
2. **Findings by dimension**, each **Blocker / Important / Minor** with `file:line`. Keep every heading so nothing is
   silently skipped; a clean dimension is a finding too.
3. **What you verified:** one or two lines of the concrete facts you checked.
4. **Recommendation:** what to do before merge vs. what to defer, and where deferred work is written down
   (`docs/open-questions.md`, a follow-up issue, or the PR's "Needs Jose" section).

## Red Flags — STOP

- Your draft has a question for the asker that the repo could answer.
- You wrote a verdict with zero read/grep tool calls.
- One merge/ship verdict without separating merge-safety from real-money-safety.
- You called something a Blocker without checking it's reachable.
- You marked "money safety" clean without reading the `ConditionExpression` and the webhook dedupe code.
- You're about to report "this reverts X" without the three-dot diff.
