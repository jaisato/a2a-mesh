#!/usr/bin/env bash
# Pure-bash probe of Keycloak 26's management readiness endpoint on port 9000 (no curl/wget needed).
set -euo pipefail

exec 3<>/dev/tcp/127.0.0.1/9000
printf 'GET /health/ready HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n' >&3
IFS= read -r status <&3
[[ "$status" == *"200"* ]]
