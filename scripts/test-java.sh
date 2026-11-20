#!/usr/bin/env bash
# Runs Maven for services/comms-agent inside the digest-pinned Temurin 25 image; the host JDK and
# any host Maven are never used. Arguments are Maven goals (default: clean verify).
set -euo pipefail
cd "$(dirname "$0")/.."
image=$(sed -n 's/^MAVEN_IMAGE=//p' docker/versions.env)
[[ "$image" == *@sha256:* ]] || { echo 'MAVEN_IMAGE must be pinned by digest in docker/versions.env' >&2; exit 1; }
mkdir -p .local/maven
if [[ $# -eq 0 ]]; then set -- clean verify; fi
docker run --rm --user "$(id -u):$(id -g)" \
  -e HOME=/tmp \
  -v "$PWD:$PWD" -w "$PWD/services/comms-agent" \
  "$image" \
  mvn -B -ntp -Dmaven.repo.local="$PWD/.local/maven" "$@"
