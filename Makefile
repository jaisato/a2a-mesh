# Every target works from a fresh clone. Python runs through uv against the frozen lockfile;
# Java and Go run in digest-pinned containers (scripts/test-java.sh, scripts/test-go.sh), so the
# host needs only uv, Docker, git and python3.
UV := uv run --frozen
AUDIT_DIR := .local/audit
GO_CONTRACTS := services/ops-agent/internal/contracts/schemas

.PHONY: bootstrap sync lint lint-contracts lint-python lint-java lint-go test test-python test-java \
	test-go contracts contracts-sync audit audit-python audit-go repo-checks ci

bootstrap:
	scripts/bootstrap.sh

sync:
	uv lock --check
	uv sync --frozen

lint: lint-python lint-java lint-go

# Go cannot embed files outside its module, so ops-agent embeds a byte-identical copy of
# contracts/*.schema.json; Maven copies them at build time, so only the Go copy can drift. It runs
# with lint-go because CI's go job (triggered by contracts/** too) calls lint-go, not lint.
lint-contracts:
	@diff -r -x fixtures -x '*.md' contracts $(GO_CONTRACTS) \
		|| { echo 'contracts drifted from $(GO_CONTRACTS): run make contracts-sync' >&2; exit 1; }

contracts-sync:
	rm -f $(GO_CONTRACTS)/*.schema.json
	cp contracts/*.schema.json $(GO_CONTRACTS)/

# The three cross-language suites: every shared fixture and hash vector, in each language.
contracts: sync lint-contracts
	$(UV) pytest tests/contracts/test_fixtures.py
	scripts/test-java.sh test -Dtest=ContractFixturesTest
	scripts/test-go.sh go test -race -run '^TestFixtures' ./internal/contracts/

lint-python: sync
	$(UV) ruff check .
	$(UV) ruff format --check .
	$(UV) mypy
	$(UV) lint-imports

lint-java:
	scripts/test-java.sh spotless:check

lint-go: lint-contracts
	scripts/test-go.sh lint

test: test-python test-java test-go

test-python: sync
	$(UV) pytest --cov --cov-report=term-missing

test-java:
	scripts/test-java.sh clean verify

test-go:
	scripts/test-go.sh test

audit: audit-python audit-go

audit-python: sync
	mkdir -p $(AUDIT_DIR)
	uv export --frozen --all-groups --no-emit-project --format requirements.txt --quiet \
		--output-file $(AUDIT_DIR)/requirements.txt
	$(UV) pip-audit --strict --progress-spinner off --disable-pip --require-hashes \
		--requirement $(AUDIT_DIR)/requirements.txt

audit-go:
	scripts/test-go.sh audit

# Secrets over the full history of HEAD (pinned gitleaks container), workflow lint (pinned
# actionlint container) and the repository hygiene hooks.
repo-checks: sync
	scripts/scan-secrets.sh
	scripts/lint-workflows.sh
	$(UV) pre-commit run --all-files --show-diff-on-failure

# What GitHub CI runs on every PR (.github/workflows/ci.yml); CI also runs `make audit` when a
# lockfile, a Go module or docker/versions.env changes.
ci: lint test repo-checks
