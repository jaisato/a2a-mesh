# Every target works from a fresh clone. Python runs through uv against the frozen lockfile;
# Java and Go run in digest-pinned containers (scripts/test-java.sh, scripts/test-go.sh), so the
# host needs only uv, Docker, git and python3.
UV := uv run --frozen
AUDIT_DIR := .local/audit
GO_CONTRACTS := services/ops-agent/internal/contracts/schemas
# Compose reads image references from docker/versions.env and the passwords and overrides of
# .env.local (`make bootstrap`); the local file runs services as you so they can read the 0600 keys
# of `make keys`. Expanded on use (=), so `make up` sees the .env.local its bootstrap just created.
COMPOSE = docker compose --env-file docker/versions.env $(if $(wildcard .env.local),--env-file .env.local) \
	-f compose.yaml -f compose.local.yaml
COMPOSE_OBS = $(COMPOSE) -f compose.observability.yaml
# One Compose project (and image tag) per stack, so parallel worktrees neither rebuild nor tear down
# each other's stack: `make up COMPOSE_PROJECT_NAME=a2a-mesh-pr8`. Host ports are still shared.
export COMPOSE_PROJECT_NAME ?= a2a-mesh
export MESH_UID := $(shell id -u)
export MESH_GID := $(shell id -g)
# One ES256 card signing key per agent and the trust file that pins them, plus the console's
# approval key (console-approver.jwks.json for production) and the local combined JWKS (console +
# test approver marked mesh_test_only) so both `make check` and `make check-console` work locally.
AGENT_KEYS := .local/keys/comms-agent.pem .local/keys/diagnosis-agent.pem .local/keys/ops-agent.pem
TRUST_FILE := .local/keys/trust.json
CONSOLE_KEY := .local/keys/console-approver.pem
CONSOLE_JWKS := .local/keys/console-approver.jwks.json
LOCAL_APPROVER_JWKS := .local/keys/approver-local.jwks.json

.PHONY: bootstrap sync lint lint-contracts lint-python lint-java lint-go test test-python test-java \
	test-go contracts contracts-sync audit audit-python audit-go repo-checks lint-compose ci keys up \
	down logs keycloak-users check check-console audit-chain-verify security-check resume-check \
	hitl-expiry-check conformance reconcile chaos prod-smoke up-siblings down-siblings siblings-check \
	up-observability down-observability logs-observability trace-check eval eval-live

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
	# orjson 3.13.0 (transitive via langgraph-sdk/langsmith) is the latest PyPI release;
	# PYSEC-2026-4403..4406 have no upstream fix yet. Remove these ignores once orjson > 3.13.0 ships.
	$(UV) pip-audit --strict --progress-spinner off --disable-pip --require-hashes \
		--ignore-vuln PYSEC-2026-4403 --ignore-vuln PYSEC-2026-4404 \
		--ignore-vuln PYSEC-2026-4405 --ignore-vuln PYSEC-2026-4406 \
		--requirement $(AUDIT_DIR)/requirements.txt

audit-go:
	scripts/test-go.sh audit

# Secrets over the full history of HEAD (pinned gitleaks container), workflow lint (pinned
# actionlint container), the Compose model and the repository hygiene hooks.
repo-checks: sync lint-compose
	scripts/scan-secrets.sh
	scripts/lint-workflows.sh
	$(UV) pre-commit run --all-files --show-diff-on-failure

# Validates the Compose files without secrets or keys: .env.example stands in for .env.local and
# the passwords `make bootstrap` generates get an obviously fake value, so no real one is needed.
BOOTSTRAP_PASSWORDS := POSTGRES_PASSWORD KEYCLOAK_ADMIN_PASSWORD KEYCLOAK_DB_PASSWORD \
	KEYCLOAK_CONSOLE_CLIENT_SECRET KEYCLOAK_DIAGNOSIS_WORKER_CLIENT_SECRET \
	KEYCLOAK_CONSOLE_SERVICE_CLIENT_SECRET KEYCLOAK_INTAKE_CLIENT_SECRET \
	KEYCLOAK_TOOLS_CLIENT_SECRET MESH_TEMPORAL_CODEC_KEY \
	TEMPORAL_DB_PASSWORD TEMPORAL_VISIBILITY_DB_PASSWORD \
	MESH_DIAGNOSIS_DB_PASSWORD MESH_COMMS_DB_PASSWORD MESH_OPS_DB_PASSWORD \
	MESH_CONSOLE_DB_PASSWORD
