#!/usr/bin/env bash
# Scans the full history of HEAD for secrets with the digest-pinned gitleaks image, redacting
# findings. Scanning HEAD (not every local ref) keeps local `make ci` identical to GitHub CI and
# never reads other sessions' branches or stashes. A shallow clone is refused: it would pass while
# checking almost nothing (CI must check out with fetch-depth: 0). The repository is mounted
# read-only; in a git worktree, `.git` is a file pointing to the main repository, so its common git
# directory is mounted read-only at the same path too.
set -euo pipefail
cd "$(dirname "$0")/.."
image=$(sed -n 's/^GITLEAKS_IMAGE=//p' docker/versions.env)
[[ "$image" == *@sha256:* ]] || { echo 'GITLEAKS_IMAGE must be pinned by digest in docker/versions.env' >&2; exit 1; }
if [[ $(git rev-parse --is-shallow-repository) != false ]]; then
  echo 'refusing to scan a shallow clone: fetch the full history (actions/checkout fetch-depth: 0)' >&2
  exit 1
fi
mounts=(-v "$PWD:$PWD:ro")
common=$(git rev-parse --path-format=absolute --git-common-dir)
[[ "$common" == "$PWD/.git" ]] || mounts+=(-v "$common:$common:ro")
docker run --rm --user "$(id -u):$(id -g)" -e HOME=/tmp "${mounts[@]}" -w "$PWD" \
  "$image" git --redact --verbose --no-banner --log-opts=HEAD "$PWD"
