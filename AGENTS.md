# AGENTS.md

Instructions for any coding agent (non-Claude agents included). The source of truth is **`CLAUDE.md`**: read it in
full before doing anything. Its §0 safety rules override everything else.

The short version:

- **Real money, no sandbox.** Never call `https://api.pey.mx` from tests, CI or local runs. Use the Prism mock or the
  Pey simulator. Live calls only via the live-test script, only when Jose says "go live".
- **Secrets.** Never print, log or commit `PEY_API_KEY` or any token/secret. Check presence with `test -n`.
- **No real phone numbers** anywhere: `0000000000` in tests, `55XXXXXXXX` in prose.
- **No outbound communication** and **no invented API fields** (Pey fields only from `docs/pey-openapi.json`).
- **Commands:** `make check` (ruff + mypy + pytest) before every commit; `make synth` for infra; `make up` /
  `make dev` / `make e2e-local` to run it locally.
- **Process and done:** `CLAUDE.md` §2–§3, `docs/conventions/definition-of-done.md`, `REVIEW.md`.
- Rules by area: `.claude/rules/` (testing, logging, money, secrets, CI/CD). Techniques: `.claude/skills/*/SKILL.md`.
