## Summary
<!-- 1–3 bullets: what changed and why. One summary view (call tree, state diagram, pseudocode) if it helps. -->

-

## Spec
<!-- Link the feature doc (docs/features/…) and ADR (docs/adr/NNN-…) this PR follows, and the user stories (US-NN)
     it implements. "N/A — <reason>" for trivial PRs. -->

## How to verify
<!--
Commands a reviewer can run locally, no AWS account, never live Pey. Paste trimmed output + exit codes.
Check pasted logs for keys, Authorization headers and unmasked phones first.
-->

- [ ] `make check` → exit 0
- [ ] `make up && make dev` then `make e2e-local` → exit 0 (scenarios: …)
- [ ] `make synth` → exit 0 (infra changes)

## Tests added
<!-- Test names and what each proves. Include the "runs twice → one effect" test for side-effecting handlers. -->

-

## Risk
<!-- Door: one-way | two-way, and why. Blast radius: which shops, flows, webhook topics, tables. -->

## Rollback
<!-- Revert + redeploy, disable switch (per shop / global), or what must be fixed by hand. -->

## Completeness
<!-- Delete rows that don't apply. Full table: docs/conventions/definition-of-done.md -->

- [ ] Docs updated per `.claude/rules/docs.md` (feature doc + Status, user stories, ADR, architecture); new unknowns in
      `docs/open-questions.md`
- [ ] Idempotency considered: what happens if this runs twice, and a test proves it
- [ ] No secrets or real phone numbers in the diff; logs structured, phones masked `55******78`
- [ ] Pey/Shopify fields verified against `spec/pey-openapi.json` / the pinned API version (contract tests)
- [ ] Infra: `cdk diff` pasted below; no IAM `*`; DLQ/alarms for new queues

<details><summary>cdk diff</summary>

```
```

</details>

## Needs a human after merge
<!-- Steps CI can't do: create/rotate a secret, cdk deploy, Shopify dashboard config, live $0.01 run. "none" if none. -->
