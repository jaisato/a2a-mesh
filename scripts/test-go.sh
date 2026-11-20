#!/usr/bin/env bash
# Runs the Go toolchain for services/ops-agent inside the digest-pinned golang image; there is no
# host Go. Usage: test-go.sh lint | test | audit | <command...> (default: test).
set -euo pipefail
cd "$(dirname "$0")/.."
setting() { sed -n "s/^$1=//p" docker/versions.env; }
image=$(setting GO_IMAGE)
[[ "$image" == *@sha256:* ]] || { echo 'GO_IMAGE must be pinned by digest in docker/versions.env' >&2; exit 1; }
mkdir -p .local/go/mod .local/go/build .local/go/path .local/go/reports

go_run() {
  docker run --rm --user "$(id -u):$(id -g)" \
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
    go_run go test -race -covermode=atomic -coverprofile="$reports/coverage.out" ./...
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
