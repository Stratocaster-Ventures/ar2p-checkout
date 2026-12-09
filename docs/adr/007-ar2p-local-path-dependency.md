# 007: Depend on `ar2p` through an opt-in local path until it can be installed

Status: accepted (Dec 1, 2026, PR #7). Update Dec 8: CI now checks out `ar2p` `main` with a read-only
deploy key (secret `AR2P_DEPLOY_KEY`) and runs `make ar2p-link`, so the "CI has no link" bullets below no longer
apply in CI; `tests/conftest.py` fails a CI run (`CI=true`) that lacks `ar2p`. The local path setup is unchanged.

## Context

The checkout path must use the `ar2p` library for the Pey client, money and phone helpers and Pey webhook
verification and dedupe. Copying that code here would fork the real-money guards. But `ar2p` is a private repo,
and its client (`ar2p` PR #3) and webhooks (`ar2p` PR #2) haven't merged, so there is no tag to pin and CI has no
credentials to fetch it (Q-AR2P-DEP). `make check` must stay green both locally and in CI. Feature:
[CoDi payment in the checkout](../features/codi-checkout-payment.md). Stories: US-10, US-11, US-15.

## Decision

- `ar2p` is in an **opt-in uv dependency group** `ar2p`, sourced from `vendor/ar2p`, an editable path.
  `vendor/` is gitignored. Locally, `make ar2p-link AR2P=/path/to/ar2p-checkout-of-ar2p` creates the symlink
  `vendor/ar2p` (pointing at `packages/py/ar2p`) and syncs the group.
- The Makefile adds `--group ar2p` only when `vendor/ar2p/pyproject.toml` exists. It always runs `uv run --frozen`,
  so a checkout without the link never re-resolves the lock (which would fail on the missing path).
- **CI** has no link:
  - `tests/payment/` skips as a whole through `pytest.importorskip(..., reason="Q-AR2P-DEP: …")`.
  - mypy treats `ar2p.*` as missing imports (`Any`). Locally the same code is fully type-checked.
  - `make synth` bundles the Lambdas without `ar2p` only because CI sets `AR2P_BUNDLE_OPTIONAL=1`. Anywhere else, a
    bundle without `ar2p` fails, so a deploy can't ship Lambdas that crash on import.
- The Lambda bundle installs `ar2p` with `--no-deps`. Its runtime deps (`httpx`, `pydantic`, `standardwebhooks`)
  come from the locked export, so `standardwebhooks` is listed in `app/pyproject.toml`.

## Alternatives

| Option | Why not |
|--------|---------|
| Vendor (copy) `ar2p` into this repo | Forks the money guards and webhook verification; the brief forbids it |
| A git dependency on a commit of the private repo | CI can't fetch it without a token (Q-AR2P-DEP), and the commit would have to be pushed to `ar2p` from here |
| A required path dependency | `uv sync`/`uv run` fail in CI and every other checkout without the path |
| A CI deploy key or fine-grained token now | Needs the maintainer (a secret and repo settings); still the right end state |

## Consequences

- Locally everything runs: unit, property, contract and e2e tests, full mypy, and a real bundle.
- CI is weaker until Q-AR2P-DEP is answered: the payment tests don't run and `ar2p` calls aren't type-checked
  there. The skip reason names Q-AR2P-DEP, so the gap is visible in every CI log.
- When `ar2p` is installable, replace the group and source with a pinned dependency in `app/pyproject.toml`, delete
  `AR2P_BUNDLE_OPTIONAL`, the mypy override, the `importorskip` and `make ar2p-link`, and accept this ADR as
  superseded.
