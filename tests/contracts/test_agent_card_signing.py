"""Interop: Agent Cards signed by another language verify with ``a2a.utils.signing`` here.

PR 4 commits vectors produced by the Java comms agent's own JCS + JWS signer under
``contracts/fixtures/agent-card-signing/``: ``{"card": <card JSON as served>, "jwks": {"keys":
[...]}}``. Each must verify against a JWKS key whose ``kid`` is its RFC 7638 thumbprint, the same
rule the registry applies, and fail once the card is altered.
"""

import json
from pathlib import Path
from typing import Any

import pytest
from a2a.client.card_resolver import parse_agent_card
from a2a.utils.signing import SignatureVerificationError
from jwt import PyJWK

from a2a_mesh.security import ALGORITHM, card_verifier, jwk_thumbprint
from tests.support.cards import TestKey, build_card, card_bytes

VECTORS = Path(__file__).resolve().parents[2] / "contracts" / "fixtures" / "agent-card-signing"
FOUND = sorted(VECTORS.glob("*-signed-card.json"))


def _verify(vector: dict[str, Any]) -> None:
    keys = {
        jwk["kid"]: PyJWK(jwk, algorithm=ALGORITHM)
        for jwk in vector["jwks"]["keys"]
        if jwk.get("kid") == jwk_thumbprint(jwk)
    }
    assert keys, "the vector's JWKS has no key whose kid is its RFC 7638 thumbprint"
    card_verifier(keys)(parse_agent_card(json.loads(json.dumps(vector["card"]))))


def _tampered(vector: dict[str, Any]) -> dict[str, Any]:
    card = json.loads(json.dumps(vector["card"]))
    card["description"] = card.get("description", "") + " (altered)"
    return {**vector, "card": card}


def test_a_python_signed_vector_round_trips_in_the_expected_format(tmp_path: Path) -> None:
    key = TestKey()
    card = key.sign(build_card("comms-agent", "http://comms-agent:8080/", ["draft_notice"]))
    vector = {"card": json.loads(card_bytes(card)), "jwks": {"keys": [key.jwk]}}
    (tmp_path / "python.json").write_text(json.dumps(vector), encoding="utf-8")
    _verify(json.loads((tmp_path / "python.json").read_text(encoding="utf-8")))
    with pytest.raises(SignatureVerificationError):
        _verify(_tampered(vector))


@pytest.mark.skipif(not FOUND, reason="the Java signing vector arrives with PR 4 (comms-agent)")
@pytest.mark.parametrize("path", FOUND, ids=lambda path: path.name)
def test_java_signed_cards_verify_and_detect_tampering(path: Path) -> None:
    vector = json.loads(path.read_text(encoding="utf-8"))
    _verify(vector)
    with pytest.raises(SignatureVerificationError):
        _verify(_tampered(vector))
