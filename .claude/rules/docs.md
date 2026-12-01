# Docs

The repo is the source of truth for the app's docs ([ADR 006](../../docs/adr/006-repo-is-docs-source-of-truth.md)).
A behavior change without its doc update is a review finding (`REVIEW.md`). Update docs **in the same PR** as the
code. Never point at the old planning pack (`../docs/`) as a source.

## Which doc for which change

| You changed… | Update |
|--------------|--------|
| What a feature does, its edge cases or tests | Its `docs/features/<feature>.md` (behavior, edge cases, tests) |
| A feature's state (PR opened, merged, cut) | The **Status** row: `planned` → `in PR #n` → `shipped (PR #n, date)` |
| Something a user (merchant, shopper, operator) can do or see | `docs/user-stories.md`: edit the story's Given/When/Then; add a new `US-NN` (next free number in its group); never renumber |
| A component, route, flow, state, transition, table, key, GSI, alarm or metric | `docs/architecture.md` (the matching section; keep the mermaid diagrams true) |
| A Shopify version, scope, topic, field, mutation or the TOML | `docs/reference/shopify.md` |
| A test layer, scenario (`E…`) or the readiness checklist | `docs/reference/testing.md` |
| Spanish user-facing copy | The feature doc's copy table (exact strings) |
| An unknown you hit, or a default you assumed | `docs/open-questions.md` (owner, how to answer, default); move it to **Answered** when settled |
| Two sources that disagree | A row in `docs/open-questions.md` → *Contradictions to resolve*; don't pick one silently |

## Decisions

- Write an ADR (`docs/adr/NNN-title.md` from `000-template.md`) when you choose between real alternatives that a
  later reader would question: a data shape, an idempotency scheme, a retry rule, a security boundary, a dependency.
- Status `proposed` while in a PR, `accepted` when Jose merges, `superseded by NNN` when replaced (edit the old one's
  status line only; never delete an ADR).
- Link the ADR from the feature doc's **Related** row.

## PRs

- The PR template's **Spec** links the feature doc; the summary names the user stories it implements (`US-NN`).
- New feature: copy `docs/features/_template.md`, add it to `docs/README.md`.
- Before opening a PR: `grep -rn '<changed name>' docs/` and fix every doc that describes the old behavior.
- Relative links must resolve; quote no secrets and no real phone numbers (`55XXXXXXXX`).
