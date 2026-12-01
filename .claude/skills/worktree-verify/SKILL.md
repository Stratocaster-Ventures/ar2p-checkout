---
name: worktree-verify
description: Use when about to claim a change is verified, before opening a PR, or when a subagent reports "tests pass" and you need it to match CI. Runs the CI-parity gates (make check, make synth) and reads their results correctly. Triggers include "verify this", "run the tests", "is this green", "before the PR", "CI is red but local is green", "cdk synth".
---

# Worktree Verify — make local checks match CI

CI runs `make check` (ruff + mypy --strict + pytest), `make synth` (`cdk synth`) and gitleaks. Reproduce all of them
locally, read the **exit code**, and only then say "green".

**Core principle:** a green run of a *subset* is "not yet verified", never "done". And "the output looked fine" is
not a result; the exit code is.

## The gates

| Gate | Command | Notes |
|---|---|---|
| Format | `make fmt` | Rewrites files. Run **before** `make check`, then re-check. |
| Lint + types + tests | `make check` | ruff, mypy --strict, pytest. The one CI-parity command. |
| Tests only | `make test` or `uv run pytest <path> -q` | Iteration only; never the final gate. |
| Infra | `make synth` | Required if `infra/` or any Lambda handler path/env changed. |
| Infra diff | `cdk diff` | Paste into the PR for infra changes. Needs AWS creds; if absent, say so in the PR. |
| Secrets | `gitleaks protect --staged` (lefthook runs it) | Never bypass with `--no-verify`. |

## Read exit codes, not vibes

Pipes and `tail` hide failures. `make check | tail -20` returns `tail`'s exit code (0) even when pytest failed.

```bash
make check > /tmp/check.log 2>&1; echo "exit=$?"; tail -40 /tmp/check.log
make synth > /tmp/synth.log 2>&1; echo "exit=$?"; tail -20 /tmp/synth.log
```

- `exit=0` is the only green. Anything else: read the log from the first error, not the last line.
- pytest exit codes: `1` tests failed, `2` interrupted/collection error, `4` usage error, `5` **no tests collected**
  (a wrong path or a broken `conftest.py` looks like "nothing failed").
- mypy prints `Success: no issues found` only on exit 0; `Found N errors` is a failure even if pytest passed after it.
- ruff `--fix` can exit 0 after changing files; re-run `make check` after `make fmt`.
- `cdk synth` warnings (`[Warning at /Stack/...]`) don't fail the exit code. Read them: an IAM wildcard or a missing
  DLQ often shows here first.
- `set -o pipefail` if you must pipe.

## Run the full transitive suite before the PR

The most common "green locally, red in CI": running only the tests the plan named.

```bash
grep -rl "<changed_module_or_fixture>" tests/ packages/ services/ --include='*.py'
```

Run every suite it finds, or just run the full `make check`. A change to `conftest.py`, a factory, money/phone utils
or the FSM invalidates consumers across the tree.

## Safety in the verify loop

- Tests must not see a live key. Before running: `test -n "$PEY_API_KEY" && echo "WARNING: unset PEY_API_KEY first"`.
  Never print it.
- No `cdk deploy` as part of verification. `synth` and `diff` only; deploys are Jose's call.

## Per-task (subagent-driven development)

Each subagent's definition of done includes, with exit codes reported:

1. `make fmt && make check` → `exit=0`
2. `make synth` → `exit=0` if `infra/` or handler wiring changed
3. The new tests' names, and proof they fail without the change (run once before the fix, or revert-and-run)

When a subagent says "all tests pass", ask for the exit code and the pytest summary line (`N passed in Xs`). No line,
no claim.

## Fresh worktree

`uv sync` first (each worktree has its own `.venv`), then `make check`. If `cdk` is missing: `npm i -g aws-cdk` or
`npx aws-cdk synth` per the repo's Makefile.

## Relationship to agentic-testing

This skill is the command-line gates. **`agentic-testing`** is the other half: running the system locally (DynamoDB
Local, Prism, the Pey simulator, the MCP client) and capturing evidence. Verified = both.
