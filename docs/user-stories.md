# User stories

IDs are stable: never renumber, mark a dropped story "Withdrawn". Reference them in PRs and feature docs. Grouped by
tens: US-0x merchant, US-1x shopper, US-2x and US-3x operator. Status follows the feature doc.

Spanish strings are the exact user-facing copy ([thank-you-extension.md](features/thank-you-extension.md),
[merchant-onboarding.md](features/merchant-onboarding.md)).

## Merchant

**US-01 Install the app** · [merchant-onboarding](features/merchant-onboarding.md) · install and uninstall shipped (PR #6); onboarding pages planned
As a merchant, I install AR2P Checkout from a custom install link so I can accept CoDi without a payments partner.
- Given an install link generated for my store, when I install and open the app, then the admin loads inside Shopify
  and my shop is registered as `ACTIVE` with an expiring offline token.
- Given I uninstall, then my tokens are deleted and the app ignores later webhooks for my shop.
- Given a late uninstall from a previous install, then my reinstall keeps its tokens.
- Given I reinstall, then my Pey webhook URL (`shopKey`) is unchanged.

**US-02 Connect my own Pey key** · [merchant-onboarding](features/merchant-onboarding.md) · in PR (steps 1–2)
As a merchant, I paste my own Pey API key so payments go straight to my account.
- Given a well-formed key, when I save it, then it's stored encrypted and only its last 4 characters are shown. In
  prod (or dev deployed with `peyLive`, ADR 010) it's first validated with `GET /transaction/api-key` (no money
  moves); otherwise it's saved unverified ("Se verificará con la prueba de $0.01").
- Given an invalid key (malformed, or refused by Pey in prod), then it isn't saved and I see why in Spanish.
- Given I haven't saved a key yet, when a CoDi order arrives, then its charge is `FAILED` (`pey_not_configured`)
  instead of retrying silently; orders after I save the key work.
- The app never charges for an account other than the key holder's (no `bankAccountId`).

**US-03 Connect the Pey webhook** · [merchant-onboarding](features/merchant-onboarding.md) · in PR (steps 1–2)
As a merchant, I set my Pey webhook so the app learns about payments instantly.
- Given the *Conecta pey* section, then I see my URL `https://{APP_HOST}/pey/webhooks/{shopKey}`, the portal steps
  ("portal.pey.mx → Desarrollador → ⚙ en tu API Key → URL del Webhook") and that Pey allows one webhook URL per key,
  and I can paste the webhook secret (`whsec_…`), which is stored encrypted and shown only as "Secreto guardado".

**US-04 Set up the payment method and Thank-you block** · [merchant-onboarding](features/merchant-onboarding.md) · planned
As a merchant, I add "Pagar con CoDi (pey)" to my checkout.
- Given the *Método de pago manual* step, then I see the exact name, details and instructions to paste in Settings →
  Payments, and a link to add the Thank-you block in the checkout editor.
- Given my first order with that method, then the step is confirmed automatically.

**US-05 Prove it works with $0.01** · [merchant-onboarding](features/merchant-onboarding.md) · in PR #22
As a merchant, I run a $0.01 self-test before real sales.
- Given my own phone, when I start *Prueba de $0.01*, then a $0.01 CoDi request reaches my phone through my own key,
  and after I approve it I see ✓ and the seconds it took.
- Given my key doesn't have CoDi enabled, then the test fails with a clear message before any buyer is affected.
- Given the self-test hasn't passed, then real amounts aren't charged for my shop.

**US-07 Make my store visible to AI agents** · [merchant-onboarding](features/merchant-onboarding.md) · in PR #36
As a merchant, I tell AI agents my store takes CoDi, so a shopper's agent can buy from me with nothing installed.
- Given section *4 · Hazte visible para agentes*, then I see a ready `agents.md.liquid` for my store (Shopify's
  default agent instructions plus a "Pagar con CoDi (AR2P)" section), a Copiar button and three steps to add it to my
  theme.
- Given I added it to my published theme, when I press Verificar, then the app reads my public `/agents.md` and shows
  Listo; if my storefront has a password, it tells me agents can't read the file until I remove it.
