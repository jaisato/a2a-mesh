"""Regenerates the Agent Card signing interop vectors in contracts/fixtures/agent-card-signing/.

Runs in the project environment, where a2a-sdk is a dependency:

    uv run --frozen python scripts/gen-card-signing-vectors.py

Both vectors are {"card": <signed card as served>, "jwks": <public JWKS>}.

1. Creates the TEST-ONLY key (test-key.pem) and its JWKS when they are missing. The key signs
   these vectors and the Java tests' cards and nothing else; it is public by design.
2. Verifies java-signed-card.json (written by the Java test AgentCardInteropTest with
   -Dmesh.vectors.write=true) with the SDK verifier; exits 1 if it does not verify.
3. Re-signs that card, without its signatures, with the SDK signer into python-signed-card.json.
   ECDSA is randomised: a rerun writes a different, equally valid, signature.
"""

import json
import sys
from pathlib import Path
from typing import Any

from a2a.types import AgentCard
from a2a.utils.signing import SignatureVerificationError
from google.protobuf import json_format
from jwt import PyJWK

from a2a_mesh.security import (
    card_verifier,
    generate_private_key_pem,
    private_key_from_pem,
    public_jwk,
    sign_card,
)

VECTORS = Path(__file__).resolve().parent.parent / "contracts" / "fixtures" / "agent-card-signing"
KEY = VECTORS / "test-key.pem"
JWKS = VECTORS / "test-jwks.json"
JKU = "https://comms.test.invalid/.well-known/jwks.json"


def _ensure_key() -> None:
    if KEY.exists():
        return
    KEY.write_bytes(generate_private_key_pem())
    jwk = public_jwk(private_key_from_pem(KEY.read_bytes()))  # kid = RFC 7638 thumbprint
    JWKS.write_text(json.dumps({"keys": [jwk]}, indent=2) + "\n", encoding="utf-8")
    print(f"created the test-only key {KEY.name} and {JWKS.name}")


def _keys() -> dict[str, PyJWK]:
    return {key["kid"]: PyJWK(key) for key in json.loads(JWKS.read_text(encoding="utf-8"))["keys"]}


def _card(document: dict[str, Any]) -> AgentCard:
    return json_format.ParseDict(document, AgentCard())


def _java_card() -> AgentCard | None:
    java_path = VECTORS / "java-signed-card.json"
    if not java_path.exists():
        print("java-signed-card.json is missing: run the Java test with -Dmesh.vectors.write=true")
        return None
    card = _card(json.loads(java_path.read_text(encoding="utf-8"))["card"])
    try:
        card_verifier(_keys())(card)
    except SignatureVerificationError as error:
        print(f"java-signed-card.json does NOT verify with a2a-sdk: {error}")
        raise SystemExit(1) from error
    print("java-signed-card.json verifies with a2a-sdk")
    return card


def _sign(card: AgentCard) -> None:
    jwks = json.loads(JWKS.read_text(encoding="utf-8"))
    del card.signatures[:]
    vector = {
        "card": json_format.MessageToDict(sign_card(card, KEY.read_bytes(), JKU)),
        "jwks": jwks,
    }
    (VECTORS / "python-signed-card.json").write_text(
        json.dumps(vector, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    print("re-signed the card with a2a-sdk into python-signed-card.json")


def main() -> int:
    _ensure_key()
    card = _java_card()
    if card is not None:
        _sign(card)
    return 0


if __name__ == "__main__":
    sys.exit(main())
