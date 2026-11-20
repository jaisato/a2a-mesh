#!/usr/bin/env bash
# Lints .github/workflows with the digest-pinned actionlint image (which bundles shellcheck for
# `run:` blocks). The repository is mounted read-only.
set -euo pipefail
cd "$(dirname "$0")/.."
image=$(sed -n 's/^ACTIONLINT_IMAGE=//p' docker/versions.env)
[[ "$image" == *@sha256:* ]] || { echo 'ACTIONLINT_IMAGE must be pinned by digest in docker/versions.env' >&2; exit 1; }
docker run --rm --user "$(id -u):$(id -g)" -v "$PWD:/repo:ro" -w /repo "$image" -color
