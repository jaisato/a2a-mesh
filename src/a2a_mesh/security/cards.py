"""Sign and verify A2A Agent Cards with ``a2a.utils.signing`` (JWS over the JCS form, ES256).

Signing puts ``kid`` (the RFC 7638 thumbprint of the public key) and ``jku`` (where the JWKS is
served) in the protected header. Verification never follows ``jku``: the caller hands in the keys
it already trusts, so a card can only point at keys the verifier pinned beforehand.
"""

from collections.abc import Callable, Mapping

from a2a.types import AgentCard
from a2a.utils.signing import (
    ProtectedHeader,
    create_agent_card_signer,
    create_signature_verifier,
)
from jwt import PyJWK
from jwt.exceptions import InvalidKeyError

from a2a_mesh.security.keys import ALGORITHM, private_key_from_pem, public_jwk

__all__ = ["card_verifier", "sign_card"]


def sign_card(card: AgentCard, key_pem: bytes, jku: str) -> AgentCard:
    """Append an ES256 signature to ``card`` (in place) and return it."""
    kid = public_jwk(private_key_from_pem(key_pem))["kid"]
    header: ProtectedHeader = {"alg": ALGORITHM, "kid": kid, "jku": jku, "typ": "JOSE"}
    return create_agent_card_signer(signing_key=key_pem, protected_header=header)(card)


def card_verifier(keys: Mapping[str, PyJWK]) -> Callable[[AgentCard], None]:
    """A verifier that accepts a card only if one signature checks against ``keys`` by ``kid``.

    It raises ``a2a.utils.signing.SignatureVerificationError`` (no signature, or none valid).
    """

    def key_for(kid: str | None, _jku: str | None) -> PyJWK:
        if kid is None or kid not in keys:
            # A PyJWTError subclass: the SDK skips this signature instead of crashing.
            raise InvalidKeyError("signature kid is not a trusted key")
        return keys[kid]

    return create_signature_verifier(key_for, [ALGORITHM])
