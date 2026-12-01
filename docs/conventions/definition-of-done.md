# Definition of Done

What a change owes beyond "the code works". CI proves correctness (ruff, mypy --strict, pytest, `cdk synth`,
gitleaks). This file covers **completeness**, which is mostly ungated and therefore mostly forgotten.

Read it as a lookup table: find the row for what you changed, do what it owes.

**The pattern to internalize:** the artifact you owe usually lives outside the directory you edited (a doc in
`docs/`, an alarm in `infra/`, a row in `OPEN_QUESTIONS.md`).

## Every PR (CLAUDE.md §3)

- [ ] Unit tests cover the logic; contract tests cover any Pey or Shopify boundary you touched.
- [ ] No secrets or real phone numbers in the diff (pre-commit hook passed, never `--no-verify`).
- [ ] Logs are structured JSON without PII: phones masked `55******78`; never the CLABE, key or `Authorization`.
- [ ] Idempotency: you've considered what happens if this handler runs twice, and a test proves it.
- [ ] Docs updated (the relevant `docs/*.md`); new unknowns in `docs/OPEN_QUESTIONS.md`.
- [ ] `cdk synth` passes; `cdk diff` pasted into the PR for infra changes.

## What is enforced

| Enforced (CI fails) | Not enforced (you have to remember) |
|---|---|
| ruff, mypy --strict, pytest | `docs/*.md` freshness |
| `cdk synth` | `cdk diff` in the PR body |
| gitleaks | `OPEN_QUESTIONS.md` entries |
| contract tests vs `pey-openapi.json` (once written) | idempotency "runs twice" tests for new handlers |
| | alarms / DLQs for new async paths |
| | runbook entries, human-only deploy steps |

## Change type → what it owes

| If you changed… | You owe |
|---|---|
| A **Pey request or response** handling | Contract test validating against `spec/pey-openapi.json`; every field exists in the spec (else `OPEN_QUESTIONS.md` + safe default); error envelope mapped to a typed exception; `PEY_API.md` updated if our understanding changed |
| The **Pey client** money/phone path | Boundary + hypothesis tests; `PEY_MAX_LIVE_AMOUNT` and `CODI_TEST_PHONE` guards still tested; timeout → lookup-before-retry test |
| A **webhook endpoint** (Pey or Shopify) | Signature test (valid, wrong secret, tampered body, old timestamp, replayed id); dedupe with TTL; fast 2xx + enqueue; reserved concurrency in CDK |
| A **Charge state / transition** | FSM test for every new allowed and forbidden transition; conditional update on `state` + `version`; `ARCHITECTURE.md` §5 diagram; UCP status mapping |
| A **mandate rule or MCP payment tool** | Evaluation-table tests (`OPEN_PROTOCOL.md` §5); concurrency test on spend reservation; phone/amount sourced from mandate; "no Pey call made" assertion on refusals; tool description says when *not* to use it |
| An **MCP tool name, schema or description** | `MCP_SERVER.md`; tool-description lint test; scripted MCP client scenario in `make e2e-local`; treat as a public contract (one-way) |
| A **published JSON Schema / handler spec** (`spec/`) | Test vectors in `spec/test-vectors/`; Python and TS validators agree; version bump note |
| A **DynamoDB table or GSI** | `ARCHITECTURE.md` §7 data model; PITR + `RETAIN` on prod; least-privilege grants; call out replacement in Risk |
| A **queue, schedule or async path** | DLQ + alarm; idempotent consumer; retry/backoff stated; sweeper/backstop if a message can be lost |
| **IAM / secrets / KMS** | No `*`; secret read at runtime from Secrets Manager; `cdk diff` reviewed line by line; runbook rotation step |
| A **new log line or metric** | `.claude/rules/logging.md` (structured, masked); metric name in `ARCHITECTURE.md` §9 if it feeds an alarm |
| **User-facing copy** (Thank-you, admin, mandate pages, widget) | Spanish; CoDi wording per `SHOPIFY_APP.md` §7; naming rule (CLAUDE.md §0.7); screenshot in the PR |
| A **Shopify scope, webhook topic or API version** | `SHOPIFY_APP.md`; `shopify.app.toml`; GDPR implications; "Needs a human after merge" if dashboard config is needed |
| Anything a **doc describes** | `grep -rn '<name>' docs/` and update every doc that describes the old behavior |

## Un-CI-able work belongs in the PR body

Creating or rotating a secret, `cdk deploy`, Shopify dashboard settings, a live $0.01 run: name them under "Needs a
human after merge" so Jose sees what's still owed. Deliberately deferred work goes in `docs/OPEN_QUESTIONS.md` or
`docs/drafts/JOSE_TODO.md` with enough context to act on later. A decision that is written down is a decision; one
that is only remembered is a bug.
