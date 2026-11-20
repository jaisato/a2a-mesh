"""Regenerates the Agent Card signing interop vectors in contracts/fixtures/agent-card-signing/.

Runs with the A2A Python SDK, outside the project environment (the SDK is not a project
dependency of this PR, hence the dynamic imports):

    uvx --with 'a2a-sdk[signing]==1.3.0' --with cryptography==50.0.2 --with pyjwt==2.15.1 \
        python scripts/gen-card-signing-vectors.py

Both vectors are {"card": <signed card as served>, "jwks": <public JWKS>}.

1. Creates the TEST-ONLY key (test-key.pem) and its JWKS when they are missing. The key signs
   these vectors and the Java tests' cards and nothing else; it is public by design.
2. Verifies java-signed-card.json (written by the Java test AgentCardInteropTest with
   -Dmesh.vectors.write=true) with the SDK verifier; exits 1 if it does not verify.
3. Re-signs that card, without its signatures, with the SDK signer into python-signed-card.json.
   ECDSA is randomised: a rerun writes a different, equally valid, signature.
"""

import base64
import hashlib
import importlib
import json
import sys
from pathlib import Path
from typing import Any

VECTORS = Path(__file__).resolve().parent.parent / "contracts" / "fixtures" / "agent-card-signing"
KEY = VECTORS / "test-key.pem"
JWKS = VECTORS / "test-jwks.json"
JKU = "https://comms.test.invalid/.well-known/jwks.json"


def _module(name: str) -> Any:
    return importlib.import_module(name)


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _thumbprint(jwk: dict[str, str]) -> str:
    """RFC 7638 SHA-256 thumbprint of an EC public JWK."""
    members = {name: jwk[name] for name in ("crv", "kty", "x", "y")}
    canonical = json.dumps(members, separators=(",", ":"), sort_keys=True)
    return _b64url(hashlib.sha256(canonical.encode("ascii")).digest())


def _ensure_key() -> None:
    if KEY.exists():
        return
    ec = _module("cryptography.hazmat.primitives.asymmetric.ec")
    serialization = _module("cryptography.hazmat.primitives.serialization")
    algorithms = _module("jwt.algorithms")
    private_key = ec.generate_private_key(ec.SECP256R1())
    KEY.write_bytes(
        private_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    jwk = algorithms.ECAlgorithm.to_jwk(private_key.public_key(), as_dict=True)
    jwk.update(kid=_thumbprint(jwk), alg="ES256", use="sig")
    JWKS.write_text(json.dumps({"keys": [jwk]}, indent=2) + "\n", encoding="utf-8")
    print(f"created the test-only key {KEY.name} and {JWKS.name}")


def _key_provider(kid: str | None, jku: str | None) -> Any:
    jwk = _module("jwt").PyJWK
    for key in json.loads(JWKS.read_text(encoding="utf-8"))["keys"]:
        if key["kid"] == kid:
            return jwk(key)
    raise ValueError(f"unknown kid {kid} (jku {jku})")


def _card(document: dict[str, Any]) -> Any:
    json_format = _module("google.protobuf.json_format")
    return json_format.ParseDict(document, _module("a2a.types").AgentCard())


def _java_card() -> Any:
    java_path = VECTORS / "java-signed-card.json"
    if not java_path.exists():
        print("java-signed-card.json is missing: run the Java test with -Dmesh.vectors.write=true")
        return None
    signing = _module("a2a.utils.signing")
    card = _card(json.loads(java_path.read_text(encoding="utf-8"))["card"])
    try:
        signing.create_signature_verifier(_key_provider, ["ES256"])(card)
    except signing.SignatureVerificationError as error:
        print(f"java-signed-card.json does NOT verify with a2a-sdk: {error}")
        raise SystemExit(1) from error
    print("java-signed-card.json verifies with a2a-sdk")
    return card


def _sign(card: Any) -> None:
    signing = _module("a2a.utils.signing")
    json_format = _module("google.protobuf.json_format")
    jwks = json.loads(JWKS.read_text(encoding="utf-8"))
    del card.signatures[:]
    signer = signing.create_agent_card_signer(
        signing_key=KEY.read_bytes(),
        protected_header={"alg": "ES256", "typ": "JOSE", "kid": jwks["keys"][0]["kid"], "jku": JKU},
    )
    vector = {"card": json_format.MessageToDict(signer(card)), "jwks": jwks}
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
