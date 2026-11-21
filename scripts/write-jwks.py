#!/usr/bin/env python3
"""Write the public JWKS of one or more EC P-256 private keys (pinned approver key set).

    uv run --frozen python scripts/write-jwks.py --key .local/keys/console-approver.pem \
        --out .local/keys/console-approver.jwks.json

    uv run --frozen python scripts/write-jwks.py --key .local/keys/console-approver.pem \
        --test-key .local/keys/approver-test.pem --out .local/keys/approver-local.jwks.json

``make keys`` writes two pinned JWKS files from the local P-256 keys:
- ``console-approver.jwks.json`` (production and ``compose.yaml``): only the console key, with no
  ``mesh_test_only`` marker.
- ``approver-local.jwks.json`` (``compose.local.yaml``): both the console key and the test
  approver key marked ``"mesh_test_only": true`` so ``make check`` and ``make check-console`` both
  work locally while production rejects any JWKS containing a test-marked key.

Only public keys are written, each with ``kid`` = its RFC 7638 thumbprint, mode 0600.
``--test-only`` stays supported to mark every ``--key`` argument as test-only.
"""

import argparse
import json
import os
import sys
from pathlib import Path

from a2a_mesh.security import SigningKeyError, load_private_key, public_jwk


def _load_entries(paths: list[Path], *, test_only: bool) -> list[dict[str, object]]:
    entries: list[dict[str, object]] = []
    for path in paths:
        jwk: dict[str, object] = dict(public_jwk(load_private_key(path)))
        if test_only:
            jwk["mesh_test_only"] = True
        entries.append(jwk)
    return entries


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Write the public JWKS of P-256 keys.")
    parser.add_argument(
        "--key",
        type=Path,
        action="append",
        default=[],
        help="P-256 private key PEM to include (repeatable)",
    )
    parser.add_argument(
        "--test-key",
        type=Path,
        action="append",
        default=[],
        help="P-256 private key PEM to include marked mesh_test_only (repeatable)",
    )
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument(
        "--test-only",
        action="store_true",
        help="mark every --key entry as a test key (mesh_test_only: true)",
    )
    args = parser.parse_args(argv)
    if not args.key and not args.test_key:
        print("at least one --key or --test-key is required", file=sys.stderr)
        return 1
    try:
        jwks = [
            *_load_entries(args.key, test_only=args.test_only),
            *_load_entries(args.test_key, test_only=True),
        ]
    except (OSError, SigningKeyError) as error:
        print(f"cannot read key: {error}", file=sys.stderr)
        return 1
    seen: set[str] = set()
    for jwk in jwks:
        kid = str(jwk["kid"])
        if kid in seen:
            print(f"duplicate key kid {kid}", file=sys.stderr)
            return 1
        seen.add(kid)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(args.out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(json.dumps({"keys": jwks}, indent=2, sort_keys=True) + "\n")
    args.out.chmod(0o600)
    kids = ", ".join(str(jwk["kid"]) for jwk in jwks)
    print(f"jwks: kid {kids} in {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
