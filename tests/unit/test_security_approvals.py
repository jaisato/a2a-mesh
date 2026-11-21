"""The approval verifier's own edges: the pinned JWKS rules and strict base64url (the shared matrix
in tests/contracts/test_approval_vectors.py covers every reason code)."""

import base64
import json
from typing import Any

import pytest

from a2a_mesh.security import generate_private_key_pem, private_key_from_pem, public_jwk
from a2a_mesh.security.approvals import (
    ApprovalRejected,
    Binding,
    JwksError,
    is_test_only,
    parse_jwks,
    verify_approval,
)

JWK = public_jwk(private_key_from_pem(generate_private_key_pem()))
BINDING = Binding("open_ticket", "act-x", "inc-1", "0" * 64)


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def test_a_valid_jwks_pins_its_keys_by_thumbprint() -> None:
    keys = parse_jwks({"keys": [JWK]})
    assert list(keys) == [JWK["kid"]]
    assert not is_test_only({"keys": [JWK]})
    assert is_test_only({"keys": [{**JWK, "mesh_test_only": True}]})
    assert not is_test_only([JWK])


@pytest.mark.parametrize(
    ("document", "message"),
    [
        ([JWK], "not a JWKS"),
        ({"keys": JWK}, "not a JWKS"),
        ({"keys": []}, "no keys"),
        ({"keys": ["key"]}, "not an ES256"),
        ({"keys": [{**JWK, "kty": "RSA"}]}, "not an ES256"),
        ({"keys": [{**JWK, "alg": "ES384"}]}, "not an ES256"),
        ({"keys": [{**JWK, "use": "enc"}]}, "not an ES256"),
        ({"keys": [{**JWK, "x": 5}]}, "malformed coordinates"),
        ({"keys": [{**JWK, "x": "*"}]}, "malformed coordinates"),
        ({"keys": [{**JWK, "x": "A"}]}, "malformed coordinates"),
        ({"keys": [{**JWK, "x": _b64(b"\x01" * 31)}]}, "malformed coordinates"),
        ({"keys": [{**JWK, "y": _b64(b"\x01" * 32)}]}, "not on P-256"),
        ({"keys": [{**JWK, "kid": "another"}]}, "thumbprint"),
        ({"keys": [JWK, JWK]}, "repeats a kid"),
    ],
)
def test_a_jwks_off_the_rules_is_refused(document: Any, message: str) -> None:
    with pytest.raises(JwksError, match=message):
        parse_jwks(document)


def _token(header: object, signature: bytes = b"\x00" * 64) -> str:
    return f"{_b64(json.dumps(header).encode())}.{_b64(b'{}')}.{_b64(signature)}"


@pytest.mark.parametrize(
    "token",
    [
        "a*b.c.d",  # outside the alphabet
        "abcde.e30." + "A" * 86,  # a length no base64 has
        "eB.e30." + "A" * 86,  # non-zero padding bits ("eA" is canonical)
        _token(["ES256"]),  # header not an object
        _token({"alg": 256, "kid": JWK["kid"]}),  # a field Go decodes as a string
        _token({"alg": "ES256", "kid": ["k"]}),
        _token({"alg": "ES256", "kid": JWK["kid"]}, b"\x00" * 63),
        f"{_b64(b'\xff')}.{_b64(b'{}')}.{_b64(b'\x00' * 64)}",  # header not UTF-8
    ],
)
def test_malformed_tokens_are_refused_before_any_key_is_used(token: str) -> None:
    with pytest.raises(ApprovalRejected) as rejected:
        verify_approval(token, BINDING, keys=parse_jwks({"keys": [JWK]}), audience="ops", now=0)
    assert rejected.value.code == "approval_malformed"
    assert str(rejected.value) == "approval_malformed"