lint-compose:
	env $(addsuffix =fake-for-lint-only,$(BOOTSTRAP_PASSWORDS)) \
		docker compose --env-file docker/versions.env --env-file .env.example \
		-f compose.yaml -f compose.local.yaml -f compose.conformance.yaml config --quiet
	env $(addsuffix =fake-for-lint-only,$(BOOTSTRAP_PASSWORDS)) \
		MESH_LEGACY_TENANT_ID=00000000-0000-4000-8000-000000000000 \
		docker compose --env-file docker/versions.env --env-file .env.example \
		-f compose.yaml -f compose.local.yaml -f compose.siblings.yaml config --quiet
	env $(addsuffix =fake-for-lint-only,$(BOOTSTRAP_PASSWORDS)) \
		docker compose --env-file docker/versions.env --env-file .env.example \
		-f compose.yaml -f compose.local.yaml -f compose.observability.yaml config --quiet
	env $(addsuffix =fake-for-lint-only,$(BOOTSTRAP_PASSWORDS)) \
		docker compose --env-file docker/versions.env --env-file .env.example \
		-f compose.yaml -f compose.local.yaml -f compose.observatory.yaml config --quiet
	docker compose --env-file docker/versions.env --env-file .env.prod.example \
		-f compose.yaml -f compose.prod.yaml config --quiet

# Card signing keys and approval signing keys: EC P-256 PKCS#8, 0600, never printed and never
# overwritten; then the trust file pins each agent key's RFC 7638 thumbprint, console-approver.jwks
# holds only the console key (production) and approver-local.jwks combines console + test key.
keys: $(AGENT_KEYS) $(TRUST_FILE) $(CONSOLE_JWKS) $(LOCAL_APPROVER_JWKS)

$(TRUST_FILE): $(AGENT_KEYS)
	@$(UV) python scripts/write-trust-file.py --out $@ \
		$(foreach key,$(AGENT_KEYS),--key $(basename $(notdir $(key)))=$(key))

$(CONSOLE_JWKS): $(CONSOLE_KEY)
	@$(UV) python scripts/write-jwks.py --key $< --out $@

$(LOCAL_APPROVER_JWKS): $(CONSOLE_KEY) .local/keys/approver-test.pem
	@$(UV) python scripts/write-jwks.py --key $(CONSOLE_KEY) --test-key .local/keys/approver-test.pem --out $@

.local/keys/%.pem:
	@mkdir -p -m 700 .local/keys
	@umask 077 && openssl genpkey -algorithm EC -pkeyopt ec_paramgen_curve:P-256 -out $@
	@chmod 600 $@ && echo "created $@ (0600)"

up: bootstrap keys
	$(COMPOSE) up --build --detach --wait --wait-timeout 300

down:
	$(COMPOSE) down --remove-orphans

# Every service's logs, for a failed `make check` (integration.yml prints them before `make down`).
logs:
	$(COMPOSE) logs --no-color --timestamps

# Against `make up`: comms-agent's signed card and one draft_notice round trip; ops-agent's signed
# card, propose_ticket and an open_ticket sent twice (one ticket) with a test approval; then the
# five eval scenarios through diagnosis-agent and its Temporal workflow, which delegates the drafts
# to the real comms-agent and the proposals to ops-agent, waits for the human review that
# scripts/approve-test.py plays with the TEST approver key, then publishes and opens what it approved.
check:
	$(UV) python scripts/check-comms.py
	$(UV) python scripts/check-ops.py
	$(UV) python scripts/check-diagnosis.py

# Local-only: creates/updates demo users `approver` and `viewer` in Keycloak with random passwords
# written to .env.local (0600, never printed).
keycloak-users:
	MESH_COMPOSE="$(COMPOSE)" scripts/keycloak-users.sh

# Against `make up keycloak-users`: real OIDC login through Keycloak form, incident creation,
# approve/edit/reject through the console, public /avisos check, viewer 403, CSRF 403 and audit.
check-console:
	MESH_COMPOSE="$(COMPOSE)" $(UV) python scripts/check-console.py

# Recomputes and verifies the entire hash-chained audit trail in mesh_console.
audit-chain-verify:
	$(COMPOSE) exec -T console mesh-audit-verify

# Against `make up`: live OAuth2 negative security matrix (missing bearer, alg:none, forged RSA/HS,
# wrong audience, wrong skill scope, least-privilege client scopes, cross-caller task isolation and
# Temporal AES-256-GCM encrypted payload check).
security-check:
	$(UV) python scripts/check-security.py

# Against `make up`: durable execution. diagnosis-worker is recreated with a fault point that stops
# it after the diagnose activity; the check kills it there, again while the run waits for its review
# and once more right after its first approved side effect, and expects the incident to finish with
# one set of drafts, no LLM activity run twice and each side effect done once. The worker is left as
# `make up` started it whatever the outcome.
resume-check:
	MESH_FAULT_POINT=worker.after:diagnose $(COMPOSE) up --detach --wait diagnosis-worker
	MESH_COMPOSE="$(COMPOSE)" $(UV) python scripts/check-diagnosis.py --resume; status=$$?; \
		$(COMPOSE) up --detach --wait diagnosis-worker; exit $$status

