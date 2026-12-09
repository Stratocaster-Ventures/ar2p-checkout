# AGENTS.md

Instructions for any coding agent (non-Claude agents included). The source of truth is **`CLAUDE.md`**: read it in
full before doing anything. Its critical rules override everything else.

The short version:

- **Real money, no sandbox.** Never call `https://api.pey.mx` from tests, CI or local runs. Use the Prism mock or the
  Pey simulator. Live calls only on a `peyLive` stack (ADR 010) via the
  $0.01 self-test or a dev-store order, only when the maintainer says "go live". There is no live-test script.
- **Secrets.** Never print, log or commit `PEY_API_KEY` or any token/secret. Check presence with `test -n`.
- **No real phone numbers** anywhere: `0000000000` in tests, `55XXXXXXXX` in prose.
- **No outbound communication** and **no invented API fields** (Pey fields only from `spec/pey-openapi.json`).
- **Commands:** `make check` (ruff + mypy + pytest + synth) before every PR; `make synth` for infra; `make up` for
  DynamoDB Local and the Pey mock.
- **Docs:** this repo is the source of truth; start at `docs/README.md`. Update docs in the same PR as behavior
  (`.claude/rules/docs.md`).
- **Process and done:** `CLAUDE.md`, `docs/conventions/definition-of-done.md`, `REVIEW.md`.
- Rules by area: `.claude/rules/` (testing, logging, money, secrets, CI/CD). Techniques: `.claude/skills/*/SKILL.md`.
