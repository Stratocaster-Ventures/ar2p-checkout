# 006: This repo is the source of truth for the app's docs

Status: accepted (Dec 1, 2026)

## Context

Until Dec 1 the app was described by a planning pack one level up (`../docs/`, not a git repo). PRs couldn't update
it, so every PR ended with "Maintainer, please copy this into the planning docs", and the docs drifted from the code
(PR #1, #3 and #4 all list doc edits they couldn't make). A new agent session, or the maintainer months later, must be able to
understand the app from the repo alone. The open core `ar2p` makes the same move with the same layout.

## Decision

The layout:

```
CLAUDE.md                 short agent entry point: map, commands, critical rules, "change X → update Y"
REVIEW.md                 AI reviewer policy
README.md                 for humans
docs/README.md            index: what to read for which task
docs/architecture.md      components, tenancy, flows, state machine, data model, envs, observability
docs/user-stories.md      US-NN, Given/When/Then
docs/adr/NNN-*.md         decisions (000-template.md)
docs/features/*.md        one per feature, with Status (planned | in PR #n | shipped)
docs/reference/*.md       Shopify and testing reference
docs/open-questions.md    technical unknowns with a safe default
docs/conventions/         definition of done
docs/spikes/              spike write-ups
.claude/rules/docs.md     the doc-maintenance rule
```

The rule: a PR that changes behavior updates its feature doc, the user stories it affects, and (if it made a
decision) adds an ADR, in the same PR. Details in `.claude/rules/docs.md`. The reviewer treats a missing update as a
finding (`REVIEW.md`). The planning pack's `SHOPIFY_APP.md` carries a "moved" banner and is no longer maintained.

## Alternatives

| Option | Why not |
|--------|---------|
| Keep the planning pack as the source | Not versioned, not reviewable, not visible to CI or the PR reviewer |
| A wiki or external doc tool | Same drift; the agent can't update it in the PR |
| Docs only as code comments and co-located READMEs | No place for cross-cutting flows, stories and decisions |

## Consequences

- Every PR may touch `docs/`; reviewers check it.
- Shared, cross-repo material (Pey API, open protocol, MCP server) lives in the `ar2p` repo; this repo links to it
  and keeps only the app's view.
- Content was ported from `SHOPIFY_APP.md`, `ARCHITECTURE.md`, `TESTING.md` and `OPEN_QUESTIONS.md` as of Dec 1.
  Where those disagreed with PR code, the disagreement is listed in [open questions](../open-questions.md#contradictions-to-resolve)
  instead of silently resolved.
