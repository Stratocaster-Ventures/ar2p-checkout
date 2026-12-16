# One entry point for humans, agents and CI. `make check` is the gate before every PR.
.PHONY: ar2p-link install check lint fmt typecheck test synth up down secrets

# Q-AR2P-DEP (ADR 007): the `ar2p` library (not on PyPI yet) joins only when `vendor/ar2p` exists (`make ar2p-link`).
# --frozen: never re-resolve, so a checkout without `vendor/ar2p` (CI) still runs.
AR2P_GROUP := $(if $(wildcard vendor/ar2p/pyproject.toml),--group ar2p,)
UV := uv run --all-packages --frozen $(AR2P_GROUP)
CDK := npx --yes aws-cdk@2

install:
	uv sync --all-packages --frozen $(AR2P_GROUP)
	lefthook install

lint:
	$(UV) ruff check .
	$(UV) ruff format --check .

fmt:
	$(UV) ruff check --fix .
	$(UV) ruff format .

typecheck:
	$(UV) mypy

test:
	$(UV) pytest

synth:
	cd infra && $(CDK) synth --quiet -c stage=dev

secrets:
	gitleaks git --redact --no-banner .

check: lint typecheck test synth

# Local stack: DynamoDB Local + Prism mock of the Pey OpenAPI (no AWS account, no real money).
up:
	docker compose up -d --wait

down:
	docker compose down

# Link a local `ar2p` checkout that has the Pey client + webhooks (ADR 007). AR2P=/path/to/ar2p/repo
# abspath: a relative AR2P (../ar2p) would otherwise make a symlink relative to vendor/ that points nowhere.
ar2p-link:
	@test -f "$(AR2P)/packages/py/ar2p/pyproject.toml" || (echo "set AR2P=/path/to/ar2p checkout" && exit 1)
	mkdir -p vendor && ln -sfn "$(abspath $(AR2P))/packages/py/ar2p" vendor/ar2p
	uv sync --all-packages --frozen --group ar2p
