# 014: An open tier lets any UCP agent complete with a phone, behind a shop opt-in

Status: proposed (Dec 12, 2026). Spike: [S21](../spikes/S21-open-codi-handler.md).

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
  - a tier-open amount cap ($2,000 MXN by default, per shop, at most $5,000)
  - rate limits per phone (3 per 10 min, 10 per day, across shops), per shop (30 per hour), per checkout (3 pushes
    in total), per IP on create (20 per 10 min) and per claimed profile (60 per hour)
  - abuse logs with a masked phone, plus a metric and an alarm
- **The agent's identity is a key, not trust.** An agent may send no profile. When it sends one, we will fetch and
  validate it as UCP requires, and use it only for rate limits and logs.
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
- New infra: a `RateLimits` DynamoDB table (TTL), a metric and an alarm. New UI: the app-home toggle and its copy.
- The feature doc's AC3 changes from "every route 403" to "403 unless the shop opted in", and new ACs cover the
  open tier.
- The `ar2p` handler spec's "Unsupported" clause (SHOULD NOT advertise to platforms that didn't negotiate
  `codi_approval`) needs an amendment for tier open (Q-S21-NEGOTIATION).
- The live guards are untouched: outside prod, every open-tier push is still 0.01 MXN to `CODI_TEST_PHONE`.
