"""Signing, verification, OAuth2 client/verifier and Temporal encryption primitives.

Agent Card signatures (JWS over JCS, RFC 7515/8785) with ES256 keys whose ``kid`` is the RFC 7638
thumbprint; the ``MESH_ENV`` guard that keeps test doubles out of production; approval tokens that
bind incident, action, skill and the payload's SHA-256 with a single-use ``jti``; Keycloak OAuth2
client credentials and RS256 bearer verification; and AES-256-GCM Temporal ``PayloadCodec``.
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
from a2a_mesh.security.oauth2 import (
    ALLOWED_ASYMMETRIC_ALGS,
    AuthenticatedCaller,
    BearerAuthError,
    BearerTokenVerifier,
    ClientCredentialsTokenSource,
    OAuth2TokenError,
    require_any_scope,
)
from a2a_mesh.security.temporal_codec import (
    CODEC_KEY_ENV,
    CODEC_KEY_ID_ENV,
    CODEC_LEGACY_KEYS_ENV,
    AesGcmPayloadCodec,
    codec_from_env,
    parse_codec_key,
)

__all__ = [
    "ALGORITHM",
    "ALLOWED_ASYMMETRIC_ALGS",
    "CODEC_KEY_ENV",
    "CODEC_KEY_ID_ENV",
    "CODEC_LEGACY_KEYS_ENV",
    "MESH_ENV",
    "TEST_ENVIRONMENTS",
    "AesGcmPayloadCodec",
    "AuthenticatedCaller",
    "BearerAuthError",
    "BearerTokenVerifier",
    "ClientCredentialsTokenSource",
    "OAuth2TokenError",
    "ProductionGuardError",
    "SigningKeyError",
    "card_verifier",
    "codec_from_env",
    "generate_private_key_pem",
    "jwk_thumbprint",
    "load_private_key",
    "mesh_env",
    "parse_codec_key",
    "private_key_from_pem",
    "public_jwk",
    "require_any_scope",
    "require_test_env",
    "sign_card",
]
