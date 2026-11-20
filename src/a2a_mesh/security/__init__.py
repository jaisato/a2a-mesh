"""Signing and verification primitives.

Agent Card signatures (JWS over JCS, RFC 7515/8785) with ES256 keys whose ``kid`` is the RFC 7638
thumbprint; the ``MESH_ENV`` guard that keeps test doubles out of production; later, approval
tokens that bind incident, action, skill and the payload's SHA-256 with a single-use ``jti``
(PR 7), and validation of Keycloak service tokens (PR 9).
"""

from a2a_mesh.security.cards import card_verifier, sign_card
from a2a_mesh.security.environment import (
    MESH_ENV,
    TEST_ENVIRONMENTS,
    ProductionGuardError,
    mesh_env,
    require_test_env,
)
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
    "MESH_ENV",
    "TEST_ENVIRONMENTS",
    "ProductionGuardError",
    "SigningKeyError",
    "card_verifier",
    "generate_private_key_pem",
    "jwk_thumbprint",
    "load_private_key",
    "mesh_env",
    "private_key_from_pem",
    "public_jwk",
    "require_test_env",
    "sign_card",
]
