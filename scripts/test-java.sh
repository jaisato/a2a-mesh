#!/usr/bin/env bash
# Runs Maven for services/comms-agent inside the digest-pinned Temurin 25 image; the host JDK and
# any host Maven are never used. Arguments are Maven goals (default: clean verify).
set -euo pipefail
cd "$(dirname "$0")/.."
image=$(sed -n 's/^MAVEN_IMAGE=//p' docker/versions.env)
[[ "$image" == *@sha256:* ]] || { echo 'MAVEN_IMAGE must be pinned by digest in docker/versions.env' >&2; exit 1; }
mkdir -p .local/maven
if [[ $# -eq 0 ]]; then set -- clean verify; fi
# Only goals that run the tests talk to Docker: the notice store tests start a disposable Postgres
# with Testcontainers, so this one container gets the Docker socket (root-equivalent on the host)
# and the host network (the randomly published port is reachable on 127.0.0.1). Formatting and any
# other goal run without either, as in scripts/test-go.sh.
docker_access=()
for goal in "$@"; do
  if [[ "$goal" =~ ^(test|package|verify|install)$ ]]; then
    postgres=$(sed -n 's/^POSTGRES_IMAGE=//p' docker/versions.env)
    [[ "$postgres" == *@sha256:* ]] || { echo 'POSTGRES_IMAGE must be pinned by digest in docker/versions.env' >&2; exit 1; }
    docker_access=(--network host --group-add "$(stat -c %g /var/run/docker.sock)"
      -v /var/run/docker.sock:/var/run/docker.sock
      -e TESTCONTAINERS_HOST_OVERRIDE=127.0.0.1 -e COMMS_TEST_POSTGRES_IMAGE="$postgres")
  fi
done
docker run --rm --user "$(id -u):$(id -g)" "${docker_access[@]}" \
  -e HOME=/tmp \
  -v "$PWD:$PWD" -w "$PWD/services/comms-agent" \
  "$image" \
  mvn -B -ntp -Dmaven.repo.local="$PWD/.local/maven" "$@"