- Given an agent reads my `/agents.md`, then it learns it can hand the shopper the checkout link to pay with
  "Pagar con CoDi (pey)", or pay in-chat through the AR2P MCP server within the shopper's spending rules.

**US-08 Let any UCP agent request CoDi payments** · [merchant-onboarding](features/merchant-onboarding.md) §5, [ucp-business-endpoint](features/ucp-business-endpoint.md) · in PR #42 (S21)
As a merchant, I choose whether any agent that speaks UCP can send CoDi payment requests for my store.
- Given app home step 5, then the switch "Permitir que cualquier agente compatible con UCP envíe solicitudes de cobro
  CoDi" is off until I turn it on, and it says "El comprador aprueba cada pago en su banco y aplican límites: un tope
  por pedido y un máximo de solicitudes por celular."
- Given I turn it on, then my agents.md template changes to tell agents how to pay with CoDi, and step 4 asks me to
  copy it again; given I turn it off, then strangers get 403 again and the template goes back to the hand-off text.
- Given it is on, then no agent can request more than the per-order cap ($2,000 MXN by default), nor more than 30
  requests an hour for my store.

 · [merchant-onboarding](features/merchant-onboarding.md) · planned
As a merchant, I see every CoDi charge and act on the ones that need me.
- Given the *Cobros* page, then each charge shows date, order, amount, state, phone ••••XX78, CoDi folio and seconds
  to pay, filterable by Pendientes, Pagados, Requieren atención.
- Given a pending charge, when I press Reenviar or Verificar estado, then a new request is sent (subject to the
  cooldown) or the status is polled.
- Given a charge in *Requieren atención*, then I see how to return the payment from my bank app and record the
  refund in Shopify, and recording it marks the charge `REFUNDED_MANUAL`.

## Shopper

