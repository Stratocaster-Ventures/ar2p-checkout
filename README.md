# AR2P Checkout

A Shopify app that lets Mexican stores get paid with CoDi: a "Pagar con CoDi (pey)" method in the normal checkout,
and purchases made by AI agents through the open AR2P protocol. Each merchant connects its own Pey key and is paid
into its own account.

## Develop

```sh
make install   # needs uv, lefthook, gitleaks, Node 22 (for the CDK CLI), Docker
make check     # lint, types, tests, cdk synth
make up        # DynamoDB Local + Pey API mock
```

Proprietary. See `LICENSE`.
