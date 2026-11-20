import hashlib
import json
from pathlib import Path

import pytest
import rfc8785

from a2a_mesh.contracts import canonical_json, canonical_sha256

FIXTURES = Path(__file__).resolve().parents[2] / "contracts" / "fixtures"

# RFC 8785 section 3.2.4: UTF-8 bytes of the canonical form of the section 3.2.2 sample.
RFC_SAMPLE_CANONICAL_HEX = (
    "7b226c69746572616c73223a5b6e756c6c2c747275652c66616c73655d2c226e756d62657273223a5b33"
    "33333333333333332e333333333333332c31652b33302c342e352c302e3030322c31652d32375d2c2273"
    "7472696e67223a22e282ac245c75303030665c6e4127425c225c5c5c5c5c222f227d"
)


def test_the_rfc_sample_canonicalises_to_the_published_bytes() -> None:
    fixture = json.loads((FIXTURES / "hash" / "rfc8785-section-3-2-2.json").read_text("utf-8"))

    assert canonical_json(fixture["payload"]) == bytes.fromhex(RFC_SAMPLE_CANONICAL_HEX)


def test_the_hash_is_sha256_over_the_canonical_bytes() -> None:
    payload = {"b": 1, "a": "x"}

    assert canonical_json(payload) == b'{"a":"x","b":1}'
    # Independently computed with coreutils: printf '{"a":"x","b":1}' | sha256sum
    assert canonical_sha256(payload) == (
        "cdab067e9f3beb32d1252cfd63e492592fecbf591b0d08cadb24bb17f3864246"
    )
    assert canonical_sha256(payload) == hashlib.sha256(b'{"a":"x","b":1}').hexdigest()


@pytest.mark.parametrize("value", [2**53, -(2**53), float("nan"), float("inf")])
def test_values_json_numbers_cannot_carry_exactly_are_refused(value: float) -> None:
    with pytest.raises(rfc8785.CanonicalizationError):
        canonical_sha256({"n": value})
