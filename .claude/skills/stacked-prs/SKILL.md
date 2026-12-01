---
name: stacked-prs
description: Use when a new feature should be broken into stacked PRs, when an existing branch has grown too large and needs splitting into a reviewable stack, or when the user mentions stacked PRs, stacked branches, or git-town.
---

# Stacked PRs with git-town

Two modes: create a new stack, or split an existing large branch into one. CLAUDE.md wants small PRs with one
feature each; a stack is how a feature bigger than one PR stays reviewable.

## Prerequisites

```bash
git town version   # missing: brew install git-town
git town config    # not configured: git town config setup
gh auth status     # not authenticated: ask Jose to run gh auth login
```

Recommended config:

```bash
git town config sync-feature-strategy rebase
git town config ship-strategy fast-forward
```

Don't proceed until all three pass.

## Mode: New Stack

1. Read the spec and plan.
2. Propose 2–4 branches ordered by dependency, e.g. for "pay_with_codi":
   ```
   1. money-phone-utils   → Decimal/centavos + phone normalize/mask (+ tests)
   2. pey-client          → PeyClient against the OpenAPI spec, contract tests, live guards
   3. charge-fsm          → Charge state machine, DynamoDB conditional updates, idempotency tests
   4. mcp-pay-tool        → MCP tool + mandate check + CDK wiring
   ```
3. **Wait for Jose's explicit yes.**
4. Create: `git town hack money-phone-utils` → code, commit → `git town append pey-client` → …
5. Each branch must pass `make check` (and `make synth` if it touches `infra/`) on its own.
6. **Stop.** Jose reviews with `git town diff-parent` per branch.
7. Only when Jose says "propose": `git town propose --stack`.

## Mode: Split Existing Branch

1. Analyze: `git diff main...HEAD --stat`, `git log main..HEAD --oneline`, read the changed files.
2. Group by (priority order): layers (utils/models → client → domain/FSM → handlers → infra), then independent
   feature boundaries, then files that change together (module + its tests).
3. Propose the split with file lists and line counts. **Wait for approval.**
4. Execute:
   ```bash
   ORIGINAL_REF=$(git rev-parse HEAD)
   git town hack money-phone-utils
   git checkout $ORIGINAL_REF -- packages/py/ar2p/money.py packages/py/ar2p/phone.py tests/unit/test_money.py
   git add -A && git commit -m "feat(core): money and phone utils"
   git town append pey-client
   git checkout $ORIGINAL_REF -- packages/py/ar2p/pey/ tests/contract/
   git add -A && git commit -m "feat(pey): client with contract tests"
   ```
5. `make check` per branch. Stop. Propose only on "propose".

**Key technique:** `git checkout <ref> -- <files>` pulls files from the original branch. Don't cherry-pick; commits
on large branches rarely map to the split.

## The Iron Laws

```
NO SQUASH MERGE FOR INTERMEDIATE PRs
```

1. Intermediate PRs merge by merge commit or fast-forward. Squash rewrites the parent's commits into one new commit,
   and every downstream branch then conflicts on commits that no longer exist. Only the last PR may squash.
2. After a branch ships, sync immediately: `git town sync --stack`.

## Quick Reference

| Action | Command |
|--------|---------|
| First branch off main | `git town hack <name>` |
| Stack on current | `git town append <name>` |
| Insert mid-stack | `git town prepend <name>` |
| Sync stack | `git town sync --stack` |
| Navigate | `git town up` / `git town down` |
| Diff vs parent | `git town diff-parent` |
| Propose all | `git town propose --stack` |
| After a conflict | `git town continue` |
| Undo last op | `git town undo` |

## PR body header

```markdown
## Stack: <feature> (<N>/<total>)
**Prev:** #<n> | **Next:** #<n>
```

Then the normal template (`.github/pull_request_template.md`). Note: the AI reviewer auto-runs only on PRs based on
`main`; for the rest of the stack comment `@claude PTAL` (see `ship-loop`).

## Red Flags — STOP

- 5+ branches → collapse or ship the bottom early.
- Branch N imports from branch N+1 → dependencies flow down only.
- A branch that fails `make check` alone.
- "Just squash this one", "I'll sync later", manual `git rebase` / `git push --force` on the stack.
- Proposing without Jose's review.
