#!/usr/bin/env bash
# Local smoke test of the standalone production stack (compose.yaml + compose.prod.yaml WITHOUT
# compose.local.yaml):
#   1. Builds the four production images locally and tags them as ghcr.io/jaisato/a2a-mesh/*:smoke.
#   2. Creates an isolated temporary secrets directory owned by 10001:10001 (0600 private keys,
#      production-only console-approver.jwks.json — zero test keys).
#   3. Boots every production service EXCEPT cloudflared (no live Cloudflare Tunnel token locally)
#      under MESH_ENV=production, MESH_LLM_PROVIDER=openai and MESH_WORLD=rodalies-pulse with ZERO
#      published host ports.
#   4. Verifies every service reaches Healthy, zero host ports are bound, and /avisos + all three
#      signed Agent Cards respond over the private Compose network.
#   5. Tears down containers, temporary volume, temporary secrets and smoke tags cleanly.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

# shellcheck disable=SC1091
source docker/versions.env
# Always use an isolated ephemeral Compose project name so `down --volumes` never touches
# a developer's `a2a-mesh_postgres-data` volume.
PROJECT="a2a-mesh-prod-smoke-$$"
TAG="smoke-${RANDOM}-$$"
TMP_DIR="$(mktemp -d "${TMPDIR:-/tmp}/a2a-mesh-prod-smoke.XXXXXX")"
SECRETS_DIR="$TMP_DIR/secrets"
ENV_FILE="$TMP_DIR/.env.prod"

COMPOSE=(
  docker compose
  --project-name "$PROJECT"
  --env-file docker/versions.env
  --env-file "$ENV_FILE"
  -f compose.yaml
  -f compose.prod.yaml
)

cleanup() {
  local rc=$?
  echo "[prod-smoke] tearing down $PROJECT..."
  "${COMPOSE[@]}" down --remove-orphans --volumes >/dev/null 2>&1 || true
  for img in python comms-agent ops-agent keycloak; do
    docker image rm -f "ghcr.io/jaisato/a2a-mesh/${img}:${TAG}" >/dev/null 2>&1 || true
  done
  # Remove 10001:10001 files using the pinned Python image so host rm never hits permission errors.
  docker run --rm -v "$TMP_DIR:/cleanup" "$PYTHON_IMAGE" rm -rf /cleanup/secrets >/dev/null 2>&1 || true
  rm -rf "$TMP_DIR"
  exit "$rc"
}
trap cleanup EXIT

echo "[prod-smoke] generating production secrets (uid 10001:10001, 0600)..."
bash scripts/prepare-prod-secrets.sh "$SECRETS_DIR"
docker run --rm -v "$SECRETS_DIR:/secrets" "$PYTHON_IMAGE" \
  chown -R 10001:10001 /secrets

gen_hex() { openssl rand -hex "$1"; }

umask 077
cat > "$ENV_FILE" <<EOF
MESH_IMAGE_TAG=$TAG
MESH_SECRETS_DIR=$SECRETS_DIR
MESH_PUBLIC_HOSTNAME=mesh.jasato.com
MESH_AUTH_HOSTNAME=auth.mesh.jasato.com
CLOUDFLARE_TUNNEL_TOKEN=unused-for-local-prod-smoke
MESH_LLM_BASE_URL=https://llm-gateway.example.invalid/v1
MESH_LLM_API_KEY=smoke-not-a-real-key
MESH_LLM_MODEL=gemini-2.5-flash
MESH_RODALIES_URL=http://rodalies-pulse.example.invalid:8000
OTEL_EXPORTER_OTLP_ENDPOINT=
MESH_TEMPORAL_CODEC_KEY=$(gen_hex 32)
MESH_TEMPORAL_CODEC_KEY_ID=k1
MESH_TEMPORAL_CODEC_LEGACY_KEYS=
POSTGRES_PASSWORD=$(gen_hex 24)
TEMPORAL_DB_PASSWORD=$(gen_hex 24)
TEMPORAL_VISIBILITY_DB_PASSWORD=$(gen_hex 24)
MESH_DIAGNOSIS_DB_PASSWORD=$(gen_hex 24)
MESH_COMMS_DB_PASSWORD=$(gen_hex 24)
MESH_OPS_DB_PASSWORD=$(gen_hex 24)
MESH_CONSOLE_DB_PASSWORD=$(gen_hex 24)
KEYCLOAK_DB_PASSWORD=$(gen_hex 24)
KEYCLOAK_ADMIN_PASSWORD=$(gen_hex 24)
KEYCLOAK_CONSOLE_CLIENT_SECRET=$(gen_hex 24)
KEYCLOAK_DIAGNOSIS_WORKER_CLIENT_SECRET=$(gen_hex 24)
KEYCLOAK_CONSOLE_SERVICE_CLIENT_SECRET=$(gen_hex 24)
KEYCLOAK_INTAKE_CLIENT_SECRET=$(gen_hex 24)
KEYCLOAK_TOOLS_CLIENT_SECRET=$(gen_hex 24)
EOF
chmod 600 "$ENV_FILE"

