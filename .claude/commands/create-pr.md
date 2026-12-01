# Create Pull Request

Creates or updates a PR from the current branch to `main` (or the parent branch in a stack), filling
`.github/pull_request_template.md`. Jose merges; never merge, force-push or use `--no-verify`.

## Workflow

1. **Existing PR?** `gh pr view --json url,state`. OPEN → update it (step 6b). MERGED/CLOSED or none → create.

2. **Gather context** (in parallel):
   - `git status`, `git log main..HEAD --oneline`, `git diff main...HEAD --stat`, `git diff main...HEAD`
   - The spec/plan the branch implements (`docs/features/`, `docs/adr/`, `docs/user-stories.md`).

3. **Preconditions.** Uncommitted changes → ask to commit. Nothing ahead of main → nothing to PR. Then, with exit
   codes (see `worktree-verify`):
   - `make check` → `exit=0`
   - `make synth` → `exit=0` if `infra/` or handler wiring changed; run `cdk diff` if AWS creds exist
   - `git diff main...HEAD | grep -nE '[0-9]{10}'` and review every hit: no real phone numbers. gitleaks passed in
     lefthook.

4. **Analyze.** Find the one point a reviewer must understand and the smallest view that shows it (see **Summary
   views**). Collect evidence while you have it: `make e2e-local` output, the failing-then-passing test, simulator
   request logs (see `agentic-testing`).

5. **Fill the template.** Every section. Delete Completeness rows that don't apply; "none" beats an empty section.

6a. **Create** (not draft, so the reviewer runs):

```bash
gh pr create --title "<type>(<scope>): <description>" --body-file /tmp/pr-body.md
```

Write the body to a file first (Write tool), then pass `--body-file`. End it with:

```
🤖 Generated with [Claude Code](https://claude.com/claude-code)
```

6b. **Update:** `gh pr edit --title ... --body-file ...`. Rewrite the whole body from all commits; never append to a
stale one.

7. **Return the PR URL** with the door call and blast radius in one line.

## Summary views

The reviewer has the diff. Show its shape: one view, rarely two.

| View | Use when |
|---|---|
| Pseudocode | Logic changed inside a function |
| Call tree | A request, webhook or queue message now flows differently |
| Mermaid state diagram | Charge or mandate states/transitions changed |
| File tree | Files moved, added, or split |
| Shaped diff | A few lines carry the whole change |

A huge body because the diff is huge → the PR is too big; suggest `stacked-prs`.

## Evidence

Before and after, not a claim. Strongest first:

1. `make e2e-local` / scripted MCP client output for the scenarios touched, with exit code.
2. The test that failed and now passes, by name, with its assertion.
3. Simulator request log (e.g. "one `POST /codi/pn` after a timeout") or DynamoDB Local state.
4. Screenshot/GIF for UI changes (admin, Thank-you block).

Check every pasted log for keys, `Authorization`, unmasked phones before posting. Screenshots never show a real
phone or customer data.

## Risk: Merge Danger

**Two-way door:** a revert restores the world. **One-way door:** it doesn't. You're grading your own work; be most
suspicious when your answer is "two-way, small".

Always one-way here:

- Anything that **sends a Pey request** (push, QR) or **marks a Shopify order paid**. Reverting doesn't un-charge.
- **DynamoDB key/table changes** (CDK replaces the table) and writes in a new item shape.
- **Public contracts:** MCP tool names/schemas, UCP endpoints, the `codi_push` handler spec, webhook endpoints, the
  published JSON Schemas.
- **Secrets / IAM / KMS** changes, and anything touching webhook signature verification or mandate evaluation.
- Deleting data or AWS resources.

Blast radius names who breaks: which shops, which agent flows, which webhook topics, the worker's retry behavior.

## Rollback

State how: revert + redeploy, the per-shop / global disable switch, or "one-way: <what has to be fixed by hand>".

## Title convention

`<type>(<scope>): <description>`, types `feat`, `fix`, `docs`, `chore`, `refactor`, `test`; scopes like `pey`,
`mandate`, `mcp`, `webhooks`, `infra`, `shopify`.

## Common mistakes

| Mistake | Fix |
|---|---|
| Duplicate PR | `gh pr view` first; update with `gh pr edit` |
| Draft PR | The reviewer skips drafts |
| "Tests pass" as evidence | Paste the output and the scenario |
| "Two-way" on a Pey call or a table change | Check the one-way list |
| `cdk diff` missing on an infra PR | Paste it, or say why it couldn't run |
| Stale body after new commits | Rewrite it |
