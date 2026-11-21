#!/usr/bin/env bash
# Renders realm-mesh.json from the committed secret-free template into tmpfs, injecting the
# confidential console client secret and redirect base URL from environment variables, then starts
# Keycloak in production mode. Pure bash (no awk/sed/python dependency in UBI9 micro).
set -euo pipefail

: "${KEYCLOAK_CONSOLE_CLIENT_SECRET:?KEYCLOAK_CONSOLE_CLIENT_SECRET is required}"
: "${MESH_CONSOLE_PUBLIC_URL:?MESH_CONSOLE_PUBLIC_URL is required}"

if [[ ! "$KEYCLOAK_CONSOLE_CLIENT_SECRET" =~ ^[A-Za-z0-9._-]+$ ]]; then
  echo "KEYCLOAK_CONSOLE_CLIENT_SECRET contains unsupported characters" >&2
  exit 1
fi
if [[ ! "$MESH_CONSOLE_PUBLIC_URL" =~ ^https?://[A-Za-z0-9.:-]+/?$ ]]; then
  echo "MESH_CONSOLE_PUBLIC_URL must be an http(s) origin URL" >&2
  exit 1
fi

url="${MESH_CONSOLE_PUBLIC_URL%/}"
template="${MESH_REALM_TEMPLATE:-/opt/keycloak/conf/realm-mesh.json.tpl}"
import_dir="${MESH_REALM_IMPORT_DIR:-/opt/keycloak/data/import}"
kc_bin="${MESH_KC_BIN:-/opt/keycloak/bin/kc.sh}"

content=$(<"$template")
content="${content//\$\{KEYCLOAK_CONSOLE_CLIENT_SECRET\}/$KEYCLOAK_CONSOLE_CLIENT_SECRET}"
content="${content//\$\{MESH_CONSOLE_PUBLIC_URL\}/$url}"

umask 077
mkdir -p "$import_dir"
printf '%s\n' "$content" > "$import_dir/realm-mesh.json"
unset KEYCLOAK_CONSOLE_CLIENT_SECRET

exec "$kc_bin" "$@"
