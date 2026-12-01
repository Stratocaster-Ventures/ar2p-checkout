---
name: ship-loop
description: Use when an approved plan exists and the goal is to autonomously implement it and drive the resulting PR through review until it converges. Triggers include "all power to you", "deliverable is a PR", "take it to 5/5", "loop on the AI reviewer", "@claude PTAL until approved", "ship this autonomously". Use after planning (and plan-premortem) is done and the human has handed off execution.
---

# Ship via AI Review

Take an **approved plan** to a **converged PR**: implement → verify → open PR → loop through review until 5/5 or the
round cap. The deliverable is the PR, not a description of one. Jose merges; you never do.

**Core principle:** a PR isn't done when it's open. It's done when a reviewer that didn't write it has scored it and
every scored (TIER 1) finding is resolved. Self-assess before external assessment, every time.

## Pick the review mode first

```bash
gh secret list 2>/dev/null | grep -q CLAUDE_CODE_OAUTH_TOKEN && echo github || echo local
```

If `gh secret list` isn't permitted, check whether `.github/workflows/pr-review.yml` exists and a past PR has an
`AI Code Review` review. No evidence the reviewer runs → **local mode**.

- **GitHub mode:** the `pr-review.yml` Action reviews the PR (below).
- **Local mode (fallback):** an adversarial subagent reviews the diff (below). Same loop, same cap, same exit.

## How the GitHub reviewer actually works

| Fact | Consequence |
|------|-------------|
| Auto-runs **once** on `opened` / `reopened` / `ready_for_review`, only when `base == main` | A stacked PR (base = parent branch) gets no auto-review. Post `@claude PTAL` for round 1. |
| Does **not** run on `git push` | After pushing fixes, **comment `@claude PTAL`** or nothing happens. |
| Skips **draft** PRs | Open ready-for-review. |
| Takes ~10–15 min; reacts 👀 when it starts | Wait. Don't conclude it failed early; check the Actions tab. |
| The verdict is a **PR review object** (`## AI Code Review — X/5`), not an issue comment | **Poll reviews, not comments:** `gh pr view <n> --json reviews`. |
| A review covers **one commit** (`commit_id`) | Before trusting a score: review `commit_id` == `gh pr view <n> --json headRefOid`. A score on an older commit says nothing about your fixes. |

## Local mode: adversarial subagent review

Used when the repo has no reviewer secret. The point is the same as the Action: a reader **not anchored on your
reasoning**.

1. `git diff origin/main...HEAD > /tmp/pr.diff` (three-dot).
2. Dispatch ONE fresh subagent (not a fork; `pr-review-toolkit:code-reviewer` or general-purpose). Give it **only**:
   the diff path, `REVIEW.md`, `CLAUDE.md`, `.claude/rules/`, and read access to the repo. **Do not** give it the
   plan, your summary, your reasoning, or what you think is risky.
3. Brief: "Review this diff as the AI reviewer described in REVIEW.md. Apply its scored-finding list, evidence rule
   (`file:line`), 80% confidence bar and 'Before posting' checks. Output: `## AI Code Review — X/5`, a table of TIER 1
   findings, at most five TIER 2 notes, and a verdict. Read-only: no edits, no network, no env vars."
4. For a re-review, give it the previous review text and `git diff <prev-sha>..HEAD` as the delta, plus the author
   replies, so it follows REVIEW.md's re-review rules.
5. Paste each round's review into the PR as a comment headed `## Local AI Code Review — X/5 (<short sha>)` so Jose
   sees it. A round = one subagent run on one commit.

## The Loop

0. **Isolate.** New branch (and worktree, via `superpowers:using-git-worktrees`) off the latest `main`. Never on a
   stale base or a branch another agent is using.
1. **Implement + self-verify.** Follow the plan and CLAUDE.md. Use **`worktree-verify`** (`make check`, `make synth`)
   and **`agentic-testing`** (run it locally against the simulator/Prism, never live Pey). Two traps:
   - Exercise N ≥ 2: two webhooks for one charge, two concurrent checkouts on one mandate.
   - Smoke the real path, not a mock: the handler behind API Gateway's event shape, not just the inner function.
2. **Confidence gate (don't skip).** Answer out loud: How confident am I? What's the blast radius? Would this survive
   real money (run `production-readiness-assessment` for anything touching money, webhooks, mandates or IAM)? Low
   confidence means keep working or narrow scope.
3. **Adversarial self-review.** Even in GitHub mode, run the local-mode subagent once before opening, so round 1
   starts clean. Resolve its TIER 1 findings.
4. **Docs + completeness.** Docs updated per `.claude/rules/docs.md`: the feature doc (behavior, edge cases, tests,
   Status row), user stories, an ADR for any decision, `architecture.md` / `reference/*.md` for the changed surface
   (grep `docs/` for it; it's often not where you edited). Walk `docs/conventions/definition-of-done.md`. Unknowns →
   `docs/open-questions.md`. Steps CI can't do (secret creation, `cdk deploy`, Shopify dashboard) → PR body "Needs a
   human after merge".
5. **Rebase on main, re-run `make check` and `make synth`.** A clean rebase can still break behavior.
6. **Open the PR ready-for-review** with `/create-pr`. GitHub mode: this fires round 1. Local mode: run round 1.
7. **Read the verdict.** GitHub: `gh pr view <n> --json reviews,headRefOid` and `gh pr checks <n>`; confirm
   `commit_id` == head. Local: the subagent's output.
8. **Decide.** 5/5 or clean Approve **and** CI green → DONE. Else if 3 rounds done → STOP and post a summary of
   remaining findings (fixed / rebutted / open) for Jose. Else resolve and loop.
9. **Resolve findings** with `superpowers:receiving-code-review`: verify each claim against current code; fix real
   ones; rebut wrong ones with reasons in a reply. No performed agreement.
10. **Next round.** Push (no `--no-verify`, no force-push on shared branches). GitHub: comment `@claude PTAL`.
    Local: re-run the subagent with the delta. Back to 7.

## Done

- Plan implemented; `make check` and `make synth` green; behavior verified locally with evidence in the PR.
- CI green on the PR (`gh pr checks <n>`).
- Self-review findings resolved before the PR opened.
- Docs updated per `.claude/rules/docs.md` and open questions recorded; human-only steps named in the PR body.
- Reviewer at 5/5 / clean Approve on the head commit, or 3 rounds done and a summary posted for Jose.

## Common Mistakes

| Mistake | Reality |
|---------|---------|
| "I pushed, the reviewer will re-run" | Only an `@claude` comment re-runs it. |
| "No score in the comments yet" | The score is a review object. Poll reviews. |
| Trusting a score without checking `commit_id` | It may be for the previous commit. |
| Local reviewer briefed with your reasoning | It will agree with you. Diff + REVIEW.md only. |
| Opening as draft | Never reviewed. |
| Agreeing with every finding to reach 5/5 | Verify first; a reasoned rebuttal counts as resolved. |
| A 4th round | Cap is 3. Hand off. |
| Calling live Pey to "really" verify | Never. Simulator/Prism only; live is Jose's "go live" + the live-test script. |

## Red Flags — STOP

- About to open a PR without answering confidence / blast radius / real-money readiness.
- About to say "done" with no score on the head commit.
- About to push fixes without `@claude PTAL` (GitHub mode) or a new local round.
- About to merge, force-push, or use `--no-verify`.
