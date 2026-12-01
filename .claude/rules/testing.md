---
paths:
  - "**/tests/**"
  - "**/test_*.py"
  - "**/*_test.py"
  - "**/conftest.py"
---

# Testing

Full technique: `.claude/skills/writing-valuable-tests/SKILL.md`. Layers and scenarios: `docs/reference/testing.md`.

- Layers: **unit** (pure logic), **contract** (requests/responses validated against `spec/pey-openapi.json`),
  **simulated end-to-end** (Pey simulator / Prism, DynamoDB Local or moto), **live $0.01** (manual, Jose present,
  never in CI).
- **No test may reach `https://api.pey.mx` or real AWS.** Use a fake base URL (`https://pey.test`), `respx`, `moto`,
  DynamoDB Local. A `conftest.py` guard fails the session if `PEY_API_KEY` is set.
- Every handler with a side effect has a "runs twice → one effect" test.
- Money and phone code get boundary and hypothesis tests. FSM: every allowed transition, every forbidden one raises.
- Mock only what you don't own, at the HTTP or AWS-API layer. Don't `patch` your own functions to assert calls.
- Fixtures use placeholders only: phone `0000000000`, key `test-key-not-real`, webhook secrets generated in the
  test. Never copy a value from anywhere real.
- Coverage targets: ≥ 90% on `ar2p.pey`, `ar2p.mandate` and the charge FSM; ≥ 70% overall.
- A failing test is fixed or deleted with a reason, never `skip`ped silently. `xfail` needs a `reason=` and an
  `docs/open-questions.md` entry.
