import hashlib
import json
from pathlib import Path

import pytest
import rfc8785

from a2a_mesh.contracts import (
    MAX_SAFE_INTEGER,
    CanonicalizationError,
    canonical_json,
    canonical_sha256,
    loads_exact,
)

FIXTURES = Path(__file__).resolve().parents[2] / "contracts" / "fixtures"

# RFC 8785 section 3.2.4: UTF-8 bytes of the canonical form of the section 3.2.2 sample.
RFC_SAMPLE_CANONICAL_HEX = (
    "7b226c69746572616c73223a5b6e756c6c2c747275652c66616c73655d2c226e756d62657273223a5b33"
    "33333333333333332e333333333333332c31652b33302c342e352c302e3030322c31652d32375d2c2273"
    "7472696e67223a22e282ac245c75303030665c6e4127425c225c5c5c5c5c222f227d"
)


def test_the_jcs_library_produces_the_rfc_published_bytes() -> None:
    # The cross-language fixture keeps the sample's strings but only numbers we hash exactly; put
    # back the RFC's own numbers to check the library itself against section 3.2.4.
    fixture = json.loads(
        (FIXTURES / "hash" / "rfc8785-sample-in-safe-range.json").read_text("utf-8")
    )
    sample = fixture["payload"] | {"numbers": [333333333.33333329, 1e30, 4.50, 2e-3, 1e-27]}

    assert rfc8785.dumps(sample) == bytes.fromhex(RFC_SAMPLE_CANONICAL_HEX)


def test_the_hash_is_sha256_over_the_canonical_bytes() -> None:
    payload = {"b": 1, "a": "x"}

    assert canonical_json(payload) == b'{"a":"x","b":1}'
    # Independently computed with coreutils: printf '{"a":"x","b":1}' | sha256sum
    assert canonical_sha256(payload) == (
        "cdab067e9f3beb32d1252cfd63e492592fecbf591b0d08cadb24bb17f3864246"
    )
    assert canonical_sha256(payload) == hashlib.sha256(b'{"a":"x","b":1}').hexdigest()


@pytest.mark.parametrize(
    "value", [2**53, -(2**53), 1e21, -9007199254740992.0, float("nan"), float("inf")]
)
def test_numbers_beyond_the_exact_range_are_refused(value: float) -> None:
    with pytest.raises(CanonicalizationError):
        canonical_sha256({"n": [value]})


def test_the_safe_range_bounds_are_accepted() -> None:
    payload = {"max": MAX_SAFE_INTEGER, "min": -MAX_SAFE_INTEGER, "float": 9007199254740991.0}

    assert canonical_json(payload) == (
        b'{"float":9007199254740991,"max":9007199254740991,"min":-9007199254740991}'
    )


def test_objects_built_in_code_get_the_same_refusals() -> None:
    deep: list[object] = []
    for _ in range(5000):
        deep = [deep]

    for payload in ({"title": chr(0xD800)}, {chr(0xDC00): "x"}, deep):
        with pytest.raises(CanonicalizationError):
            canonical_sha256(payload)
    with pytest.raises(CanonicalizationError):
        loads_exact('["' + chr(0xD800) + '"]')


def test_loads_exact_keeps_ordinary_json_values() -> None:
    assert loads_exact('{"a": [1, -0, 0.1, 4.50, 1e-7, null, true, "x"]}') == {
        "a": [1, 0, 0.1, 4.5, 1e-7, None, True, "x"]
    }


@pytest.mark.parametrize(
    "text",
    [
        '{"a": 1, "a": 2}',
        '{"n": NaN}',
        '{"n": -Infinity}',
        '{"n": 9007199254740992}',
        '{"n": 12345678901234567890123}',
        '{"n": 0.10000000000000001}',
        '{"n": 1e-400}',
        '{"n": 1e400}',
        '{"n": 9007199254740993.0}',
    ],
)
def test_loads_exact_refuses_what_would_not_hash_exactly(text: str) -> None:
    with pytest.raises(CanonicalizationError):
        loads_exact(text)
