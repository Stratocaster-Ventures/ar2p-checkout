# 011: A Pey double on a deployed stage gets a fake key and only the simulator phone

Status: proposed (Dec 4, 2026)

## Context

The first live test on dev (Dec 4) was refused by Pey with `INVALID_STATE`: the receiving CoDi account was still
pending its Banxico registration. The backup demo must still show the real store, the real app and a real agent
host, with only Pey swapped for the `ar2p` simulator, which runs on the maintainer's machine behind a tunnel.
Until now, `-c pey_base_url=…` gave the worker the double's URL but still sent it **the shop's real key**, and it
set no test phone, so every push was refused.

## Decision

- `-c pey_base_url=https://…` (non-prod only) sets `PEY_BASE_URL` and `CODI_TEST_PHONE=0000000001` (the
  simulator's "pays after N s" placeholder) on the worker and the UCP API.
- Outside prod, `worker.pey_client` sends `sim-key-not-real` whenever `PEY_BASE_URL` is set, so the merchant's key
  never reaches a double or a tunnel.
- With a double, `PEY_MAX_LIVE_AMOUNT` is Pey's own limit (1,000,000 MXN) instead of 0.01: no money can move
  (fake key, never a `pey.mx` host), and demo carts cost more than a centavo. The phone guard stays.
- Synth fails for a non-https URL or any `pey.mx` host, and when `peyLive=true` is set as well (ADR 010).
- The platform side is `ar2p` ADR 009. Run book: `ar2p` `docs/reference/testing.md` §5b.
- Since Dec 8, `ar2p` ADR 010 hosts the double on Lambda in the platform stack (`-c peySim=true`). Its `/store`
  tenant signs with an operator-seeded copy of this store's webhook secret, so this app's key policy stays
  unchanged. That double refuses the public fake key: with `-c peySimTokenSecretArn=…`, the Pey callers send its
  generated token, read from Secrets Manager (`worker.sim_key`), and still never the shop's key. Point
  `pey_base_url` at its `PeySimStoreUrl` output (`testing.md` §5c). The "Host the simulator on
  Lambda" alternative below was rejected before that.

## Alternatives

| Option | Why not |
|--------|---------|
| Keep sending the shop's key to the double | It would cross a third-party tunnel, for nothing: the simulator accepts any key. |
| Host the simulator on Lambda | Its timer and webhook sender need a long-lived process. |

## Consequences

- With the double on, dev charges no one: the only phone it allows is a placeholder.
- Switching between live and the double is a redeploy.
