---
paths:
  - ".github/**"
  - "infra/**"
  - "Makefile"
  - "lefthook.yml"
  - "docker-compose*.yml"
  - "Dockerfile*"
  - "scripts/**"
---

# CI/CD & Infrastructure Security

## GitHub Actions

| Risk | Check |
|---|---|
| Prompt injection | PR titles, bodies, branch names, commit messages are untrusted. Never interpolate them into an LLM prompt or shell `run:`; pass via `env:` and quote. |
| Supply chain | Pin third-party actions to a full commit SHA with a `# vX` comment. |
| Secret exposure | Secrets at step level, only where needed. Never echo. CI never has `PEY_API_KEY`. |
| Permissions | Top-level `permissions: {}` or minimal; grant per job (`contents: read` by default). |
| Dangerous triggers | No `pull_request_target` that checks out PR head. |
| Env injection | No untrusted input into `$GITHUB_ENV` / `$GITHUB_OUTPUT`. |
| Live money | No workflow step may reach `api.pey.mx`. No `cdk deploy` from CI without Jose's explicit setup. |

## CDK (infra/)

| Risk | Check |
|---|---|
| IAM wildcards | No `*` action or resource on DynamoDB, Secrets Manager, KMS, SQS. Use `table.grant_read_write_data(fn)`-style grants. |
| Secrets | Pey keys via Secrets Manager + KMS CMK, read at runtime. Never in Lambda env vars or CDK context. |
| Data loss | `RemovalPolicy.RETAIN` and PITR on prod tables. A table key/name change replaces the table: call it out. |
| Async safety | Every SQS queue has a DLQ and an alarm. Reserved concurrency on the webhook Lambda. |
| Public surface | API Gateway throttling on every public route. |

## Docker / scripts

- Pin base images by digest. No secrets in `ENV`/`ARG`/layers.
- Quote every variable in shell; no `eval` on input. `set -euo pipefail` in scripts.
