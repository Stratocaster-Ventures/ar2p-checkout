# AR2P Checkout

[![CI](https://github.com/Stratocaster-Ventures/ar2p-checkout/actions/workflows/ci.yml/badge.svg)](https://github.com/Stratocaster-Ventures/ar2p-checkout/actions/workflows/ci.yml)

**Cualquier tienda Shopify en México cobra con CoDi, y el pedido se marca pagado solo.**<br>
*Any Shopify store in Mexico gets paid with CoDi, and the order marks itself paid.*

![El pedido #1021 pasa de "Esperando aprobación" a "Pagado"](docs/img/pagado-1021.gif)<br>
<sub>Grabación real · pedido #1021 · $0.01 · 14 dic 2026</sub>

[Sitio](https://app.ar2p.dev) · [Video (2:59)](https://youtu.be/nfgsHPYV4xQ) · [Registro de pagos reales](https://github.com/Stratocaster-Ventures/ar2p/blob/main/docs/live-runs.md) · [Handover para pey (cómo operarla mañana)](HANDOVER.md)

> Movido a [Stratocaster-Ventures](https://github.com/Stratocaster-Ventures) el 15 dic 2026 con todo su historial de commits; las discusiones de los PRs anteriores (#1 a #69 en los mensajes de merge) quedan en el repo privado original.

### Pagos reales ($0.01 MXN, dinero real)

- **#1021** (14 dic 2026): compra normal en la tienda; la página de agradecimiento cambió sola de "Esperando
  aprobación" a "Pagado" y Shopify marcó el pedido pagado.
- **#1022** (14 dic 2026): un agente de IA con UCP, sin nada de AR2P instalado, creó y completó el checkout; el
  comprador aprobó en su banco.
- **#1013** (12 dic 2026): un agente con reglas de gasto AR2P (servidor MCP) compró en el chat; el comprador aprobó en
  su banco. Luego el tope de la prueba en vivo rechazó un artículo de $159 sin enviar cobro.

### Un ejemplo con números

Una tienda con 100 ventas al mes y ticket promedio de $500 MXN (ejemplo ilustrativo) vende $50,000 al mes.

| | Comisión |
|---|---|
| Con tarjeta, a 1.69 % – 2.15 % (Banxico, dic. 2025) | $845 – $1,075 al mes ($10,140 – $12,900 al año) |
| Con CoDi vía pey | $0 de comisión por transacción de pey ([términos de la API](https://pey.mx/legal/terminos-api), cláusula 6.1) |

Tu banco podría cobrar por recibir transferencias. Fuente de las tasas: Banxico, [Informe Anual sobre las
Infraestructuras de los Mercados Financieros 2025](https://www.banxico.org.mx/publicaciones-y-prensa/informe-anual-sobre-las-infraestructuras-de-los-me/%7BDF8FE964-F97C-1B2D-777B-B026EF74C9CF%7D.pdf), p. 63.

### Inicio rápido del jurado (menos de 3 minutos)

Necesitas un celular con una app bancaria mexicana que tenga CoDi activado.

**En la tienda**
1. Abre la tienda demo https://ar2p-demo-mx.myshopify.com (la contraseña está en las instrucciones de prueba de la
   entrega) y compra **Prueba CoDi · un centavo** ($0.01 MXN).
2. En el checkout elige **Pagar con CoDi (pey)** y escribe tu celular a 10 dígitos.
3. Aprueba la solicitud de $0.01 en la app de tu banco. La página cambia sola de "Esperando aprobación" a **Pagado** y
   el pedido queda pagado en Shopify.

**Con un agente de IA, sin instalar nada (opcional)**
1. Con la contraseña ya puesta, abre https://ar2p-demo-mx.myshopify.com/agents.md y copia la sección "Pagar con CoDi
   (AR2P)".
2. Pégala a un asistente que pueda hacer llamadas HTTP y pídele que compre la Prueba CoDi siguiendo esas
   instrucciones, con tu celular, y que consulte el checkout hasta que diga `completed`.
3. Aprueba en tu banco. El asistente confirma el pedido pagado (como el pedido #1022).

**Límites y qué verás si los alcanzas.** $0.01 por cobro; 3 solicitudes cada 10 minutos por celular; en la tienda, 5
al día por celular y 200 al día en total ([ADR 015](docs/adr/015-open-payers-on-the-demo-stack.md)). En la tienda, una
compra sobre el límite muestra "No se pudo cobrar" y no llega solicitud; un agente recibe "Demasiadas solicitudes de
cobro CoDi para este celular; intenta más tarde." El centavo va a la cuenta de prueba de la tienda y no se devuelve.

## About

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

## For judges

The CoDi checkout works on its own: no AI agent, MCP server or extra setup is needed to sell with it. Agents are an
extra on top of the same checkout. Follow **Inicio rápido del jurado** above: buy the $0.01 product, pick **Pagar con
CoDi (pey)**, approve in your bank app, and the order turns **Paid**. pey is live on this demo stack (real money,
capped at $0.01), anyone can pay from their own phone, and the limits are in [ADR 015](docs/adr/015-open-payers-on-the-demo-stack.md).

What a merchant sees instead: the five-step admin page below, the $0.01 self-test, and orders that mark themselves
**Paid**.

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

### What you need

- A **Shopify store** selling in MXN.
- A **pey account** with CoDi enabled and an API key linked to **your own** receiving account. Request access from
  pey. Payments land there; the app never holds your money.
- A **phone with a CoDi-enabled bank app**, for the $0.01 self-test.

### Get the install link

The app isn't on the Shopify App Store yet. During the pilot it uses Shopify's **custom distribution**: the
maintainer creates an app instance for your store and generates an install link for your store's domain
([reference/shopify.md §9](docs/reference/shopify.md#9-distribution-pilots-ip-allowlist)). Custom distribution
allows one store per app, so each pilot gets its own link. An App Store listing would be a separate public app: it
needs Shopify's App Store review and protected customer data approval (the app reads the buyer's phone; Q-PCD in
[open-questions.md](docs/open-questions.md)), and neither is done yet.

Open the link, pick your store and approve the install.

### Set it up

1. **Create the payment method** (Shopify admin, before your first CoDi order). Settings → Payments → Manual payment
   methods → *Create custom payment method*, named exactly **`Pagar con CoDi (pey)`**. The app finds its orders by
   that name. Make the phone field required at checkout. Exact text for the method:
   [reference/shopify.md §4](docs/reference/shopify.md#4-the-manual-payment-method).
2. **Open the app** in your Shopify admin. Its page has five numbered steps; steps 1 to 4 show **Listo** when done.

| Step in the app | What you do |
|-----------------|-------------|
| **1 · Conecta tu llave** | Create a pey API key only for this store in portal.pey.mx and paste it. pey allows one webhook URL per key, so don't reuse another integration's key. |
| **2 · Webhook** | Copy the URL the app shows into portal.pey.mx → Desarrollador → ⚙ en tu llave → URL del Webhook, then paste back the webhook secret (`whsec_…`). |
| **3 · Prueba de $0.01** | Enter your own phone and approve the $0.01 MXN request in your bank app. In production, real amounts are charged only after this passes. |
| **4 · Hazte visible para agentes** | Copy the `agents.md.liquid` template into your theme (Tienda online → Temas → Editar código → Templates), then press **Verificar**. It tells AI agents that your store takes CoDi. |
| **5 · Cobros CoDi de cualquier agente** | Optional, off by default. Turn it on to let any UCP-compatible AI agent send CoDi requests for your store; the buyer still approves each payment in their bank app, with a per-order cap and per-phone limits. The agents.md template changes, so copy it again in step 4. |

Optional: add the Thank-you block **Estado del pago (AR2P)** in the checkout editor, so the buyer sees the payment
turn **Pagado** live ([thank-you-extension.md](docs/features/thank-you-extension.md)).

### What happens at checkout

1. The buyer picks **Pagar con CoDi (pey)** and places the order. It stays pending.
2. The app sends a CoDi request with your pey key to the phone on the order. The buyer approves it in their bank
   app.
3. pey confirms the payment, and the app marks the Shopify order **Paid**. The money is in your account.
4. Unpaid after the request expires: the order stays pending and nothing is charged. A late payment still marks it
   paid. A duplicate or a different amount is flagged for you, never marked paid twice.

AI agents reach the same checkout: any agent that speaks UCP can build the cart and hand the buyer the checkout
link, and agents with the AR2P MCP server can pay in the chat
([standards in the `ar2p` repo](https://github.com/Stratocaster-Ventures/ar2p/blob/main/docs/standards.md)).

### Troubleshooting

| You see | Do this |
|---------|---------|
| "pey rechazó la llave…" | The key is inactive or incomplete. Copy it again from portal.pey.mx. |
| "Tu cuenta CoDi aún no está activa en pey…" | Ask pey to enable CoDi on your account, then repeat step 3. |
| The self-test says **Expiró** | Approve within about 6 minutes, then send another (up to 5 a day). |
| Orders never get a CoDi request | Check the payment method's name is exactly `Pagar con CoDi (pey)` and the order has a 10-digit phone. Orders placed before step 1 aren't charged; charge those by hand. |
| Step 4 says it can't find the section | Shopify caches `agents.md`: wait a minute and press Verificar again. A storefront password hides it from agents. |

Every screen message and edge case: [merchant-onboarding.md](docs/features/merchant-onboarding.md). For operators
(stuck charges, refunds, disabling payments): the [runbook](docs/reference/runbook.md).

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
real Pey, no real money). It needs a checkout of the [`ar2p` repo](https://github.com/Stratocaster-Ventures/ar2p) and Docker:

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
git clone https://github.com/Stratocaster-Ventures/ar2p ../ar2p   # the Pey client, webhooks and simulator live there
make ar2p-link AR2P=../ar2p   # symlinks vendor/ar2p and syncs the `ar2p` dependency group
make install   # needs uv, lefthook, gitleaks, Node 22 (for the CDK CLI), Docker
make up        # DynamoDB Local + Pey API mock (never the live Pey API); before check, or its DynamoDB Local tests skip
make check     # lint, types, tests, cdk synth (the gate before every PR)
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

## Run your own

To try it on your own test store, run your own copy: the backend checks every Shopify request against its own app's
client secret, so another app can't use ours. You need an AWS account (CDK bootstrapped), a Shopify Partner account
with a dev store, your own pey API key, Shopify CLI (`npm install -g @shopify/cli@latest`), `uv`, Node 22 and the
`ar2p` repo next to this one. Full guide: [docs/reference/self-host.md](docs/reference/self-host.md).

```sh
git clone https://github.com/Stratocaster-Ventures/ar2p && git clone https://github.com/Stratocaster-Ventures/ar2p-checkout
cd ar2p-checkout && make ar2p-link AR2P=../ar2p && make install

# 1. Create your app in the Dev Dashboard (choose "Create a new app"); note its client id
shopify app config link --config mine

# 2. Store its client secret (Dev Dashboard → your app → Settings) before the first deploy
read -rs SHOPIFY_CLIENT_SECRET   # paste, Enter
printf %s "$SHOPIFY_CLIENT_SECRET" | aws secretsmanager create-secret \
  --name /dev/ar2p-checkout/shopify-client-secret --secret-string file:///dev/stdin
unset SHOPIFY_CLIENT_SECRET

# 3. Deploy the backend to your AWS account
AR2P=../ar2p scripts/deploy_clean.sh dev -c shopifyClientId=<client_id>

# 4. Write shopify.app.mine.toml from the stack outputs (and point the Thank-you block at your API)
scripts/app_toml.sh dev mine <client_id>

# 5. Push the app config and the Thank-you block
shopify app config validate --config mine
shopify app deploy --config mine --allow-updates
```

Then install it on your dev store (Dev Dashboard → Distribution → custom install link) and follow
[For merchants](#for-merchants): create the "Pagar con CoDi (pey)" payment method, paste your pey key, send the $0.01
test. In the Dev Dashboard, request protected customer data access (the app reads the order's phone) and network access
for the Thank-you block. The agent path also needs a
deployed `ar2p` platform (`-c ucp_platform_profile=… -c ucp_platform_issuer=… -c ucp_platform_jwks=…`). The template is
[`shopify.app.example.toml`](shopify.app.example.toml); `shopify.app.toml` is the maintainer's dev instance.

**Real money, no sandbox.** pey has no test environment. Outside prod the stack refuses live pey unless you pass
`-c peyLive=true`, and then caps charges at 0.01 MXN (`PEY_MAX_LIVE_AMOUNT=0.01`) to one phone. Keep it that way
until you mean it.

## License

Third-party components and their licenses: [docs/third-party.md](docs/third-party.md).

Proprietary: see `LICENSE`. The open protocol, the Pey client and the agent-side code live in the `ar2p` repo under
Apache-2.0; this repo is the Shopify app built for the Pey Shopify bounty, kept separate and not open-licensed.

Security reports: [SECURITY.md](SECURITY.md).
