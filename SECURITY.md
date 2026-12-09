# Security

Report vulnerabilities privately through GitHub private vulnerability reporting (Security → Advisories → Report a
vulnerability) on this repository. Don't open a public issue. We answer within 72 hours.

AR2P Checkout moves real money over CoDi with each merchant's own Pey key. In scope, the money path above all:

- marking a Shopify order paid without a matching Pey payment, or marking it paid twice;
- sending a CoDi push for the wrong amount, to the wrong phone, or with another shop's key;
- forging or replaying a Shopify or Pey webhook, or a checkout extension / app home token;
- reading another shop's orders, charges, tokens, Pey keys, webhook secrets or buyer phone numbers;
- an AI agent completing a UCP checkout outside its spending mandate.

Never include a real Pey key, token, webhook secret or phone number in a report; describe it instead.
