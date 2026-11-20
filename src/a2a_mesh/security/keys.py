"""ES256 keys for Agent Card signatures: loading, public JWKs and RFC 7638 thumbprints.

Every agent signs its card with its own P-256 key (``make keys``, outside git) and publishes the
public half as a JWKS. The ``kid`` is the key's RFC 7638 thumbprint, so pinning a ``kid`` pins the
key material itself: a JWKS cannot swap in another key under a pinned ``kid`` without the
thumbprint check noticing.
"""

import base64
import hashlib
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Final

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

__all__ = [
    "ALGORITHM",
    "SigningKeyError",
    "generate_private_key_pem",
    "jwk_thumbprint",
    "load_private_key",
    "private_key_from_pem",
    "public_jwk",
]

ALGORITHM: Final = "ES256"
_COORDINATE_BYTES: Final = 32


class SigningKeyError(ValueError):
    """A signing key is missing, unreadable or not a P-256 private key."""


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def private_key_from_pem(data: bytes) -> ec.EllipticCurvePrivateKey:
    try:
        key = serialization.load_pem_private_key(data, password=None)
    except (ValueError, TypeError) as error:
        raise SigningKeyError("signing key is not an unencrypted PEM private key") from error
    if not isinstance(key, ec.EllipticCurvePrivateKey) or not isinstance(key.curve, ec.SECP256R1):
        raise SigningKeyError("signing key must be an EC P-256 key (ES256)")
    return key


def load_private_key(path: Path) -> ec.EllipticCurvePrivateKey:
    try:
        data = path.read_bytes()
    except OSError as error:
        raise SigningKeyError(f"cannot read signing key {path.name}") from error
    return private_key_from_pem(data)


def generate_private_key_pem() -> bytes:
    """A fresh P-256 private key as unencrypted PKCS#8 PEM (tests and local key generation)."""
    return ec.generate_private_key(ec.SECP256R1()).private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )


def jwk_thumbprint(jwk: Mapping[str, Any]) -> str:
    """RFC 7638 SHA-256 thumbprint of an EC public JWK (only its required members count)."""
    required = {name: jwk[name] for name in ("crv", "kty", "x", "y")}
    members = json.dumps(required, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return _b64url(hashlib.sha256(members).digest())


def public_jwk(key: ec.EllipticCurvePrivateKey | ec.EllipticCurvePublicKey) -> dict[str, str]:
    """The public JWK of ``key`` with ``kid`` set to its thumbprint."""
    public = key.public_key() if isinstance(key, ec.EllipticCurvePrivateKey) else key
    numbers = public.public_numbers()
    jwk = {
        "kty": "EC",
        "crv": "P-256",
        "x": _b64url(numbers.x.to_bytes(_COORDINATE_BYTES, "big")),
        "y": _b64url(numbers.y.to_bytes(_COORDINATE_BYTES, "big")),
    }
    return {**jwk, "kid": jwk_thumbprint(jwk), "alg": ALGORITHM, "use": "sig"}