**US-10 Pay with CoDi at checkout** · [codi-checkout-payment](features/codi-checkout-payment.md) · shipped (PR #7); Thank-you block planned
As a shopper, I choose "Pagar con CoDi (pey)" and get a payment request on my phone.
- Given an MXN order with that method and a valid 10-digit phone, when I place it, then a CoDi request from the store
  for the exact total reaches my bank app, and the Thank-you page shows **Esperando aprobación** with "Revisa tu celular → Aprueba en tu banco → Listo" and a countdown.

**US-11 My order turns paid by itself** · [codi-checkout-payment](features/codi-checkout-payment.md) · shipped (PR #7); Thank-you block planned
As a shopper, once I approve in my bank app, the store knows I paid.
- Given I approve the request, when Pey confirms it, then the order is marked Paid in Shopify and the Thank-you page
  shows **Pagado** (the folio needs a reference field in `GET /ext/charges` first).
- Given the confirmation webhook is lost, then the poll still marks it paid.
- The order is marked paid exactly once, however many confirmations arrive.

**US-12 Enter my phone if the order has none** · [thank-you-extension](features/thank-you-extension.md) · planned
As a shopper without a valid phone on the order, I enter it on the Thank-you page.
- Given **Paga con CoDi** with "Celular registrado en CoDi (10 dígitos)", when I press **Enviar solicitud**, then the
  request goes to that phone.
- Nobody else can trigger requests for my order: the backend checks the shop, order age (< 60 min), gateway, unpaid
  state and ≤ 3 sends.

**US-13 Resend when the request expires** · [codi-checkout-payment](features/codi-checkout-payment.md) · expiry shipped (PR #7); resend planned
As a shopper who missed the request, I can ask for a new one.
- Given no approval by the deadline, then the block shows **Expiró** · "No se realizó ningún cargo." and
  **Reenviar solicitud**.
- Given a request still pending for ≥ 60 s, then "¿No te llegó? Reenviar" appears; before 60 s it doesn't.
- If the store couldn't confirm a request was sent (timeout), it never re-sends on its own.

**US-14 Pay by QR on desktop (P1)** · [thank-you-extension](features/thank-you-extension.md) · planned
As a shopper on a computer, I scan a CoDi QR with my bank app.
- Given I'm on desktop and choose "Pagar con QR", then a QR for the exact amount appears, and paying it marks the
  order paid like a push.

**US-15 Never charged twice** · [charge-state-machine](features/charge-state-machine.md) · shipped (PR #3, #7)
As a shopper, I'm not asked to pay twice and a double payment is caught.
- Given at most one active request per order, then I never get two live requests for one order.
- Given I somehow pay twice, or pay a different amount, then the order isn't marked paid again and the merchant sees
  it in *Requieren atención*.
- Given the store's worker crashes in the middle of sending my request, then it never sends me a second one.

**US-16 Buy through an AI agent and pay with CoDi** · [ucp-business-endpoint](features/ucp-business-endpoint.md) · shipped (PR #8)
As a shopper talking to an AI agent, I can buy from a store and approve the CoDi request in my bank app.
- Given the store sells to agents, then the agent sees only active, available products with Shopify's prices; any
  price or total the agent sends is ignored.
- Given I approve the purchase, then one CoDi request reaches my phone for Shopify's total, and the order turns paid
  by itself once I pay (US-11).
- Given an authorization that doesn't match the store, checkout, amount or my phone, then no order is created and
  nothing is sent.
- Given the request expires, then a new authorization sends exactly one new request for the same order.
- Given nothing in my cart ships (the merchant turned off *requires shipping*), then the agent doesn't ask for my
  address and I pay no shipping; given something ships and I gave no address, then the agent is told
  "Falta la dirección de envío." and asks me for it before paying.

**US-17 Any UCP agent can request a CoDi payment; I approve it in my bank** · [ucp-business-endpoint](features/ucp-business-endpoint.md) AC13–AC21 · in PR #42 (S21)
As a shopper using any agent that speaks UCP (with nothing from AR2P installed), I can buy from a store that opted
in and pay with CoDi by approving the request in my bank app.
- Given the store's agents.md says so, when the agent creates a checkout and completes it with my 10-digit phone,
  then one CoDi request for Shopify's total reaches my bank app, the agent tells me to approve it, and once I pay
  the order turns paid by itself (US-11). Nobody but me can approve it.
- Given the agent repeats `complete`, then I still get one request and the store one order.
- Given someone else's agent types my number, then I get at most 3 requests in 10 minutes and 10 a day across all
  stores, at most 3 for one checkout, none above the cap, and I can simply ignore them (nothing is charged).
- Given the store didn't opt in, then the agent is refused and can only hand me the store's checkout link.

## Operator

**US-20 Only genuine Shopify webhooks, each processed once** · [shopify-webhooks](features/shopify-webhooks.md) · shipped (PR #1)
As the operator, I need forged deliveries rejected and real ones processed exactly once.
- Given a delivery with a missing, wrong or tampered HMAC, then the response is 401 and nothing is stored or queued.
- Given the same `X-Shopify-Webhook-Id` twice, then one job is queued.
- Given queuing fails or the Lambda dies mid-delivery, then Shopify's retry is processed, not swallowed.

**US-21 Honor GDPR requests** · [gdpr-webhooks](features/gdpr-webhooks.md) · intake shipped (PR #1); worker in PR (S6)
As the operator, I answer Shopify's compliance webhooks.
- Given `customers/data_request`, `customers/redact` or `shop/redact`, then the app answers 200, queues only the ids
  it needs, and the worker deletes that data (`shop/redact`, `customers/redact`) or alerts me to compile it by hand
  (`customers/data_request`, runbook §8).

**US-30 Know when a charge needs a human** · [data-infra](features/data-infra.md) · alarm shipped (PR #4)
As the operator, I'm alerted when money moved but the order can't settle automatically.
- Given any charge enters `NEEDS_ATTENTION`, then `ChargeNeedsAttention` fires within 5 minutes and notifies the
  alerts topic.
- Given a charge stays `PAID` without settling for more than 2 minutes, then an alarm fires (planned).

**US-31 Know when work is lost** · [data-infra](features/data-infra.md) · shipped (PR #1, #4)
As the operator, I'm alerted when queued work fails.
- Given a message lands in the jobs DLQ, then `JobsDlqNotEmpty` notifies the alerts topic.
- Given a push's expiry timer is lost, then the 5-minute sweeper still checks it.

**US-32 Cap the AWS bill** · [data-infra](features/data-infra.md) · shipped (PR #4)
As the operator, I'm warned before the account costs more than $20 a month.
- Given prod spend reaches 80% actual or 100% forecast of $20, then the alerts topic is notified.
