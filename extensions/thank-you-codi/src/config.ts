// The one build-time setting: the app API the block reads (GET /ext/charges). It's the dev stage's.
// Before a prod `shopify app deploy`, point it at the prod stage's API (the `cdk deploy` output `ExtApiUrl`).
// shortcut: a constant, not an env-injected value; Shopify CLI documents no build-time env for UI extensions.
export const API_URL = 'https://jc03e77qk5.execute-api.us-east-2.amazonaws.com/ext/charges';
