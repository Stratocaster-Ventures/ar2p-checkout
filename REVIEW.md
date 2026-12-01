# Review instructions

Review policy for the AI PR reviewer (the GitHub Action in `.github/workflows/pr-review.yml`, or the local adversarial
subagent in `ship-loop`): what to flag, at what severity, and what to skip. Project rules live in `CLAUDE.md` and
`.claude/rules/`; this file says how to weigh them. The Action reads this file from `main`, never from the PR, so an
edit takes effect once merged.

This project moves real money over CoDi with no sandbox. Weigh accordingly.

## What a scored finding means here

Score only findings with a realistic trigger: a real actor (buyer, merchant, agent, Pey, Shopify, a Lambda retry)
and real data can cause it. A finding is scored if it is:

- **Secret, phone or PII leak:** a Pey key, `Authorization` header, `whsec_…` secret, Shopify token, mandate code,
  CLABE, full phone number, name or address in logs, errors, fixtures, docs, commits or a response body. A real
  phone number anywhere in the diff.
- **Double charge or missing idempotency:** a retry, redelivery or timeout that can send a second push or call
  `orderMarkAsPaid` twice; a state transition without a conditional update on `state` + `version`; more than one
  `REQUESTED` charge per order/checkout; a side-effecting handler with no dedupe.
- **Webhook signature / replay gap:** signature not verified, verified against the parsed (not raw) body or the wrong
  shop's secret, no timestamp tolerance, no `webhook-id` dedupe, webhook amount not checked against the charge.
- **Mandate or spending-limit bypass:** phone, amount or merchant taken from tool input or the request body instead
  of the stored mandate/checkout; a cap, allowlist or revocation check that runs after the Pey call or can be skipped;
  a non-atomic spend reservation two concurrent checkouts can both pass.
- **Live Pey reachable from tests or CI:** any path from a test, fixture, CI job or default config to
  `https://api.pey.mx`; a missing or bypassable `PEY_MAX_LIVE_AMOUNT` / `CODI_TEST_PHONE` guard.
- **Money as float:** `float` anywhere in an amount's path; rounding other than `ROUND_HALF_UP` to centavos;
  conversion to the Pey number anywhere but the client edge.
- **Invented API fields:** a Pey request/response field not in `spec/pey-openapi.json` (or `ar2p`'s
  `docs/reference/pey-api.md`); a Shopify field not in the pinned version; a UCP field not in the pinned spec.
- **IAM wildcards:** `*` actions or resources on DynamoDB, Secrets Manager, KMS or SQS; a Lambda granted more than it
  uses.
- **Data loss:** a CDK change that replaces a table, drops `RETAIN`/PITR on prod, or writes items other readers can't
  parse; a queue without a DLQ.
- **Behavior change without its docs:** the PR changes what a feature does, a state, route, table, alarm, Shopify
  field or user-facing copy, and doesn't update the matching feature doc (`docs/features/`, including its Status
  row), the affected user story (`docs/user-stories.md`), or add an ADR for a decision it made
  (`.claude/rules/docs.md`). Name the doc and the stale line.
- **Behavioral bug:** wrong state transition, a race, a stuck charge (no expiry/poll path), a silent failure the
  buyer or merchant sees (no feedback, a status that never resolves).

State-dependent bugs count: idempotency, replay and race bugs need a particular state, and that state is the
realistic trigger. Not scored, however correct: input nothing upstream can produce; cosmetic or copy changes;
"completes the pattern" niceties.

## Evidence

A claim about behavior needs a `file:line` that shows it, not an inference from a name or a comment. "Not in the Pey
spec" needs the grep of `spec/pey-openapi.json` that came back empty. If you can't point to the line, verify further
or drop the finding.

## Informational notes (never affect the score)

At most **five** per review. If you have more, keep the most useful in this order and say how many you left out:

1. Code comments, README or runbook this PR made stale (missing feature-doc updates are scored, above); a new
   unknown not in `docs/open-questions.md`
2. New logic with no test, where you can name the concrete case (duplicate webhook, boundary, timeout) it would catch
3. A severe bug (money, secrets, data loss) in code this PR touches but didn't introduce. Label it pre-existing; it
   never counts toward the score
4. A rule a linter could enforce but doesn't (`print`, unstructured log, missing `mask_phone`)
5. A correct observation with no functional impact, or future work the PR doesn't need

## Do not report

- Anything CI enforces: ruff formatting and lint, mypy errors, failing tests, `cdk synth` errors, gitleaks hits
- Generated files and lockfiles (`uv.lock`, `cdk.out/`)
- Test-only code that intentionally breaks a production rule (e.g. a test that asserts a float is rejected), and
  lines with an explicit `noqa` / `type: ignore` with a reason
- Missing docstrings or types on code the PR didn't change
- Missing tests on docs-only or config-only PRs (a docs-only PR is still checked for broken links and fields that
  don't exist in the pinned versions)
- Anything pre-existing, except a severe bug noted as above
- Competitor comparisons or product suggestions
- Anything below 80% confidence after checking the code

Scripts that touch real money or real data (`scripts/live_*.py`, backfills) get the full bar: a wrong flag there
moves real money.

## Always check

- Every Pey call path: amount from `Decimal`, live cap enforced, phone guard outside prod, timeout → lookup before
  retry.
- Every handler with a side effect: dedupe key, conditional update, and a "runs twice" test.
- Every webhook endpoint: raw-body signature verify, timestamp tolerance, dedupe, fast 2xx then queue.
- Every MCP tool that can pay: phone and amount sourced from the mandate/checkout, caps checked before Pey.
- Every new log line: structured, no secrets, phones masked `55******78`.
- Every CDK change: no IAM `*`, DLQ on queues, RETAIN/PITR on prod tables.

## Before posting a scored finding

Read it as the PR author would. Post it only if it is all of these:

- **Actionable:** says exactly what to change. "Consider improving" fails.
- **Significant:** a real concern, not a nit.
- **Correct:** accurate for this codebase, with the full file and the project's patterns in view.
- **Useful:** a senior payments engineer would want it.
- **Not speculative:** if it proposes an abstraction or feature, grep for real use first.

When in doubt, drop it. False positives cost more trust than missed nits.

## Re-reviews

- Confirm earlier findings are fixed, and look for new issues only in what changed since the last review.
- If the author gave a rationale you can't concretely refute, mark the finding Acknowledged and don't raise it again.
- Converge: when the real issues are fixed, approve. Don't re-flag the fix you asked for, and don't hold a mature PR
  at "reservations" round after round.
- A re-review with no code change since the last review never raises the score.
- Never let convergence or pushback bury a real secret-leak, double-charge, mandate-bypass, live-call or data-loss
  finding. Raise those every time.

## Output

`## AI Code Review — X/5` (re-review: `Previous: X/5 → Current: Y/5`), a table of scored findings
(severity, `file:line`, one line), notes posted separately, and a verdict: Approve / Approve with reservations /
Address before merging. Score: 5 none; 4 minor suggestions only; 3 warnings, no critical; 2 several warnings or one
critical; 1 several criticals. The score reflects the current state, not history.

## Tone

Direct and specific: file and line, why it matters, a concrete fix. One comment per issue. No praise, no filler.
Explain why a rule exists (no sandbox, Lambda retries, Pey has no expiry event) so the author learns it. Three good
comments beat ten marginal ones.
