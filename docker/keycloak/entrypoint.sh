#!/usr/bin/env bash
# Renders realm-mesh.json from the committed secret-free template into tmpfs, injecting the
# confidential client secrets and console redirect base URL from environment variables, then starts
# Keycloak in production mode. Pure bash (no awk/sed/python dependency in UBI9 micro).
set -euo pipefail

SECRET_VARS=(
  KEYCLOAK_CONSOLE_CLIENT_SECRET
  KEYCLOAK_DIAGNOSIS_WORKER_CLIENT_SECRET
  KEYCLOAK_CONSOLE_SERVICE_CLIENT_SECRET
  KEYCLOAK_INTAKE_CLIENT_SECRET
  KEYCLOAK_TOOLS_CLIENT_SECRET
)

for var in "${SECRET_VARS[@]}"; do
  val="${!var:-}"
  if [[ -z "$val" ]]; then
    echo "${var} is required" >&2
    exit 1
  fi
  if [[ ! "$val" =~ ^[A-Za-z0-9._-]+$ ]]; then
    echo "${var} contains unsupported characters" >&2
    exit 1
  fi
done

: "${MESH_CONSOLE_PUBLIC_URL:?MESH_CONSOLE_PUBLIC_URL is required}"
if [[ ! "$MESH_CONSOLE_PUBLIC_URL" =~ ^https?://[A-Za-z0-9.:-]+/?$ ]]; then
  echo "MESH_CONSOLE_PUBLIC_URL must be an http(s) origin URL" >&2
  exit 1
fi

url="${MESH_CONSOLE_PUBLIC_URL%/}"
template="${MESH_REALM_TEMPLATE:-/opt/keycloak/conf/realm-mesh.json.tpl}"
import_dir="${MESH_REALM_IMPORT_DIR:-/opt/keycloak/data/import}"
kc_bin="${MESH_KC_BIN:-/opt/keycloak/bin/kc.sh}"

content=$(<"$template")
for var in "${SECRET_VARS[@]}"; do
  val="${!var}"
  placeholder="\${${var}}"
  content="${content//"$placeholder"/$val}"
done
content="${content//\$\{MESH_CONSOLE_PUBLIC_URL\}/$url}"

umask 077
mkdir -p "$import_dir"
printf '%s\n' "$content" > "$import_dir/realm-mesh.json"
unset "${SECRET_VARS[@]}"

exec "$kc_bin" "$@"
