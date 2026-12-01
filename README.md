# AR2P Checkout

**Get paid by CoDi in your Shopify store, and have orders mark themselves paid.**

Many Mexican shoppers pay by bank transfer, through SPEI or CoDi. Today, a store that accepts transfers has to check
its bank account and mark each order paid by hand. AR2P Checkout removes that step:

1. The shopper picks **"Pagar con CoDi (pey)"** at checkout.
2. The app sends a CoDi payment request to the shopper's phone. They approve it in their bank app.
3. When the bank confirms the payment, the app marks the Shopify order **Paid** automatically. The Thank-you page
   switches to **Pagado ✓**.

If the request expires, the shopper can resend it from the Thank-you page, and the merchant can resend or check its
status from the admin. Payments that need a human (a duplicate or a different amount) are flagged, never marked
paid twice.

**Your money goes straight to you.** Each merchant connects their own Pey API key, so payments land in the
merchant's own account. The app never holds or routes anyone's money.

**AI agents can buy from you too.** The app makes the store payable by AI shopping agents through the open AR2P
protocol: the agent builds the order, and the shopper approves the same CoDi request in their bank app.

## For merchants

Install from the custom install link you receive, then follow **Configuración inicial** in the app: paste your Pey
key, connect the Pey webhook, create the "Pagar con CoDi (pey)" manual payment method, add the Thank-you block, and
run the $0.01 self-test. Details: [docs/features/merchant-onboarding.md](docs/features/merchant-onboarding.md).

## For developers

```sh
make install   # needs uv, lefthook, gitleaks, Node 22 (for the CDK CLI), Docker
make check     # lint, types, tests, cdk synth (the gate before every PR)
make up        # DynamoDB Local + Pey API mock (never the live Pey API)
```

Start at [docs/README.md](docs/README.md). Agents: [CLAUDE.md](CLAUDE.md). Stack: Python 3.12 on AWS Lambda,
API Gateway, DynamoDB, SQS and EventBridge Scheduler, deployed with AWS CDK; the Thank-you block is a Shopify checkout
UI extension.

Proprietary. See `LICENSE`.
