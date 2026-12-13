# 014: An open tier lets any UCP agent complete with a phone, behind a shop opt-in

Status: proposed (Dec 12, 2026; built in PR #42 (S21)). Spike: [S21](../spikes/S21-open-codi-handler.md). Feature:
[ucp-business-endpoint](../features/ucp-business-endpoint.md) AC3, AC13–AC22; [merchant-onboarding §5](../features/merchant-onboarding.md).

## Context

The UCP endpoint ([ucp-business-endpoint](../features/ucp-business-endpoint.md), AC3) answers 403 to every agent
except the one configured AR2P platform, and `complete` needs that platform's ES256 purchase authorization (a
spending mandate). An agent that has nothing from AR2P installed can read the store's agents.md and build a cart
through Shopify's own endpoint, but it can only hand off a `continue_url`. Shopify's UCP profile lists only
Shopify's handlers, and we found no API that lets an app add one.

Three things make an open tier possible:

- **UCP lets us accept unregistered agents.** "Businesses SHOULD authenticate platforms" is a recommendation, and
  "any platform with a discoverable profile can interact with any business without prior registration".
- **Our handler spec already covers it.** Its "Bind" step says: "Without a mandate the business relies on bank
  approval alone."
- **No credential can move money.** Every CoDi request still needs the payer to approve it in their bank app.

The risk is unsolicited push requests to phones that aren't the shopper's (spam), sent under the merchant's name.

## Decision

- **Two tiers on the same routes.** `UCP-Agent` equal to the configured platform keeps tier `platform`, unchanged
  (mandate JWS at complete). Any other agent, or none, is tier `open`, but **only** on a shop with
  `agentOpenEnabled` (app-home toggle, off by default). Otherwise the 403 stays.
- **Tier open completes with the `codi_phone` instrument alone**, with no new instrument or schema version. A
  fresh request id per complete (`t0_…`) replaces the JWS `jti`. Every downstream check runs unchanged:
  - the self-test gate
  - `guard_refuses` (the live 0.01 MXN cap and `CODI_TEST_PHONE` outside prod)
  - the RECEIPT terms check
  - the claim lease and the Charge FSM (one open push per checkout)
  - ADR 005
- **Guardrails before any order or push:**
  - a tier-open amount cap: $2,000 MXN by default, one stack value (`-c tier0MaxCentavos=…` →
    `TIER0_MAX_CENTAVOS`). We dropped the per-shop cap the spike proposed: nothing needs it before a merchant asks.
  - rate limits per phone (3 per 10 min, 10 per day, across shops), per shop (30 per hour), per checkout (3 pushes
    in total), per IP on create (20 per 10 min, API Gateway's `sourceIp`) and per (verified profile, IP) (60 per hour,
    `GET` polling not counted, because the handler asks agents to poll every 2–3 s; the IP in the key means
    naming someone else's profile can't lock it out)
  - a checkout keeps the tier that created it: the platform's profile URL is only a claim until the JWS at
    complete, so a checkout created under it can't be completed as tier 0 (and vice versa)
  - counters: fixed windows in a `RateLimits` table, one conditional `ADD` each, keyed by an HMAC of the subject
    (key derived from the app's client secret), so no phone or IP is stored. Attempts count, refused ones too. A
    counter store error refuses (fail closed).
  - abuse logs `ucp.tier0.*` with a masked phone, the claimed profile host and the IP family, plus the
    `Tier0Pushes` metric and the `Tier0PushSpike` alarm (> 20 an hour)
- **The agent's identity is a key, not trust.** An agent may send no profile (anonymous). When it sends one, we
  fetch and validate it as UCP requires (https, no redirects, public IPs only, 3 s, 128 KiB, cached 5 min / 60 s)
  and, as the spec says, refuse the request if that fails (`invalid_profile_url` 400, `profile_unreachable` 424,
  `profile_malformed` 422). A valid profile is only a rate-limit key and a log field.
- **The response says what to do.** A tier-0 `complete_in_progress` adds an `info` message `await_bank_approval`
  ("Pide al comprador que apruebe…"), since the agent negotiated no `dev.ar2p.codi_approval`. The `ar2p` handler
  spec now allows this open trust level (companion PR, Q-S21-NEGOTIATION answered).
- **Discovery** is the store's agents.md section (ADR 013), which also serves `/llms.txt`.

## Alternatives

| Option | Why not |
|--------|---------|
| Keep the platform-only allowlist | Outside agents can only hand off to the web checkout. This misses the standards-native story (pluggable handler, local rail, bank approval as consent). |
| Open tier only for agents with a verified, signed profile | Few agents publish one today. Signatures prove which agent sent the request, not that the shopper consented. Consent is the bank approval either way. We keep the profile as a rate-limit key and leave a later "verified" tier possible. |
| A new v2 "tier-0" instrument | The v1 `codi_phone` instrument is already valid without a mandate. A new type would break the platforms we already have and add nothing. |
| Register the handler in Shopify's UCP profile | No documented API or extension (S21 §2). Q-S21-SHOPIFY-HANDLER. |
| Open to every shop by default | Pushes go out under the merchant's name and Pey key, so the merchant must choose it. |

## Consequences

- An agent can make the shopper's phone receive a request from an opted-in store. The limits bound how many, and
  only the phone owner can pay.
- New infra: a `RateLimits` DynamoDB table (TTL `expiresAt`, UCP Lambda `UpdateItem` only), the `Tier0Pushes`
  metric and the `Tier0PushSpike` alarm. New UI: the app-home switch (step 5) and an agents.md variant.
- The feature doc's AC3 is per tier now, and AC13–AC22 cover the open tier.
- Rollback is per shop: turn the switch off (or `agentOpenEnabled = false`); with the flag off the code is inert.
- The live guards are untouched: outside prod, every open-tier push is still 0.01 MXN to `CODI_TEST_PHONE`.
