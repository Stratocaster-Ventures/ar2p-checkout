# 015: Open payers on the demo stack (any phone, still $0.01)

Status: proposed (Dec 14, 2026)

## Context

On the live demo stack ([ADR 010](010-live-pey-outside-prod-by-opt-in.md)) the Pey client only charges
`CODI_TEST_PHONE`, so a hackathon judge who places a $0.01 order on the demo store gets no CoDi request: the order
stays pending. The maintainer approved (Dec 14) letting judges pay $0.01 from their own phone on the demo stack only.
Spec: [codi-checkout-payment](../features/codi-checkout-payment.md); US-10.

## Decision

- CDK context `openPayers` (default off). With `peyLive=true` on a non-prod stage it adds `OPEN_PAYERS=1` to every
  Lambda that builds a Pey client from `pey_live_env`: the worker, the UCP Lambda and the app home. Synth fails if
  `openPayers=true` is set on prod or without `peyLive` (including a Pey double).
- `worker.pey_client(shop, payer=…)`: when `OPEN_PAYERS=1`, the stage isn't prod and a payer is given, the client's
  allowlist is `{payer}`, the one phone it will charge. Otherwise it is unchanged (`CODI_TEST_PHONE` only). The
  `PeyClient` guard stays the enforcement point, and `PEY_MAX_LIVE_AMOUNT=0.01` is untouched.
- Storefront limits, counted in `payment.push_charge` before any client or push intent, only when open payers is on:
  3 pushes per phone per 10 min (`phone10m`, shared with tier 0), 5 per phone per day (`openphoneday`), 200 per shop
  per day (`openshopday`). Over a limit → `FAILED` with `rate_limited`; counters missing or failing →
  `FAILED` with `limit_unavailable` (fail closed). A warning log `charge.failed` with the masked phone.
- Tier 0 already counts its own limits, so it calls `push_charge(rate_limit=False)`; the AR2P platform tier is
  counted like the storefront. Counters reuse the `RateLimits` table and HMAC pepper (`limits.from_env()`); the worker
  gets `RATE_LIMITS_TABLE` and `UpdateItem` on it only when the flag is on.
- The Thank-you block already shows "No se pudo cobrar" for any `FAILED` charge; no new copy.

## Alternatives

| Option | Why not |
|--------|---------|
| Keep test phone only; judges watch the video | Judges can't try the real flow, which is the bounty's point |
| An allowlist of judges' phones passed at deploy | We don't have their numbers, and collecting them means storing real phones |
| Open payers without limits | Anyone could spam CoDi pushes to arbitrary phones from our store |

## Consequences

- Risk: a stranger can send CoDi requests to someone else's phone from the demo store. Bounded by the limits above
  (3 per 10 min, 5 a day per phone, 200 a day for the shop); each request still needs the payer's bank approval.
- Money: at most 0.01 MXN per charge, always into the store's own Pey account (ADR 002), never `bankAccountId`.
- Off switch: redeploy without `-c openPayers=true`; behavior returns to ADR 010 exactly.
- Shortcuts: fixed windows (up to 2x a limit across a boundary); a counter is spent even if the push then fails; a
  worker container whose secret read failed at cold start refuses open-payer pushes until Lambda recycles it.
