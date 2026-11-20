#!/usr/bin/env python3
"""Write the registry trust file: the RFC 7638 thumbprint (``kid``) pinned for each agent key.

    uv run --frozen python scripts/write-trust-file.py --out .local/keys/trust.json \
        --key comms-agent=.local/keys/comms-agent.pem --key diagnosis-agent=...

Each ``--key`` takes an EC P-256 PEM, private or public. The output is what ``MESH_TRUST_FILE``
points at: ``{"agent": ["kid"]}``, written 0600 like the keys. ``make keys`` calls it after
generating the keys, so pinning is explicit and local (no trust on first use). Nothing secret is
printed or written.
"""

import argparse
import json
import os
import sys
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from a2a_mesh.security import SigningKeyError, private_key_from_pem, public_jwk


def kid_of(path: Path) -> str:
    data = path.read_bytes()
    try:
        return public_jwk(private_key_from_pem(data))["kid"]
    except SigningKeyError:
        pass
    try:
        public = serialization.load_pem_public_key(data)
    except ValueError as error:
        raise SigningKeyError(f"{path.name} is not a PEM key") from error
    if not isinstance(public, ec.EllipticCurvePublicKey) or not isinstance(
        public.curve, ec.SECP256R1
    ):
        raise SigningKeyError(f"{path.name} is not an EC P-256 key")
    return public_jwk(public)["kid"]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Pin agent keys for the A2A registry.")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--key", action="append", required=True, metavar="AGENT=PEM")
    args = parser.parse_args(argv)
    trust: dict[str, list[str]] = {}
    for item in args.key:
        agent, separator, path = item.partition("=")
        if not separator or not agent or not path:
            parser.error(f"--key expects AGENT=PEM, got {item!r}")
        try:
            kid = kid_of(Path(path))
        except (OSError, SigningKeyError) as error:
            print(f"cannot pin {agent}: {error}", file=sys.stderr)
            return 1
        trust.setdefault(agent, [])
        if kid not in trust[agent]:
            trust[agent].append(kid)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    # 0600 like the keys it sits next to; chmod too, since an existing file keeps its old mode.
    fd = os.open(args.out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(trust, indent=2, sort_keys=True) + "\n")
    args.out.chmod(0o600)
    print(f"trust file: {len(trust)} agents pinned in {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
