#!/usr/bin/env bash
# Runs the A2A TCK (a2aproject/a2a-tck 1.0.0.alpha3, pinned by commit) at the MUST level over
# JSON-RPC against one agent of `make up`: conformance.sh [comms-agent|ops-agent] [pytest args].
# The TCK trusts the URLs in the Agent Card, which name the in-network host
# (http://<agent>:8080), so it runs inside the Compose network in the digest-pinned uv image.
# Reports land in .local/a2a-tck/reports-<agent>/. Not part of `make ci`.
set -euo pipefail
cd "$(dirname "$0")/.."
TCK_REPO=https://github.com/a2aproject/a2a-tck
TCK_SHA=5daf0144b4a4adbdefb62180739b13c5bd7d8196 # tag 1.0.0.alpha3
image=$(sed -n 's/^UV_IMAGE=//p' docker/versions.env)
[[ "$image" == *@sha256:* ]] || { echo 'UV_IMAGE must be pinned by digest in docker/versions.env' >&2; exit 1; }
service=${1:-comms-agent}
shift $(( $# > 0 ? 1 : 0 ))
tck=.local/a2a-tck
if [[ ! -d $tck/.git ]]; then
  git clone --quiet "$TCK_REPO" "$tck"
fi
if [[ $(git -C "$tck" rev-parse HEAD) != "$TCK_SHA" ]]; then
  git -C "$tck" fetch --quiet origin "$TCK_SHA"
  git -C "$tck" checkout --quiet --detach "$TCK_SHA"
fi
network=$(docker inspect --format '{{range $name, $_ := .NetworkSettings.Networks}}{{$name}}{{end}}' \
  "$(docker compose --env-file docker/versions.env -f compose.yaml ps -q "$service")")
status=0
docker run --rm --network "$network" --user "$(id -u):$(id -g)" \
  -e HOME=/tmp -e UV_CACHE_DIR=/tmp/uv-cache -e UV_PROJECT_ENVIRONMENT=/tmp/tck-venv \
  -v "$PWD/$tck:/tck" -w /tck "$image" \
  uv run --frozen --python 3.13 ./run_tck.py --sut-host "http://$service:8080" \
    --transport jsonrpc --level must "$@" || status=$?
if [[ -d $tck/reports ]]; then rm -rf "$tck/reports-$service" && cp -r "$tck/reports" "$tck/reports-$service"; fi
exit $status
