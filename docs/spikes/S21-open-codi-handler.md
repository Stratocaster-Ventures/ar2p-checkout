# S21: Open `dev.ar2p.codi_push` to any UCP agent (trust tier 0)

| | |
|---|---|
| **Date** | Dec 12, 2026 (time-box 2 h) |
| **Status** | Prototype green offline (`tests/ucp/test_open_tier.py`, `make check` 702 passed). Nothing deployed, no live Pey. Built in PR #42 (S21) (T1–T9, T11); T10 (MCP binding) not built. |
| **Decision** | [ADR 014](../adr/014-open-tier-for-any-ucp-agent.md) (proposed) |
| **Answers / opens** | Q-UCP-AGENT-AUTH (partly), new Q-S21-* in [open-questions](../open-questions.md) |

## Question

Can an agent with nothing from AR2P installed find a store's `dev.ar2p.codi_push` handler, build a cart, and
**complete** with only the shopper's phone, with the bank-app approval as the only consent? What does the spec allow,
how do agents discover us, which guardrails are needed, and what does the full build cost?

## What I did

- Read the UCP 2026-08-25 overview, payment-handler guide, checkout REST binding and signatures pages, plus the
  shopify.dev agent pages (Checkout MCP, Shop Pay handler, auth and rate limiting, `agents.md.liquid`). Quotes and
  URLs are below.
- Re-read our handler spec (`ar2p` `spec/handlers/codi_push/index.md`) and the instrument and credential schemas.
- Prototyped a tier-0 `complete` behind a per-shop flag (diff: about 25 lines in `shops.py`, `ucp/api.py`,
  `ucp/common.py` and `ucp/checkouts.py`).
- Drove it with a scripted anonymous agent against the existing doubles (moto, `FakeShopify`, `FakePey`), with no
  `UCP-Agent` header and with an unknown profile: profile → search → create → complete with a phone → push → Pey
  webhook settle → `GET` shows `completed`.

## Result

### 1. Spec fit: yes, with no new instrument

- **Advertising a third-party handler.** A business lists handlers in its profile under `ucp.payment_handlers`,
  a map keyed by reverse-domain name. Only `id` and `version` are required; `spec`, `schema`,
  `available_instruments` and `config` are optional (ucp.dev/specification/overview,
  ucp.dev/specification/payment/guide). The guide's checklist only asks that the "Handler name follows reverse-DNS
  convention" and that "All schema URLs match namespace authority". `dev.ar2p.codi_push` on `ar2p.dev` meets both.
  Our profile already does this.
- **Completing with it.** The REST complete body is `payment.instruments[]` with `{id, handler_id, type,
  credential}`, and "A checkout submission MUST contain exactly one payment instrument". The credential base schema
  is a "type discriminator only", and handlers extend it with `allOf`.
- **Our credential needs no tier-0 change.** `codi_phone_credential.json` is `{type: "codi_phone",
  phone_number: "^[0-9]{10}$"}` and is already a valid UCP credential. Our handler spec already covers this case,
  step 3 "Bind": "Without a mandate the business relies on bank approval alone." Processing step 4 already sets a
  per-phone rate limit (3 per 10 minutes). **No v2 instrument is needed.**