# Against `make up`: a review nobody decides. diagnosis-worker is recreated with the review timers
# shortened to seconds (MESH_REVIEW_TIMERS_SECONDS, refused outside local and test); the incident
# must be reminded, escalated and end expired with nothing published or opened. The worker is left
# as `make up` started it whatever the outcome.
hitl-expiry-check:
	MESH_REVIEW_TIMERS_SECONDS=5,10,20 $(COMPOSE) up --detach --wait diagnosis-worker
	$(UV) python scripts/check-diagnosis.py --expiry; status=$$?; \
		$(COMPOSE) up --detach --wait diagnosis-worker; exit $$status

# The A2A TCK at the MUST level against `make up` (not part of `make ci`): comms-agent,
# ops-agent and diagnosis-agent run with the TCK scenarios only while the TCK runs, then are
# recreated as `make up` left them. All three agents are always run; the target fails if any
# agent's failures differ from config/tck-expected-failures.json.
conformance:
	$(COMPOSE) -f compose.conformance.yaml up --detach --wait --wait-timeout 300 \
		comms-agent ops-agent diagnosis-agent
	status=0; \
		scripts/conformance.sh comms-agent || status=$$?; \
		scripts/conformance.sh ops-agent || status=$$?; \
		scripts/conformance.sh diagnosis-agent || status=$$?; \
		$(COMPOSE) up --detach --wait --wait-timeout 300 comms-agent ops-agent diagnosis-agent; \
		exit $$status

# Reconcile stuck non-terminal diagnosis tasks in Postgres against Temporal workflow statuses.
reconcile:
	$(COMPOSE) exec -T diagnosis-agent mesh-reconcile --json

# Chaos suite (docs/resilience.md): 7 failure scenarios x 50 incidents against `make up` (release
# gate, not part of `make ci`). Proves 100% resumed/reconciled, 0 duplicates and 0 open workflows.
chaos: sync
	MESH_COMPOSE="$(COMPOSE)" $(UV) python scripts/run-chaos.py --json-out .local/chaos/latest.json

# Local smoke test of standalone production Compose (compose.yaml + compose.prod.yaml without
# compose.local.yaml): uid 10001 secrets, MESH_ENV=production, zero host ports (not part of `make ci`).
prod-smoke:
	bash scripts/check-prod-local.sh

# The siblings profile (docs/integracion-hermanos.md): the stack of `make up` wired to
# rodalies-pulse, legacy-to-ai and pregunta-dades running on this host. Needs .local/siblings/
# and MESH_LEGACY_TENANT_ID in .env.local. Stop it with `make down-siblings`: `make down` does not
# know the overlay's network.
up-siblings: bootstrap keys
	$(COMPOSE) -f compose.siblings.yaml up --build --detach --wait --wait-timeout 300

down-siblings:
	$(COMPOSE) -f compose.siblings.yaml down --remove-orphans

# Against `make up-siblings`: probes the three siblings read-only and SKIPS (exit 0) when one is
# down or unconfigured, then checks the live world, P4's tools through mesh-tools, one ticket
# opened in legacy-to-ai (and read back) and the intake's workflows. Never part of `make ci`.
siblings-check:
	$(UV) python scripts/check-siblings.py

# Local observability stack (docs/observability.md): adds OTel Collector + Jaeger v2 on loopback
# (http://127.0.0.1:18091) and exports OTLP/HTTP from every mesh service.
up-observability: bootstrap keys
	$(COMPOSE_OBS) up --build --detach --wait --wait-timeout 300

down-observability:
	$(COMPOSE_OBS) down --remove-orphans

logs-observability:
	$(COMPOSE_OBS) logs --no-color --timestamps

# Against `make up-observability`: runs one full approved incident and verifies ONE continuous
# trace in Jaeger v2 covering all five services with valid cross-service parent/child links and
# zero forbidden content attributes.
trace-check:
	$(UV) python scripts/check-traces.py

# Trajectory evals (docs/evals.md): 40 deterministic scenarios as a fast CI gate, plus live mode.
eval: sync
	$(UV) python scripts/run-evals.py --mode fake --json-out .local/evals/latest.json

eval-live: sync
	$(UV) python scripts/run-evals.py --mode live --json-out .local/evals/live.json

# What GitHub CI runs on every PR (.github/workflows/ci.yml); CI also runs `make audit` when a
# lockfile, a Go module or docker/versions.env changes.
ci: lint test eval repo-checks
