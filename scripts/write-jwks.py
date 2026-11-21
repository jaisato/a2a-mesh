#!/usr/bin/env python3
"""Write the public JWKS of an EC P-256 private key: the pinned approver key set of ops-agent.

    uv run --frozen python scripts/write-jwks.py --key .local/keys/approver-test.pem \
        --out .local/keys/approver-test.jwks.json --test-only

``make keys`` runs it for the test approver key, whose JWKS ops-agent reads from
``MESH_APPROVAL_JWKS_FILE`` in local stacks (PR 7 brings the console's key). Only the public key is
written, with ``kid`` = its RFC 7638 thumbprint, 0600 like the keys next to it. ``--test-only``
adds ``"mesh_test_only": true`` to the key: ops-agent then refuses the file unless ``MESH_ENV`` is
``local`` or ``test``.
"""

import argparse
import json
import os
import sys
from pathlib import Path

from a2a_mesh.security import SigningKeyError, load_private_key, public_jwk


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Write the public JWKS of a P-256 key.")
    parser.add_argument("--key", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--test-only", action="store_true", help="mark the key as a test key")
    args = parser.parse_args(argv)
    try:
        jwk: dict[str, object] = dict(public_jwk(load_private_key(args.key)))
    except (OSError, SigningKeyError) as error:
        print(f"cannot read {args.key.name}: {error}", file=sys.stderr)
        return 1
    if args.test_only:
        jwk["mesh_test_only"] = True
    args.out.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(args.out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(json.dumps({"keys": [jwk]}, indent=2, sort_keys=True) + "\n")
    args.out.chmod(0o600)
    print(f"jwks: kid {jwk['kid']} in {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
