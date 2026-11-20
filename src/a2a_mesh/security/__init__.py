"""Signing and verification primitives.

Agent Card signatures (JWS over JCS, RFC 7515/8785) with ES256 keys whose ``kid`` is the RFC 7638
thumbprint; later, approval tokens that bind incident, action, skill and the payload's SHA-256 with
a single-use ``jti`` (PR 7), and validation of Keycloak service tokens (PR 9).
"""

from a2a_mesh.security.cards import card_verifier, sign_card
from a2a_mesh.security.keys import (
    ALGORITHM,
    SigningKeyError,
    generate_private_key_pem,
    jwk_thumbprint,
    load_private_key,
    private_key_from_pem,
    public_jwk,
)

__all__ = [
    "ALGORITHM",
    "SigningKeyError",
    "card_verifier",
    "generate_private_key_pem",
    "jwk_thumbprint",
    "load_private_key",
    "private_key_from_pem",
    "public_jwk",
    "sign_card",
]
