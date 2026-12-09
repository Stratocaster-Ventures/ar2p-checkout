# 010: Live Pey outside prod only by explicit opt-in, guards stay

Status: proposed (Dec 2, 2026)

## Context

Pey has no sandbox. Until now only `prod` built its Pey client with `live=True`; on `dev` the client refused
`https://api.pey.mx` (fail closed) unless a Pey double was named with `-c pey_base_url=…`. That made the dev store
unable to send a real $0.01 push, and the app home's key check ([merchant-onboarding](../features/merchant-onboarding.md),
US-02) could only save dev keys unverified. The maintainer decided (Dec 2) that dev may talk to live Pey, but only when the
deploy says so explicitly and with the money guards intact.

## Decision

- CDK context `peyLive` (default false) and `codiTestPhone` (no default, passed at deploy time:
  `cdk deploy -c stage=dev -c peyLive=true -c codiTestPhone=$CODI_TEST_PHONE`; never committed).
- `peyLive=true` on a non-prod stage sets `PEY_LIVE=1` and `CODI_TEST_PHONE` on the worker, the app home, and the
  UCP Lambda (it reuses the worker's environment and client). Synth fails if `codiTestPhone` is missing or not 10
  digits, or if `pey_base_url` is also set.
- At runtime `pey_setup.pey_live()` (prod, or `PEY_LIVE=1`) decides `live=True`, shared by `worker.pey_client` and
  the app home's key check (`GET /transaction/api-key`, which moves no money).
- The `PeyClient` non-prod guards are unchanged and still apply: `PEY_MAX_LIVE_AMOUNT=0.01` and
  `allowed_phones={CODI_TEST_PHONE}` (no phone → every push refused). Prod is unchanged; `peyLive` is ignored there.
- `peyLive=false` (or absent) keeps the previous behavior exactly.

## Alternatives

| Option | Why not |
|--------|---------|
| Keep dev mock-only; live only via a standalone live-test script (never written) | The installed dev store can't run its real checkout or verify a merchant key |
| A dev "prod-like" flag that also lifts the guards | One mistyped deploy could charge real buyers real amounts from a dev stack |
| Put the test phone in `cdk.json` | A real phone number in the repo (CLAUDE.md §0.2) |

## Consequences

- A dev deploy with `peyLive=true` sends real pushes (≤ 0.01 MXN, only to `CODI_TEST_PHONE`) and verifies keys
  with Pey. The test phone sits in that stack's Lambda environment and synthesized template (`infra/cdk.out/`,
  gitignored), not in git.
- Tests: `infra/tests/test_app_stack.py` (off by default, never on prod, env on worker and app home, synth fails
  without a phone or with a double), `tests/payment/test_worker.py` (live dev client still refuses 0.02 MXN and other
  phones), `tests/test_pey_setup.py` (key check runs on prod and on dev with `PEY_LIVE=1`, against a fake base URL).
- Docs: [architecture.md §8](../architecture.md#8-environments-and-deployment), merchant-onboarding (live key check),
  Q-PEY-KEY-UNVERIFIED answered.
- With `peyLive=true`, `cdk diff` and the Lambda console show `CODI_TEST_PHONE`. Redact it (`55XXXXXXXX`) before pasting a
  `cdk diff` into a PR (definition of done).
