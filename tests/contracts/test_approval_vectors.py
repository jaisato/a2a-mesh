"""The approval-token vector (contracts/fixtures/approval-signing/) is what the console will mint.

Go verifies it with its clock (services/ops-agent/internal/approval); here PyJWT reads it back with
the vector's JWKS and the claims bind the exact proposal of the vector.
"""

import json
from pathlib import Path

import jwt
from jwt import PyJWK

from a2a_mesh.contracts import canonical_sha256, validate

VECTOR = Path(__file__).resolve().parents[2] / "contracts/fixtures/approval-signing/vectors.json"


def test_the_vector_is_an_es256_approval_of_its_proposal() -> None:
    vector = json.loads(VECTOR.read_text(encoding="utf-8"))
    (jwk,) = vector["jwks"]["keys"]
    assert jwk["mesh_test_only"] is True
    header = jwt.get_unverified_header(vector["approval"])
    assert header["alg"] == "ES256"
    assert header["kid"] == jwk["kid"]
    claims = jwt.decode(
        vector["approval"],
        PyJWK({k: v for k, v in jwk.items() if k != "mesh_test_only"}).key,
        algorithms=["ES256"],
        audience="ops-agent",
        options={"verify_exp": False, "verify_iat": False},
    )
    validate("approval-claims.v1", claims)
    assert claims["exp"] - claims["iat"] == 900
    assert claims["iat"] < vector["now"] < claims["exp"]
    assert claims["act"]["skill"] == "open_ticket"
    assert claims["act"]["payload_sha256"] == vector["payload_sha256"]
    assert canonical_sha256(vector["proposal"]) == vector["payload_sha256"]
    validate("ticket-proposal.v1", vector["proposal"])
