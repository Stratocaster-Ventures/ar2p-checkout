# Vendored schemas (tests only)

Read-only copies used by `tests/ucp/` to validate UCP business-endpoint responses offline. Never edit them here.

| Directory | Source |
|-----------|--------|
| `ucp/2026-08-25/` | Official UCP 2026-08-25 schemas, as vendored (with SHA-256s in `SOURCES.json`) by `ar2p` PR #1 (`feat/spec-schemas`, commit 824a627) |
| `ar2p/handlers/codi_push/`, `ar2p/mandate/` | `ar2p` PR #1 `spec/handlers/codi_push/` and `spec/mandate/` (commit 824a627), examples left out |

Refresh by copying from the `ar2p` repo once its `spec/` is published at a tag.
