# Secrets

- The Pey API key lives only in `PEY_API_KEY` locally and in AWS Secrets Manager (KMS CMK) in the cloud. Never print,
  echo, log, commit, paste into a doc or fixture, or send it to an LLM tool.
- Don't run `env`, `printenv`, `set`, or `echo $PEY_API_KEY`. Check presence with `test -n "$PEY_API_KEY" && echo set`.
- Redact `Authorization` headers in every log, error path and HTTP debug output.
- Same treatment for: Shopify client secret, Shopify access and refresh tokens, Pey webhook secrets (`whsec_…`),
  mandate secrets and codes.
- gitleaks runs in lefthook pre-commit and in CI. Never bypass with `--no-verify`.
- Test values are obviously fake (`test-key-not-real`) and generated in the test.
- Never write a real phone number anywhere: `0000000000` in tests, `55XXXXXXXX` in prose.
- If a secret is exposed (in a log, commit, or transcript): stop, tell Jose, and treat it as needing rotation. Don't
  try to scrub git history yourself.
