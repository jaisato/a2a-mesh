#!/usr/bin/env bash
# Generates production-only ES256 signing keys, trust.json and console-approver.jwks.json inside
# MESH_SECRETS_DIR (default: /etc/a2a-mesh/secrets) for compose.prod.yaml.
#
# Never generates approver-test.pem or approver-local.jwks.json, never overwrites existing keys and
# never prints key material. When run as root on the VPS, sets ownership to 10001:10001 so all
# hardened non-root containers read their 0600 private keys without compose.local.yaml.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SECRETS_DIR="${1:-${MESH_SECRETS_DIR:-/etc/a2a-mesh/secrets}}"
MESH_UID=10001
MESH_GID=10001

umask 077
mkdir -p -m 750 "$SECRETS_DIR"

for name in comms-agent diagnosis-agent ops-agent console-approver; do
  key="$SECRETS_DIR/${name}.pem"
  if [[ ! -f "$key" ]]; then
    openssl genpkey -algorithm EC -pkeyopt ec_paramgen_curve:P-256 -out "$key"
    chmod 600 "$key"
    echo "created $key (0600)"
  else
    chmod 600 "$key"
    echo "kept existing $key"
  fi
done

uv run --frozen --project "$ROOT" python "$ROOT/scripts/write-trust-file.py" \
  --out "$SECRETS_DIR/trust.json" \
  --key "comms-agent=$SECRETS_DIR/comms-agent.pem" \
  --key "diagnosis-agent=$SECRETS_DIR/diagnosis-agent.pem" \
  --key "ops-agent=$SECRETS_DIR/ops-agent.pem"

uv run --frozen --project "$ROOT" python "$ROOT/scripts/write-jwks.py" \
  --key "$SECRETS_DIR/console-approver.pem" \
  --out "$SECRETS_DIR/console-approver.jwks.json"

chmod 644 "$SECRETS_DIR/trust.json" "$SECRETS_DIR/console-approver.jwks.json"

if [[ "$(id -u)" -eq 0 ]]; then
  chown "$MESH_UID:$MESH_GID" \
    "$SECRETS_DIR" \
    "$SECRETS_DIR/comms-agent.pem" \
    "$SECRETS_DIR/diagnosis-agent.pem" \
    "$SECRETS_DIR/ops-agent.pem" \
    "$SECRETS_DIR/console-approver.pem" \
    "$SECRETS_DIR/trust.json" \
    "$SECRETS_DIR/console-approver.jwks.json"
  echo "ownership set to ${MESH_UID}:${MESH_GID} in $SECRETS_DIR"
else
  echo "note: not running as root; on the VPS run:"
  echo "  sudo chown -R ${MESH_UID}:${MESH_GID} $SECRETS_DIR"
fi
