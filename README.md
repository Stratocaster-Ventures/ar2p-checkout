# AR2P Checkout

[![CI](https://github.com/JoseCToscano/ar2p-checkout/actions/workflows/ci.yml/badge.svg)](https://github.com/JoseCToscano/ar2p-checkout/actions/workflows/ci.yml)

**Get paid by CoDi in your Shopify store, and have orders mark themselves paid.**

Many Mexican shoppers pay by bank transfer, through SPEI or CoDi. Today, a store that accepts transfers has to check
its bank account and mark each order paid by hand. AR2P Checkout removes that step:

1. The shopper picks **"Pagar con CoDi (pey)"** at checkout.
2. The app sends a CoDi payment request to the shopper's phone. They approve it in their bank app.
3. When the bank confirms the payment, the app marks the Shopify order **Paid** automatically. The Thank-you page
   switches to **Pagado**.

If the request expires unpaid, the order stays pending and nothing is charged; a payment that arrives late still
marks it paid. Payments that need a human (a duplicate or a different amount) are flagged, never marked paid twice.

**Your money goes straight to you.** Each merchant connects their own Pey API key, so payments land in the
merchant's own account. The app never holds or routes anyone's money.

**AI agents can buy from you too.** The app makes the store payable by AI shopping agents through the open AR2P
protocol: the agent builds the order, and the shopper approves the same CoDi request in their bank app.

## Cómo se ve

The merchant's admin page, before connecting and after the $0.01 self-test passed (all four states:
[merchant-onboarding.md](docs/features/merchant-onboarding.md#screenshots)):

| Sin conectar | Prueba completada |
|---|---|
| ![Admin page, nothing connected](docs/img/admin-1-sin-conectar.png) | ![Admin page, key verified, webhook secret saved, self-test passed](docs/img/admin-4-prueba-pagada.png) |

These are **local renders** of the page's real HTML (`app_home.render_page`) with fake data and Polaris web
components from Shopify's CDN, outside Shopify Admin (no admin frame, no title bar), made by
`scripts/screenshot_app_home.py`. The buyer's Thank-you block only renders inside Shopify checkout, so it has no
screenshot here: its exact copy per state is in
[thank-you-extension.md](docs/features/thank-you-extension.md#copy-as-shipped).

## For merchants

Install from the custom install link you receive. Create the "Pagar con CoDi (pey)" manual payment method in
Shopify (Settings → Payments). Then, in the app's **Configuración inicial**:

- **1 · Conecta tu llave:** paste your Pey API key.
- **2 · Webhook:** connect the Pey webhook (copy the URL into the Pey portal, paste back the signing secret).
- **3 · Prueba de $0.01:** run the $0.01 self-test to your own phone. In production, real amounts unlock only after it passes.

Details: [docs/features/merchant-onboarding.md](docs/features/merchant-onboarding.md).

## See it work

Video: (link added on submission)

The checkout path, end to end ([docs/architecture.md §4.1](docs/architecture.md#41-checkout-path-normal-shopify-checkout-p0)):

```mermaid
sequenceDiagram
  autonumber
  actor B as Buyer
  participant SC as Shopify checkout
  participant TY as Thank-you block
  participant APP as AR2P Checkout (API GW/Lambda)
  participant PEY as Pey API
  participant BK as Bank app
  B->>SC: Pays with manual method "Pagar con CoDi (pey)"
  SC-->>APP: webhook orders/create
  APP->>APP: Charge CREATED (idempotent on shop+order)
  APP->>PEY: POST /codi/pn {amount, phoneNumber, concept, numRef, expiration, metadata}
  PEY-->>APP: 200 {transactionId, codiId}
  APP->>APP: Charge REQUESTED + schedule expiry check
  TY->>APP: GET /ext/charges?order_id (poll)
  PEY->>BK: CoDi push "Solicitud de pago"
  B->>BK: Approve (Pagar)
  PEY-->>APP: webhook codi.pn.payment_received
  APP->>APP: verify signature, dedupe, match transactionId
  APP->>SC: orderMarkAsPaid(order)
  APP->>APP: Charge PAID → SETTLED
  TY-->>B: "Pagado"
```

Run it yourself, offline (DynamoDB Local, the `ar2p` Pey simulator, a mocked Shopify Admin; no AWS account, no
real Pey, no real money). It needs a checkout of the [`ar2p` repo](https://github.com/JoseCToscano/ar2p) and Docker:

```sh
make up                                   # DynamoDB Local on :8000
make ar2p-link AR2P=/path/to/ar2p         # links the ar2p library and its Pey simulator
uv run python scripts/e2e_checkout_payment.py
```

It runs eight scenarios (pays on time, a webhook delivered three times, pays after expiry, never pays, webhook lost
and found by polling, Pey 429, a timed-out create, no phone) and prints a table ending in `E2E PASSED`. Each paid
order is marked paid exactly once.

## Roadmap

Planned, not built yet (each feature doc's **Status** row is the source of truth):

- **Resend.** The shopper's "Reenviar" and phone entry on the Thank-you block (it is read-only today) and the
  merchant's resend from the admin.
- **Onboarding wizard steps 3, 4 and 6** (detect the manual method, place the Thank-you block, finish), the progress
  bar, and the **Cobros**, **Requieren atención** and **Ajustes** admin pages.
- **Order details:** the CoDi reference metafields, the Banxico tracking key note and the `codi-pagado` tag.
- **`orders/cancelled`** closing a pending request, and QR payment on desktop.

## For developers

```sh
git clone https://github.com/JoseCToscano/ar2p ../ar2p   # the Pey client, webhooks and simulator live there
make ar2p-link AR2P=../ar2p   # symlinks vendor/ar2p and syncs the `ar2p` dependency group
make install   # needs uv, lefthook, gitleaks, Node 22 (for the CDK CLI), Docker
make check     # lint, types, tests, cdk synth (the gate before every PR)
make up        # DynamoDB Local + Pey API mock (never the live Pey API)
```

`make ar2p-link` is required for `make check`: `cdk synth` bundles the `ar2p` library into the Lambda code and
stops with "vendor/ar2p is missing" without it. The `ar2p` library isn't on PyPI yet ([ADR 007](docs/adr/007-ar2p-local-path-dependency.md)),
so this repo links a local checkout instead. Without the link, the money-path tests (`tests/payment/`, `tests/ucp/`,
the self-test and part of the Pey setup tests) **skip** via `pytest.importorskip("ar2p.pey")` rather than fail, so
a green local `make test` without the link has not run them. CI always links `ar2p` and fails the run if it is missing
(`tests/conftest.py`).

Start at [docs/README.md](docs/README.md). Terms: [docs/glossary.md](docs/glossary.md). Agents: [CLAUDE.md](CLAUDE.md). Stack: Python 3.12 on AWS Lambda,
API Gateway, DynamoDB, SQS and EventBridge Scheduler, deployed with AWS CDK; the Thank-you block is a Shopify checkout
UI extension.

## License

Proprietary: see `LICENSE`. The open protocol, the Pey client and the agent-side code live in the `ar2p` repo under
Apache-2.0; this repo is the Shopify app built for the Pey Shopify bounty, kept separate and not open-licensed.

Security reports: [SECURITY.md](SECURITY.md).
