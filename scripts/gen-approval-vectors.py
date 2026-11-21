"""Regenerates the approval-token interop vector in contracts/fixtures/approval-signing/.

Runs in the project environment (PyJWT and cryptography are dependencies):

    uv run --frozen python scripts/gen-approval-vectors.py

1. Creates the TEST-ONLY approver key (test-approver-key.pem) when it is missing. It signs this
   vector and nothing else; it is public by design and its JWK carries ``mesh_test_only``, so
   ops-agent refuses it outside MESH_ENV=local|test.
2. Mints with PyJWT, as the console of PR 7 will, an approval (approval-claims.v1, ES256) for the
   ticket-proposal.v1 fixture r2n-infrastructure-p2, bound to the JCS SHA-256 of its bytes, issued a
   minute before ``now`` for 15 minutes. Go verifies it with that clock and rejects tampered copies
   (services/ops-agent/internal/approval). ECDSA is randomised: a rerun writes a different, equally
   valid, signature.
"""

import json
import sys
from pathlib import Path

import jwt

from a2a_mesh.contracts import canonical_sha256, loads_exact, validate
from a2a_mesh.security import generate_private_key_pem, private_key_from_pem, public_jwk

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "contracts/fixtures/approval-signing"
PROPOSAL = ROOT / "contracts/fixtures/ticket-proposal.v1/valid/r2n-infrastructure-p2.json"
NOW = 1795158600  # 2026-11-19T08:30:00Z, inside the bounds of approval-claims.v1


def main() -> int:
    key_path = OUT / "test-approver-key.pem"
    if not key_path.exists():
        OUT.mkdir(parents=True, exist_ok=True)
        key_path.write_bytes(generate_private_key_pem())
    key = private_key_from_pem(key_path.read_bytes())
    jwk = {**public_jwk(key), "mesh_test_only": True}
    proposal = loads_exact(PROPOSAL.read_bytes())
    payload_sha256 = canonical_sha256(proposal)
    claims = {
        "iss": "https://mesh.jasato.com/console",
        "sub": "approver-test",
        "aud": ["ops-agent"],
        "iat": NOW - 60,
        "exp": NOW + 840,
        "jti": "0b6f1847-389a-4fe0-bb49-0774600d1a09",
        "roles": ["incident-approver"],
        "act": {
            "incident_id": proposal["incident_id"],
            "action_id": proposal["action_id"],
            "skill": "open_ticket",
            "payload_sha256": payload_sha256,
        },
    }
    validate("approval-claims.v1", claims)
    vector = {
        "_comment": "TEST-ONLY approver key and token: PR 8 interop vector, never a real approval.",
        "now": NOW,
        "proposal": proposal,
        "payload_sha256": payload_sha256,
        "jwks": {"keys": [jwk]},
        "approval": jwt.encode(claims, key, algorithm="ES256", headers={"kid": jwk["kid"]}),
    }
    (OUT / "vectors.json").write_text(
        json.dumps(vector, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    print(f"approval vector written with kid {jwk['kid']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
