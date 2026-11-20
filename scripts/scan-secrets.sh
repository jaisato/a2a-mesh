#!/usr/bin/env bash
# Scans every commit on every ref for secrets with the digest-pinned gitleaks image, redacting
# findings. The repository is mounted read-only; in a git worktree, `.git` is a file pointing to
# the main repository, so its common git directory is mounted read-only at the same path too.
set -euo pipefail
cd "$(dirname "$0")/.."
image=$(sed -n 's/^GITLEAKS_IMAGE=//p' docker/versions.env)
[[ "$image" == *@sha256:* ]] || { echo 'GITLEAKS_IMAGE must be pinned by digest in docker/versions.env' >&2; exit 1; }
mounts=(-v "$PWD:$PWD:ro")
common=$(git rev-parse --path-format=absolute --git-common-dir)
[[ "$common" == "$PWD/.git" ]] || mounts+=(-v "$common:$common:ro")
docker run --rm --user "$(id -u):$(id -g)" -e HOME=/tmp "${mounts[@]}" -w "$PWD" \
  "$image" git --redact --verbose --no-banner --log-opts=--all "$PWD"
