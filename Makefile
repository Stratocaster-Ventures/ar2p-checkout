# One entry point for humans, agents and CI. `make check` is the gate before every PR.
.PHONY: install check lint fmt typecheck test synth up down secrets

UV := uv run --all-packages
CDK := npx --yes aws-cdk@2

install:
	uv sync --all-packages --frozen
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