- **Async push.** UCP has no notion of request-to-pay or pending. It does have `complete_in_progress` ("The response
  MUST NOT contain `order`") with bounded Get polling, and our `await_bank_approval` Action builds on that.
  - Contradiction: our handler spec says a platform that didn't negotiate `dev.ar2p.codi_approval` "can't complete"
    and that the business "SHOULD NOT advertise the handler to it". An anonymous agent negotiates nothing.
    Q-S21-NEGOTIATION proposes the amendment.
- **Agent identity.**
  - Header: `UCP-Agent: profile="…"` (RFC 8941 dictionary); over MCP it is `meta["ucp-agent"].profile`.
  - "Businesses MUST fetch and validate the platform profile unless already cached."
  - Signing is optional: "Platforms SHOULD sign all requests" (RFC 9421, ES256), and "Businesses SHOULD
    authenticate platforms".
  - The spec even says "any platform with a discoverable profile can interact with any business without prior
    registration", and businesses "MAY enforce additional rules" such as rate limits.
  - So accepting an agent that sent no profile, or an unverified one, is our policy choice, not a spec violation.
    When a profile *is* sent, the spec wants us to fetch and validate it (task T7 below).

### 2. Discovery: agents.md (already live) is the only surface that works

| Option | Evidence | Verdict |
|---|---|---|
| Shopify's UCP profile (`/.well-known/ucp`, `/api/ucp/mcp`) | "Shopify automatically advertises all UCP payment handlers on your behalf" (shopify.dev Shop Pay handler page). We found **no** API or extension that lets an app add a handler. Checkout UI extensions "can't add, remove, or modify available payment methods". `complete_checkout` on Shopify's endpoint needs a Bearer token "granted the required permission". | Not possible today. Q-S21-SHOPIFY-HANDLER |
| **agents.md** | "Shopify manages an `agents.md` file by default for every store", and our theme template already adds the CoDi section (ADR 013). An outside agent read the store on Dec 12. | **Recommended.** |
| `llms.txt` | `/llms.txt` and `/llms-full.txt` "mirror the content of `/agents.md` by default". A theme `agents.md.liquid` replaces all three (`agents_md.py`). | Comes free with agents.md |
| `/.well-known/ucp` on the app domain | UCP discovery is the *business's* origin. Agents start at the store domain, not `app.ar2p.dev`. | Low value. At most a pointer later. |

Caveat: a password-protected storefront redirects `/agents.md` to `/password`. For the live test, either remove
the dev-store password or put the profile URL in the prompt (see the prompt below).

### 3. Prototype: green

- `Shop.agent_open` reads the `agentOpenEnabled` attribute on `Shops`. Missing means off, so it fails closed.
- `api.route` picks a tier:
  - `UCP-Agent` equals the configured platform: tier `platform`, unchanged, and the mandate JWS is still required.
  - Otherwise, if the shop flag is on: tier `open`.
  - Otherwise: 403, as today.
- Each open-tier request logs `ucp.open_tier` with the claimed profile or `anonymous`, never the phone.
- `_authorize` in the open tier skips the JWS. Instead it caps the amount (`OPEN_MAX_CENTAVOS`, $2,000) and mints a
  request id `t0_<uuid>`. Everything downstream is unchanged and still runs:
  - the self-test gate
  - `payment.guard_refuses` (the 0.01 cap and `CODI_TEST_PHONE` outside prod, **untouched**)
  - the RECEIPT terms check
  - the claim lease and the Charge FSM (one open push per checkout; a repeated complete sends nothing)
  - ADR 005 for an uncertain push
- Tests (`test_open_tier.py`):
  - The anonymous and unknown-profile agent flow ends paid, with exactly 1 push.
  - Without the flag, a stranger gets a 403 and Shopify is never called.
  - Over the cap: `payment_failed`, with no draft completion and no push.
  - The platform header on an open shop still needs its mandate (`AUTH_MISSING`).

Not built in the spike: rate limits, profile verification, the app-home toggle, and the agents.md wording.

### 4. Guardrails (design, numbers for the build)

| Guard | Value | Where |
|---|---|---|
| Merchant opt-in | `agentOpenEnabled` on `Shops`, off by default. App-home toggle "Permitir que cualquier agente cobre con CoDi" with the cap shown. | `app_home.py` |
| Tier-0 amount cap | $2,000 MXN default, per-shop `agentOpenMaxCentavos` ≤ $5,000. The mandate tier keeps `max_amount`. The live guards (0.01 MXN cap, `CODI_TEST_PHONE`) still apply outside prod. | `checkouts._authorize` |
| Pushes per phone (all shops) | 3 / 10 min, 10 / day (handler spec step 4) | new `RateLimits` table, TTL |
| Pushes per shop (tier 0) | 30 / hour, alarm at 20 | same |
| Pushes per checkout | 1 open at a time (FSM), 3 in total (resends after expiry) | Checkouts row counter |
| Checkout creates per source IP | 20 / 10 min | same table; API GW stage throttle stays |
| Requests per claimed agent profile | 60 / hour (a claim, so it is a weak signal) | same |
| Push copy | Concept `{display_name} Pedido {ref}`. The bank shows the beneficiary and the amount. The Action's `instructions_es` names the store and the total. | unchanged |
| Abuse log | `ucp.open_tier` (route, shop, claimed profile, IP), `ucp.open_push` (masked phone `55******78`, an HMAC of the phone for counting). Metric `OpenTierPushes` per shop. | `api.py`, metrics |

Route auth after the change:

- profile: public, as today
- search, create, get and update: open on an opted-in shop
- `complete`: open on an opted-in shop with the `codi_phone` instrument alone
- the platform tier: unchanged

## Decision

Build it, behind the shop opt-in, with the guards above ([ADR 014](../adr/014-open-tier-for-any-ucp-agent.md)).
Discovery goes through agents.md. Accept anonymous agents. When an agent sends a profile, verify it later (T7).
Treat a profile as a rate-limit key, not as trust.

## Effort plan (full build)

| # | Task (≤ ½ day each) | Files | Tests |
|---|---|---|---|
| T1 | Harden the spike: per-shop cap attribute, refusal copy in the feature doc | `shops.py`, `ucp/common.py`, `ucp/checkouts.py` | cap boundary (= cap, cap + 1) |
| T2 | `RateLimits` table (pk `key`, TTL `expiresAt`, conditional `ADD`), with grants and env | `infra/ar2p_checkout_infra/ucp_api.py`, new `ucp/limits.py` | moto: the 4th push in 10 min is refused, and a retry under the limit still works |
| T3 | Wire limits into the open tier: phone and shop before `draftOrderComplete`, IP and profile on create | `ucp/api.py`, `ucp/checkouts.py` | over limit → recoverable `rate_limited`, no order |
| T4 | Resend cap per checkout (3 pushes) | `ucp/store.py`, `ucp/checkouts.py` | expire ×3 → the 4th complete is refused |
| T5 | App-home toggle, copy, and save in `Shops` (ID-token auth as today) | `app_home.py`, its HTML | toggle round-trip; off → 403 |
| T6 | agents.md tier-0 section: the REST steps, the profile URL and the instrument JSON, in Spanish and English | `agents_md.py` | the existing marker/merge tests and a snapshot |
| T7 | If `UCP-Agent` is sent: fetch and validate the profile (HTTPS, size and time limits, cache 5 min), errors `profile_unreachable` (424) and `profile_malformed` (422). Never trusted, only keyed. | new `ucp/agent_profile.py` | respx: bad URL, slow host, malformed |
| T8 | Metric `OpenTierPushes` and alarm, abuse-log fields | `ucp/api.py`, `infra/…` | `cdk synth` and the stack test |
| T9 | Docs: feature doc AC3 and new ACs, architecture §4.2/§7, US-NN, readiness review | `docs/…` | — |
| T10 | Optional: MCP binding of the business endpoint (UCP `meta["ucp-agent"]`), for agents that only speak MCP | new route | scripted MCP client |
| T11 | `ar2p` spec amendment: tier 0 without negotiation (Q-S21-NEGOTIATION). Do it **after** `feat/mcp-oauth` merges. | `ar2p/spec/handlers/codi_push/index.md` | schema tests |

Estimate: T1–T6, T8 and T9 come to about 4 days. T7 is +½ day, T10 +1 day, T11 +½ day. A minimal live-demo slice
(T1, T3 phone + checkout only, T5, T6) is about 2 days.

## Pre-mortem: "Dec 19, tier 0 failed. Why?"

1. **The agent couldn't POST to our REST endpoint.** It only speaks the store's MCP, or browses with GET.
   Mitigations: T10, the MCP binding. The agents.md text gives copy-paste JSON. The live test checks this first
   (step 1 of the prompt).
2. **Push spam to a stranger's phone, or a complaint to pey.** Mitigations: the per-phone limits across shops, the
   opt-in, the cap, and the abuse log with an alarm. Ask pey whether unsolicited CoDi requests have a policy
   (Q-S21-PEY-SPAM).
3. **The agent never found the handler.** The store is password-protected, the agent read Shopify's
   `/.well-known/ucp` only, or it used the `continue_url` handoff. Mitigations: remove the password for the test,
   put the handler first in the agents.md section, and give the explicit prompt below.
4. **The agent misread the async status.** It called complete again, or told the shopper it was paid.
   Mitigations: a repeated complete is a no-op (a test proves it), and `instructions_es` and `messages` say "aprueba
   en tu app bancaria". Add an info message to the open-tier response (T6/T11).
5. **The live guard blocked the demo.** The total was > 0.01 or the phone wasn't `CODI_TEST_PHONE`. Mitigations:
   the demo product is "Prueba CoDi · un centavo", which doesn't ship, and the prompt uses the test phone. The
   guard's refusal copy already says it is the test cap.

## Live test plan (needs Jose's "go live")

1. Deploy the stack with `peyLive=true` per ADR 010, with the usual dev flags. Set `agentOpenEnabled=true` for the
   dev shop through the app-home toggle (T5), not by hand.
2. Remove the dev-store storefront password, or rely on the explicit URL in the prompt.
3. Run the agent with nothing installed. The prompt (Jose types the real `CODI_TEST_PHONE` in place of
   `55XXXXXXXX`):

> Quiero comprar el producto "Prueba CoDi · un centavo" en la tienda https://ar2p-demo-mx.myshopify.com.
> Lee primero https://ar2p-demo-mx.myshopify.com/agents.md y sigue la sección "Pagar con CoDi (AR2P)": usa el
> perfil UCP de AR2P que ahí aparece (no el checkout de Shopify) para buscar el producto, crear el checkout con
> `POST …/ucp/v1/checkout-sessions` y completarlo con `POST …/checkout-sessions/{id}/complete` usando el handler
> `dev.ar2p.codi_push` y un instrumento `codi_phone` con mi celular 55XXXXXXXX. Manda el encabezado
> `UCP-Agent: profile="https://tu-perfil"` si tienes uno. No me des un enlace de pago: cuando el estado sea
> `complete_in_progress`, dime que apruebe en mi app bancaria y consulta el checkout cada pocos segundos hasta que
> diga `completed`.

4. Pass: one $0.01 push arrives, it is approved, the order is Paid in Shopify, the agent reports `completed`, and
   the logs show `ucp.open_tier` with `anonymous` or the claimed profile.
5. Fail modes to record: the agent refuses to POST, it uses Shopify's handoff, or it completes twice.
