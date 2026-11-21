#!/usr/bin/env bash
# Local-only: ensures .env.local holds random passwords for the two demo Keycloak users
# (`approver` with incident-approver + incident-viewer, `viewer` with incident-viewer only), then
# provisions/updates them and syncs the `console` client redirect URIs/secret inside the running
# Keycloak container via kcadm.sh (using /tmp for kcadm.config so read_only: true works).
# Never prints any secret.
set -euo pipefail
cd "$(dirname "$0")/.."
umask 077

[[ -f .env.local && ! -L .env.local ]] || { echo '.env.local is missing: run make bootstrap first.' >&2; exit 1; }
chmod 600 .env.local
if [[ -s .env.local && -n "$(tail -c 1 .env.local)" ]]; then printf '\n' >> .env.local; fi

random_secret() { od -An -N24 -tx1 /dev/urandom | tr -d ' \n'; }

ensure_secret() {
  local key="$1"
  if grep -q "^${key}=\$" .env.local; then
    echo "${key} is empty in .env.local: set a value or delete the line." >&2
    exit 1
  fi
  if ! grep -q "^${key}=" .env.local; then
    local val
    val=$(random_secret)
    [[ ${#val} -eq 48 ]] || { echo "Could not generate ${key}." >&2; exit 1; }
    printf '%s=%s\n' "$key" "$val" >> .env.local
  fi
}

read_env_value() {
  local key="$1"
  local line
  line=$(grep -m1 "^${key}=" .env.local || true)
  [[ -n "$line" ]] || { echo "${key} is missing from .env.local: run make bootstrap." >&2; exit 1; }
  printf '%s' "${line#*=}"
}

ensure_secret MESH_APPROVER_PASSWORD
ensure_secret MESH_VIEWER_PASSWORD

ADMIN_PW=$(read_env_value KEYCLOAK_ADMIN_PASSWORD)
CLIENT_SECRET=$(read_env_value KEYCLOAK_CONSOLE_CLIENT_SECRET)
WORKER_SECRET=$(read_env_value KEYCLOAK_DIAGNOSIS_WORKER_CLIENT_SECRET)
CONSOLE_SERVICE_SECRET=$(read_env_value KEYCLOAK_CONSOLE_SERVICE_CLIENT_SECRET)
INTAKE_SECRET=$(read_env_value KEYCLOAK_INTAKE_CLIENT_SECRET)
TOOLS_SECRET=$(read_env_value KEYCLOAK_TOOLS_CLIENT_SECRET)
APPROVER_PW=$(read_env_value MESH_APPROVER_PASSWORD)
VIEWER_PW=$(read_env_value MESH_VIEWER_PASSWORD)
CONSOLE_URL="http://127.0.0.1:${MESH_CONSOLE_PORT:-18087}"

read -r -a COMPOSE_CMD <<< "${MESH_COMPOSE:-docker compose --env-file docker/versions.env --env-file .env.local -f compose.yaml -f compose.local.yaml}"

# Pass secrets over stdin (never host argv or logs) to the container's kcadm.sh session.
# Use `bash -c` (not `bash -s <<EOF`) so stdin stays attached to the pipe instead of a heredoc.
REMOTE_SCRIPT='
set -euo pipefail
umask 077
IFS= read -r ADMIN_PW
IFS= read -r CLIENT_SECRET
IFS= read -r WORKER_SECRET
IFS= read -r CONSOLE_SERVICE_SECRET
IFS= read -r INTAKE_SECRET
IFS= read -r TOOLS_SECRET
IFS= read -r APPROVER_PW
IFS= read -r VIEWER_PW
IFS= read -r CONSOLE_URL

KCADM=/opt/keycloak/bin/kcadm.sh
CFG=$(mktemp /tmp/kcadm.XXXXXX)
trap "rm -f \"\$CFG\"" EXIT

"$KCADM" config credentials --config "$CFG" \
  --server http://127.0.0.1:8080 --realm master --user admin --password "$ADMIN_PW" >/dev/null

# Local-only: requests from host localhost cross the Docker bridge gateway IP, which Keycloak treats
# as external under the production default (sslRequired=external), setting Secure cookies over HTTP.
# Production keeps sslRequired=external in realm-mesh.json and never runs this script.
"$KCADM" update realms/mesh --config "$CFG" -s sslRequired=none >/dev/null

# Sync console client secret & redirect URIs so MESH_CONSOLE_PORT overrides work on reused volumes.
CLIENT_UUID=$("$KCADM" get clients --config "$CFG" -r mesh -q clientId=console --fields id --format csv --noquotes | tr -d "\r" | head -n 1)
[[ -n "$CLIENT_UUID" ]] || { echo "client console not found in realm mesh" >&2; exit 1; }
"$KCADM" update "clients/${CLIENT_UUID}" --config "$CFG" -r mesh \
  -s "secret=${CLIENT_SECRET}" \
  -s "redirectUris=[\"${CONSOLE_URL}/auth/callback\"]" \
  -s "webOrigins=[\"${CONSOLE_URL}\"]" \
  -s "attributes.\"post.logout.redirect.uris\"=${CONSOLE_URL}/*" >/dev/null

sync_service_client() {
  local cid="$1" secret="$2"
  local uuid
  uuid=$("$KCADM" get clients --config "$CFG" -r mesh -q "clientId=${cid}" --fields id --format csv --noquotes | tr -d "\r" | head -n 1)
  [[ -n "$uuid" ]] || { echo "service client ${cid} not found in realm mesh (recreate volume to re-import realm)" >&2; exit 1; }
  "$KCADM" update "clients/${uuid}" --config "$CFG" -r mesh -s "secret=${secret}" >/dev/null
}

sync_service_client diagnosis-worker "$WORKER_SECRET"
sync_service_client console-service "$CONSOLE_SERVICE_SECRET"
sync_service_client mesh-intake "$INTAKE_SECRET"
sync_service_client mesh-tools "$TOOLS_SECRET"

upsert_user() {
  local username="$1" password="$2" first="$3" last="$4" email="$5"
  local uid
  uid=$("$KCADM" get users --config "$CFG" -r mesh -q "username=${username}" -q exact=true --fields id --format csv --noquotes | tr -d "\r" | head -n 1)
  if [[ -z "$uid" ]]; then
    "$KCADM" create users --config "$CFG" -r mesh \
      -s "username=${username}" -s enabled=true -s emailVerified=true \
      -s "firstName=${first}" -s "lastName=${last}" -s "email=${email}" >/dev/null
  else
    "$KCADM" update "users/${uid}" --config "$CFG" -r mesh \
      -s enabled=true -s emailVerified=true \
      -s "firstName=${first}" -s "lastName=${last}" -s "email=${email}" >/dev/null
  fi
  "$KCADM" set-password --config "$CFG" -r mesh \
    --username "$username" --new-password "$password" >/dev/null
}

upsert_user approver "$APPROVER_PW" "Operador" "Rodalies" "approver@mesh.local"
"$KCADM" add-roles --config "$CFG" -r mesh --uusername approver \
  --rolename incident-approver --rolename incident-viewer >/dev/null

upsert_user viewer "$VIEWER_PW" "Observador" "Rodalies" "viewer@mesh.local"
"$KCADM" add-roles --config "$CFG" -r mesh --uusername viewer \
  --rolename incident-viewer >/dev/null
"$KCADM" remove-roles --config "$CFG" -r mesh --uusername viewer \
  --rolename incident-approver >/dev/null 2>&1 || true
'

printf '%s\n%s\n%s\n%s\n%s\n%s\n%s\n%s\n%s\n' \
  "$ADMIN_PW" "$CLIENT_SECRET" "$WORKER_SECRET" "$CONSOLE_SERVICE_SECRET" \
  "$INTAKE_SECRET" "$TOOLS_SECRET" "$APPROVER_PW" "$VIEWER_PW" "$CONSOLE_URL" \
| "${COMPOSE_CMD[@]}" exec -T keycloak bash -c "$REMOTE_SCRIPT"

echo 'keycloak users ready: approver (incident-approver, incident-viewer) and viewer (incident-viewer); passwords in .env.local'
