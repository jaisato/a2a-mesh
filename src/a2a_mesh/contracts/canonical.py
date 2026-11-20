"""RFC 8785 (JCS) canonical JSON and the SHA-256 that approval tokens bind.

``payload_sha256`` in an approval is always ``canonical_sha256`` of the exact payload the human
approved, and the Java and Go verifiers recompute it over the same fixtures. Two different payloads
must never share a canonical form, or a payload could change after approval and still match, so
anything a double cannot carry exactly is refused with ``CanonicalizationError`` in all three
languages: numbers beyond +/-(2**53 - 1), NaN, infinity and (when parsing text with
``loads_exact``) numbers written more precisely than a double, plus duplicate object keys.
"""

import hashlib
import json
from decimal import Decimal
from typing import Any

import rfc8785

__all__ = [
    "MAX_SAFE_INTEGER",
    "CanonicalizationError",
    "canonical_json",
    "canonical_sha256",
    "loads_exact",
]

MAX_SAFE_INTEGER = 2**53 - 1
_MAX_SAFE_DIGITS = len(str(MAX_SAFE_INTEGER))


class CanonicalizationError(rfc8785.CanonicalizationError):
    """A value whose canonical form would not identify it exactly, so approvals fail closed."""


def _check_floats(value: Any) -> None:
    # rfc8785 already refuses out-of-range ints; floats it would format, so bound them here too.
    if isinstance(value, dict):
        for item in value.values():
            _check_floats(item)
    elif isinstance(value, list | tuple):
        for item in value:
            _check_floats(item)
    elif isinstance(value, float) and not abs(value) <= MAX_SAFE_INTEGER:  # NaN fails too
        raise CanonicalizationError("number outside +/-(2**53 - 1)")


def canonical_json(payload: Any) -> bytes:
    """The RFC 8785 canonical UTF-8 bytes of a JSON value."""
    _check_floats(payload)
    try:
        return rfc8785.dumps(payload)
    except rfc8785.CanonicalizationError as error:
        raise CanonicalizationError("value outside what RFC 8785 hashes exactly") from error


def canonical_sha256(payload: Any) -> str:
    """Lowercase hex SHA-256 of ``canonical_json(payload)``."""
    return hashlib.sha256(canonical_json(payload)).hexdigest()


def _exact_int(text: str) -> int:
    # The length check first keeps int() cheap on hostile thousand-digit literals.
    value = int(text) if len(text.lstrip("-")) <= _MAX_SAFE_DIGITS else MAX_SAFE_INTEGER + 1
    if abs(value) > MAX_SAFE_INTEGER:
        raise CanonicalizationError("integer outside +/-(2**53 - 1)")
    return value


def _exact_float(text: str) -> float:
    value = float(text)
    # The text must denote exactly what its canonical (shortest round-trip) form denotes.
    if not abs(value) <= MAX_SAFE_INTEGER or Decimal(repr(value)) != Decimal(text):
        raise CanonicalizationError("number a double cannot carry exactly")
    return value


def _no_constant(_name: str) -> float:
    raise CanonicalizationError("NaN and Infinity are not JSON")


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise CanonicalizationError("duplicate object key")
    return result


def loads_exact(data: str | bytes) -> Any:
    """Parse untrusted JSON for hashing, refusing anything whose hash would not identify it."""
    return json.loads(
        data,
        parse_int=_exact_int,
        parse_float=_exact_float,
        parse_constant=_no_constant,
        object_pairs_hook=_unique_keys,
    )
