# 003: Names and protocol namespace

Status: accepted (Nov 30, 2026)

- Open core: **AR2P (Agent Request-to-Pay)**. Shopify app: **AR2P Checkout**.
- Protocol namespace: `dev.ar2p`, mirroring UCP's `dev.ucp.*`. Handler `dev.ar2p.codi_push`; schemas served from
  `https://ar2p.dev/…`. Fallback, if the domain purchase falls through before the schemas are published:
  `io.github.<github-user>`. Once schemas are public, the namespace never changes.
- No product name contains "pey" or "CoDi". "Pagar con CoDi (pey)" is a payment-method label, not a name.
