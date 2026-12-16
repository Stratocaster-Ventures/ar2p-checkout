# Docs index

This repo is the source of truth for AR2P Checkout's docs ([ADR 006](adr/006-repo-is-docs-source-of-truth.md)).
Keeping them current is part of every PR: `.claude/rules/docs.md`.

| If you want to… | Read |
|-----------------|------|
| Take the app over (architecture, deploy from zero, alarms, cost, §15) | [../HANDOVER.md](../HANDOVER.md) |
| Understand the app in 10 minutes | [architecture.md](architecture.md) §1–§5, then [user-stories.md](user-stories.md) |
| Know what's built and what's planned | the **Status** row of each doc in [features/](features/) |
| Change the Charge states or settlement | [features/charge-state-machine.md](features/charge-state-machine.md), [architecture.md §5](architecture.md#5-charge-state-machine), [ADR 005](adr/005-uncertain-push-needs-attention.md) |
| Touch webhook intake | [features/shopify-webhooks.md](features/shopify-webhooks.md), [ADR 004](adr/004-shopify-webhook-dedupe-with-lease.md), [features/gdpr-webhooks.md](features/gdpr-webhooks.md) |
| Build the checkout payment flow (worker, Pey webhooks) | [features/codi-checkout-payment.md](features/codi-checkout-payment.md), [architecture.md §4.1, §6](architecture.md) |
| Build the admin or onboarding | [features/merchant-onboarding.md](features/merchant-onboarding.md), [reference/shopify.md §8](reference/shopify.md#8-merchant-admin-app-home-embedded) |
| Build the Thank-you block | [features/thank-you-extension.md](features/thank-you-extension.md) |
| Change tables, keys, alarms or IAM | [features/data-infra.md](features/data-infra.md), [architecture.md §7–§9](architecture.md#7-data-model-dynamodb-on-demand) |
| Use a Shopify field, scope, topic or mutation | [reference/shopify.md](reference/shopify.md) (pinned `2026-10`) |
| Deploy your own copy (AWS, Shopify app, context flags) | [reference/self-host.md](reference/self-host.md) |
| Operate a stage: alarms, DLQ, stuck charges, secret rotation, disabling payments, refunds | [reference/runbook.md](reference/runbook.md) |
| Third-party components and licenses (hackathon declaration) | [third-party.md](third-party.md) |
| Write or run tests | [reference/testing.md](reference/testing.md), `.claude/rules/testing.md` |
| Check what a PR owes beyond code | [conventions/definition-of-done.md](conventions/definition-of-done.md) |
| Find an unknown or a known contradiction | [open-questions.md](open-questions.md) |
| See why something is the way it is | [adr/](adr/) (template: [000-template.md](adr/000-template.md)) |
| Run a spike, or see what was checked live | [spikes/S02-S04-steps.md](spikes/S02-S04-steps.md) (status table at the top), [S02](spikes/S02-install-token-exchange.md), [S04](spikes/S04-draft-orders.md) |
| Know what a term means (Charge, numRef, shopKey, mark paid…) | [glossary.md](glossary.md) |

Shared material lives in the `ar2p` repo's `docs/`: the Pey API reference, the `dev.ar2p.codi_push` protocol and the
spending mandate, and the MCP server. Pey fields come only from `spec/pey-openapi.json` (pinned copy here) and that
reference.

## Layout

```
architecture.md      components, tenancy, flows, Charge FSM, money/phone, data model, envs, observability
user-stories.md      US-NN with Given/When/Then
adr/                 decisions, NNN-title.md
features/            one doc per feature, from _template.md
reference/           shopify.md, testing.md, runbook.md, self-host.md
open-questions.md    unknowns with safe defaults; contradictions to resolve
glossary.md          ubiquitous language: term, meaning, name in code, Spanish UI term
conventions/         definition of done
spikes/              SNN-*.md write-ups
```