echo "[prod-smoke] building production images locally under ghcr.io/jaisato/a2a-mesh/*:${TAG}..."
docker build --build-arg "UV_IMAGE=$UV_IMAGE" --build-arg "PYTHON_IMAGE=$PYTHON_IMAGE" \
  -f docker/python.Dockerfile -t "ghcr.io/jaisato/a2a-mesh/python:${TAG}" .
docker build --build-arg "MAVEN_IMAGE=$MAVEN_IMAGE" --build-arg "JRE_IMAGE=$JRE_IMAGE" \
  -f services/comms-agent/Dockerfile -t "ghcr.io/jaisato/a2a-mesh/comms-agent:${TAG}" .
docker build --build-arg "GO_IMAGE=$GO_IMAGE" \
  -f services/ops-agent/Dockerfile -t "ghcr.io/jaisato/a2a-mesh/ops-agent:${TAG}" .
docker build --build-arg "KEYCLOAK_IMAGE=$KEYCLOAK_IMAGE" --build-arg "UBI_IMAGE=$UBI_IMAGE" \
  -f docker/keycloak/Dockerfile -t "ghcr.io/jaisato/a2a-mesh/keycloak:${TAG}" .

echo "[prod-smoke] booting standalone production stack (no compose.local.yaml, no host ports)..."
"${COMPOSE[@]}" up --no-build --detach --wait --wait-timeout 300 \
  postgres postgres-init temporal-schema temporal temporal-namespace \
  keycloak mesh-tools comms-agent ops-agent diagnosis-agent diagnosis-worker console

echo "[prod-smoke] verifying zero published host ports..."
PUBLISHED="$(docker ps --filter "label=com.docker.compose.project=${PROJECT}" --format '{{.Names}} {{.Ports}}' | grep '->' || true)"
if [[ -n "$PUBLISHED" ]]; then
  echo "[prod-smoke] ERROR: production stack published host ports: $PUBLISHED" >&2
  exit 1
fi

echo "[prod-smoke] verifying signed Agent Cards, /avisos and /healthz on internal Compose network..."
NETWORK="${PROJECT}_default"
docker run --rm --network "$NETWORK" "$PYTHON_IMAGE" python - <<'PY'
import json
import urllib.request

for url in (
    "http://comms-agent:8080/.well-known/agent-card.json",
    "http://ops-agent:8080/.well-known/agent-card.json",
    "http://diagnosis-agent:8080/.well-known/agent-card.json",
):
    with urllib.request.urlopen(url, timeout=10) as resp:
        assert resp.status == 200, (url, resp.status)
        card = json.loads(resp.read())
        assert card.get("signatures"), f"unsigned card: {url}"
        assert card.get("securitySchemes"), f"missing securitySchemes: {url}"
        print(f"[prod-smoke] OK signed card: {url}")

for url in (
    "http://console:8080/avisos",
    "http://console:8080/.well-known/jwks.json",
    "http://mesh-tools:8080/healthz",
    "http://diagnosis-worker:8080/healthz",
):
    with urllib.request.urlopen(url, timeout=10) as resp:
        assert resp.status == 200, (url, resp.status)
        body = resp.read().decode("utf-8")
        if url.endswith("jwks.json"):
            jwks = json.loads(body)
            assert len(jwks["keys"]) == 1, f"expected 1 prod approver key, got {jwks}"
            assert not jwks["keys"][0].get("mesh_test_only"), "test key leaked into prod JWKS!"
        print(f"[prod-smoke] OK endpoint: {url}")
PY

echo "[prod-smoke] verifying runtime container memory footprint..."
mapfile -t cids < <(docker ps --filter "label=com.docker.compose.project=${PROJECT}" -q)
docker stats --no-stream --format "table {{.Name}}\t{{.MemUsage}}\t{{.MemPerc}}" "${cids[@]}"

echo "[prod-smoke] PASS: standalone production stack verified cleanly."
