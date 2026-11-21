#!/usr/bin/env bash
# Runs the Go toolchain for services/ops-agent inside the digest-pinned golang image; there is no
# host Go. Usage: test-go.sh lint | test | audit | <command...> (default: test).
set -euo pipefail
cd "$(dirname "$0")/.."
setting() { sed -n "s/^$1=//p" docker/versions.env; }
image=$(setting GO_IMAGE)
[[ "$image" == *@sha256:* ]] || { echo 'GO_IMAGE must be pinned by digest in docker/versions.env' >&2; exit 1; }
mkdir -p .local/go/mod .local/go/build .local/go/path .local/go/reports

# Extra `docker run` flags; only `test` sets them (below).
docker_access=()

go_run() {
  docker run --rm --user "$(id -u):$(id -g)" "${docker_access[@]}" \
    -e HOME=/tmp -e GOTOOLCHAIN=local -e GOFLAGS=-modcacherw \
    -e GOPATH="$PWD/.local/go/path" -e GOMODCACHE="$PWD/.local/go/mod" -e GOCACHE="$PWD/.local/go/build" \
    -v "$PWD:$PWD" -w "$PWD/services/ops-agent" \
    "$image" "$@"
}

reports="$PWD/.local/go/reports"
case "${1:-test}" in
  lint)
    go_run sh -c 'unformatted=$(gofmt -l .); if [ -n "$unformatted" ]; then echo "gofmt needed:" >&2; echo "$unformatted" >&2; exit 1; fi'
    go_run go vet ./...
    ;;
  test)
    # Only the test run talks to Docker: the ticket store tests start a disposable Postgres with
    # Testcontainers, so this one container gets the Docker socket (root-equivalent on the host) and
    # the host network (the randomly published port is reachable on 127.0.0.1). Lint, audit and any
    # other command run without either (ADR-0006).
    postgres=$(setting POSTGRES_IMAGE)
    [[ "$postgres" == *@sha256:* ]] || { echo 'POSTGRES_IMAGE must be pinned by digest in docker/versions.env' >&2; exit 1; }
    docker_access=(--network host --group-add "$(stat -c %g /var/run/docker.sock)"
      -v /var/run/docker.sock:/var/run/docker.sock
      -e TESTCONTAINERS_HOST_OVERRIDE=127.0.0.1 -e OPS_TEST_POSTGRES_IMAGE="$postgres")
    go_run go test -race -covermode=atomic -coverprofile="$reports/coverage.out" ./...
    docker_access=()
    go_run go tool cover -func="$reports/coverage.out" > "$reports/coverage.txt"
    python3 scripts/check-go-coverage.py "$reports/coverage.txt" --minimum 85
    ;;
  audit)
    go_run go run "golang.org/x/vuln/cmd/govulncheck@$(setting GOVULNCHECK_VERSION)" ./...
    ;;
  *)
    go_run "$@"
    ;;
esac
