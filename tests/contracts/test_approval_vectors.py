"""The approval-token vector (contracts/fixtures/approval-signing/) is what the console will mint.

Go verifies it with its clock (services/ops-agent/internal/approval); here PyJWT reads it back with
the vector's JWKS and the claims bind the exact proposal of the vector.
"""

import json
from pathlib import Path
from typing import Any

import jwt
import pytest
from jwt import PyJWK

from a2a_mesh.contracts import canonical_sha256, validate
from a2a_mesh.security.approvals import (
    REASONS,
    ApprovalRejected,
    Binding,
    is_test_only,
    parse_jwks,
    verify_approval,
)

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


MATRIX = VECTOR.parent / "matrix.json"
_MATRIX = json.loads(MATRIX.read_text(encoding="utf-8"))


@pytest.mark.parametrize("case", _MATRIX["cases"], ids=lambda case: case["name"])
def test_the_python_verifier_agrees_with_the_shared_matrix(case: dict[str, Any]) -> None:
    """Go (internal/approval) and Java (comms approval) assert the same result for each case."""
    keys = parse_jwks(_MATRIX["jwks"])
    binding = Binding(
        case["skill"],
        case["action_id"],
        case["incident_id"],
        canonical_sha256(_MATRIX["payloads"][case["payload"]]),
    )

    def verify() -> dict[str, Any]:
        return verify_approval(
            case["token"], binding, keys=keys, audience=case["audience"], now=case["now"]
        )

    if case["want"] == "ok":
        assert verify()["act"]["payload_sha256"] == binding.payload_sha256
    else:
        with pytest.raises(ApprovalRejected) as rejected:
            verify()
        assert rejected.value.code == case["want"]
        assert (rejected.value.claims is not None) == case["lookup"]


def test_the_matrix_covers_every_reason_code_and_both_side_effects() -> None:
    wanted = {case["want"] for case in _MATRIX["cases"]}
    assert wanted == {"ok", *REASONS}
    assert {case["skill"] for case in _MATRIX["cases"]} == {"open_ticket", "publish_notice"}
    assert is_test_only(_MATRIX["jwks"])


def test_the_pr_8_vector_verifies_with_the_python_verifier() -> None:
    vector = json.loads(VECTOR.read_text(encoding="utf-8"))
    proposal = vector["proposal"]
    binding = Binding(
        "open_ticket", proposal["action_id"], proposal["incident_id"], vector["payload_sha256"]
    )
    keys = parse_jwks(vector["jwks"])
    claims = verify_approval(
        vector["approval"], binding, keys=keys, audience="ops-agent", now=vector["now"]
    )
    assert claims["jti"] == "0b6f1847-389a-4fe0-bb49-0774600d1a09"


def test_the_go_minted_publish_notice_approval_verifies_in_python() -> None:
    """services/ops-agent/internal/approval mints it with the same test approver key."""
    vector = json.loads((VECTOR.parent / "go-approval.json").read_text(encoding="utf-8"))
    notice = vector["notice"]
    assert canonical_sha256(notice) == vector["payload_sha256"]
    binding = Binding(
        "publish_notice",
        f"{notice['action_id']}-{notice['language']}",
        notice["incident_id"],
        vector["payload_sha256"],
    )
    claims = verify_approval(
        vector["approval"],
        binding,
        keys=parse_jwks(_MATRIX["jwks"]),
        audience="comms-agent",
        now=vector["now"],
    )
    assert claims["aud"] == ["comms-agent"]
