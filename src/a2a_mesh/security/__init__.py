"""Signing and verification primitives.

Agent Card signatures (JWS over JCS, RFC 7515/8785), approval tokens that bind incident, action,
skill and the payload's SHA-256 with a single-use ``jti``, and validation of Keycloak service
tokens (audience per agent, scope per skill).
"""
