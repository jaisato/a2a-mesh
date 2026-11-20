from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa

from a2a_mesh.security import (
    SigningKeyError,
    generate_private_key_pem,
    jwk_thumbprint,
    load_private_key,
    private_key_from_pem,
    public_jwk,
)


def test_public_jwk_kid_is_its_rfc7638_thumbprint(tmp_path: Path) -> None:
    path = tmp_path / "agent.pem"
    path.write_bytes(generate_private_key_pem())
    jwk = public_jwk(load_private_key(path))
    assert set(jwk) == {"kty", "crv", "x", "y", "kid", "alg", "use"}
    assert (jwk["kty"], jwk["crv"], jwk["alg"]) == ("EC", "P-256", "ES256")
    assert jwk["kid"] == jwk_thumbprint(jwk)
    assert len(jwk["kid"]) == 43


def test_thumbprint_ignores_optional_members_and_order() -> None:
    jwk = public_jwk(private_key_from_pem(generate_private_key_pem()))
    reordered = {"y": jwk["y"], "x": jwk["x"], "kty": "EC", "crv": "P-256"}
    assert jwk_thumbprint(reordered) == jwk["kid"]
    assert jwk_thumbprint({**reordered, "x": jwk["y"]}) != jwk["kid"]


def test_public_key_gives_the_same_jwk_as_its_private_key() -> None:
    key = private_key_from_pem(generate_private_key_pem())
    assert public_jwk(key.public_key()) == public_jwk(key)


def _pem(key: ec.EllipticCurvePrivateKey | rsa.RSAPrivateKey) -> bytes:
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )


@pytest.mark.parametrize(
    "data",
    [
        b"not a key",
        _pem(rsa.generate_private_key(public_exponent=65537, key_size=2048)),
        _pem(ec.generate_private_key(ec.SECP384R1())),
    ],
    ids=["garbage", "rsa", "p384"],
)
def test_only_p256_private_keys_are_accepted(data: bytes) -> None:
    with pytest.raises(SigningKeyError):
        private_key_from_pem(data)


def test_missing_key_file_is_reported_without_its_path(tmp_path: Path) -> None:
    with pytest.raises(SigningKeyError, match=r"cannot read signing key absent\.pem"):
        load_private_key(tmp_path / "absent.pem")
