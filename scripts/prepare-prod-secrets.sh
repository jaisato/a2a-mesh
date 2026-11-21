#!/usr/bin/env bash
# Generates production-only ES256 signing keys, trust.json and console-approver.jwks.json inside
# MESH_SECRETS_DIR (default: /etc/a2a-mesh/secrets) for compose.prod.yaml.
#
# Usage:
#   prepare-prod-secrets.sh [--trust-only] [--force-jwks] [SECRETS_DIR]
#
# Guarantees:
# - Never generates approver-test.pem or approver-local.jwks.json, and fails closed if either
#   exists in SECRETS_DIR.
# - Never overwrites existing .pem private keys and never prints key material.
# - Refuses to overwrite a multi-key console-approver.jwks.json (active key-rotation overlap)
#   unless --force-jwks is passed; --trust-only regenerates only trust.json.
# - Tightens directory (0750) and file permissions (0600 private, 0644 public). When run as root,
#   sets ownership to 10001:10001 and avoids running uv as root (prefers existing .venv/bin/python
#   or SUDO_USER).
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
MESH_UID=10001
MESH_GID=10001
TRUST_ONLY=false
FORCE_JWKS=false
SECRETS_DIR=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --trust-only) TRUST_ONLY=true; shift ;;
    --force-jwks) FORCE_JWKS=true; shift ;;
    -h|--help)
      echo "usage: $0 [--trust-only] [--force-jwks] [SECRETS_DIR]"
      exit 0
      ;;
    *)
      if [[ -n "$SECRETS_DIR" ]]; then
        echo "unexpected argument: $1" >&2
        exit 2
      fi
      SECRETS_DIR="$1"
      shift
      ;;
  esac
done

SECRETS_DIR="${SECRETS_DIR:-${MESH_SECRETS_DIR:-/etc/a2a-mesh/secrets}}"

run_python() {
  if [[ -x "$ROOT/.venv/bin/python" ]]; then
    "$ROOT/.venv/bin/python" "$@"
  elif [[ "$(id -u)" -eq 0 && -n "${SUDO_USER:-}" ]]; then
    sudo -u "$SUDO_USER" -- uv run --frozen --project "$ROOT" python "$@"
  else
    uv run --frozen --project "$ROOT" python "$@"
  fi
}

umask 077
mkdir -p -m 750 "$SECRETS_DIR"
chmod 750 "$SECRETS_DIR"

for forbidden in approver-test.pem approver-local.jwks.json; do
  if [[ -e "$SECRETS_DIR/$forbidden" ]]; then
    echo "ERROR: test-only file $SECRETS_DIR/$forbidden must never exist in production secrets" >&2
    exit 1
  fi
done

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

run_python "$ROOT/scripts/write-trust-file.py" \
  --out "$SECRETS_DIR/trust.json" \
  --key "comms-agent=$SECRETS_DIR/comms-agent.pem" \
  --key "diagnosis-agent=$SECRETS_DIR/diagnosis-agent.pem" \
  --key "ops-agent=$SECRETS_DIR/ops-agent.pem"

JWKS_FILE="$SECRETS_DIR/console-approver.jwks.json"
if [[ "$TRUST_ONLY" == "false" ]]; then
  if [[ -f "$JWKS_FILE" && "$FORCE_JWKS" == "false" ]]; then
    key_count="$(python3 -c 'import json,sys; print(len(json.load(open(sys.argv[1]))["keys"]))' "$JWKS_FILE")"
    if [[ "$key_count" -gt 1 ]]; then
      echo "ERROR: $JWKS_FILE holds $key_count keys (active rotation overlap); pass --trust-only or --force-jwks" >&2
      exit 1
    fi
  fi
  run_python "$ROOT/scripts/write-jwks.py" \
    --key "$SECRETS_DIR/console-approver.pem" \
    --out "$JWKS_FILE"
fi

chmod 644 "$SECRETS_DIR/trust.json"
if [[ -f "$JWKS_FILE" ]]; then
  chmod 644 "$JWKS_FILE"
fi

if [[ "$(id -u)" -eq 0 ]]; then
  chown "$MESH_UID:$MESH_GID" \
    "$SECRETS_DIR" \
    "$SECRETS_DIR/comms-agent.pem" \
    "$SECRETS_DIR/diagnosis-agent.pem" \
    "$SECRETS_DIR/ops-agent.pem" \
    "$SECRETS_DIR/console-approver.pem" \
    "$SECRETS_DIR/trust.json" \
    "$JWKS_FILE"
  echo "ownership set to ${MESH_UID}:${MESH_GID} in $SECRETS_DIR"
else
  echo "note: not running as root; on the VPS run:"
  echo "  sudo chown -R ${MESH_UID}:${MESH_GID} $SECRETS_DIR"
fi
