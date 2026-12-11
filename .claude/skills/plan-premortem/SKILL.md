---
name: plan-premortem
description: Use when a written implementation plan or spec exists and no code has been written yet, and someone wants to know what could go wrong before executing it: "pre-mortem the plan", "premortem this spec", "what could go wrong", "it's Dec 12 and this failed, why?", "premortem del plan", "qué podría salir mal". For a diff, branch or PR that already exists, use production-readiness-assessment instead.
---

# Plan Pre-mortem

The `production-readiness-assessment` (PRA) skill, pointed at a **plan** instead of a diff. Imagine every PR in the
plan has merged and is live: it's Dec 12, merchants and agents are using it with real CoDi charges, and something
has gone badly wrong. Work backwards to the failure stories, then check, in the code as it is today, whether the plan
**prevents**, **detects** or **recovers from** each one.

**Core principle:** defects are cheapest to fix while they are still sentences in a plan. A retry that re-sends a
push, a phone taken from tool input instead of the mandate, an expiry nobody polls: each is a one-line plan edit
now and an incident with real money later.

**REQUIRED BACKGROUND:** `.claude/skills/production-readiness-assessment/SKILL.md`. Its Iron Rule ("answer, don't
ask"), its dimensions (especially money safety) and its completeness sweep apply as written. This skill only changes
the input (a plan), the framing (failure stories) and the output.

## When to Use

- A plan or spec exists (a PR description, `docs/features/`, `docs/adr/`) and execution (`ship-loop`,
  `superpowers:executing-plans`) has not started.
- The plan touches money, Pey calls, webhooks, mandates, Shopify order state, IAM, or data other components read.

**Not for:** trivial plans (copy, docs, single-file fix), existing diffs (use PRA), or no plan yet (use
`superpowers:brainstorming` / `superpowers:writing-plans`).

## Process (controller)

1. **Derive "things worth checking."** Read the plan and list 4–8 feature-specific places to look (not
   conclusions). Seeds to adapt:
   - Retry after side effect: Lambda/SQS redelivery or a `POST /codi/pn` timeout that sends a second push.
   - Duplicate or out-of-order webhooks; webhook never delivered (does the poll/sweeper catch it?).
   - Authority source: phone, amount or merchant taken from tool input/request body instead of the mandate.
   - Concurrency: two checkouts racing the same period cap or `numRef` counter.
   - Money representation: float anywhere between Shopify decimal string, centavos and the Pey number.
   - Fields not in `spec/pey-openapi.json` or the pinned Shopify version.
   - Live-call reachability: can a test, CI job or `dev` stage reach `api.pey.mx`?
   - Other callers of every function the plan changes (grep them; the plan usually names one).
   - Rollback per PR: can it ship dark (per-shop / global disable switch), and can it be turned off without a
     data cleanup?
2. **Dispatch ONE read-only subagent** with the brief below. Give it the plan and spec **paths** and your checklist.
   Do **not** give it your opinion of the plan or the author's rationale. The point is an unanchored read.
3. **Verify before relaying.** For every Must and any H-likelihood or H-impact story, open the cited `file:line`
   yourself and confirm. Drop or correct what doesn't hold; say which you checked.
4. **Apply accepted edits to the plan**, each in the task it names, so execution picks them up. The plan should end
   with the top 5 causes and a mitigation or test for each (CLAUDE.md §2.5).
5. **Surface product decisions to Jose** (block vs. warn, which shops get it first, cap values) with options and
   trade-offs. Don't decide them yourself. If Jose isn't around, list them under "Needs the maintainer" in the PR description.

## Subagent brief

```
Pre-mortem this implementation plan BEFORE any code is written.
Plan: <path>   Spec: <path or "none">
Method: follow .claude/skills/production-readiness-assessment/SKILL.md (Iron Rule:
answer by reading the code and docs/, never hand back questions the repo can answer).
Framing: every PR in the plan merged and is live with real CoDi charges. It's Dec 12
and something went badly wrong. Work backwards.

READ-ONLY: no edits, no writes, no commits, no network calls, never touch Pey or AWS,
never read or print env vars. Read files, grep, git log/show only.

Things worth checking (start here, don't stop here):
- <controller's feature-specific items>

Output, in this order:
1. Verdict: one line (execute as-is / execute after Must edits / rethink) + why.
2. Failure stories (5–8). For each: title; the story in 2–3 sentences;
   Likelihood H/M/L; Impact H/M/L; Prevents / Detects / Recovers (yes, partial
   or no for each, and the plan task that does it); evidence as file:line in
   today's code or docs.
3. Completeness gaps per the PRA sweep and docs/conventions/definition-of-done.md:
   tests (unit/contract/idempotency), logging & PII, open questions, docs, alarms,
   cdk diff, rollback. Mark each owed / covered by task N / not applicable.
4. Plan edits, ranked Must / Should / Nice, each written as a change to a specific
   task ("Task 3: look up chargeId via GET /transaction/api-key before retrying at
   file:line"), not as general advice.
5. Product decisions for the human.
```

## Common Mistakes

| Mistake | Fix |
|---|---|
| Sending the reviewer your own take | Paths and checklist only. An anchored reviewer agrees with you. |
| Relaying findings without opening the cited lines | Subagent mistakes sound as confident as its hits. Verify top claims. |
| Edits written as advice ("consider idempotency") | Rewrite as a change to a named task, then apply it. |
| Deciding product trade-offs to keep moving | List them for Jose with options. |
| Stories with no evidence | Each needs `file:line` (code or docs), or it's speculation. |
| Running it on a shipped diff | Use PRA directly. |
