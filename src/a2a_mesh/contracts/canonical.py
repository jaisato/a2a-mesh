"""Strict JSON parsing and the RFC 8785 (JCS) SHA-256 that approval tokens bind.

``payload_sha256`` in an approval is always ``canonical_sha256`` of the exact payload the human
approved, and the Java and Go verifiers recompute it over the same fixtures. Two different payloads
must never share a canonical form, or a payload could change after approval and still match. So
``loads_exact``, the one parser for untrusted JSON in all three languages (before validation and
before hashing), refuses with ``CanonicalizationError``: documents over 128 KiB, invalid UTF-8,
nesting deeper than 32, number literals longer than 100 characters, numbers beyond
+/-(2**53 - 1) or written more precisely than a double, NaN, infinity, unpaired surrogates,
duplicate keys and anything after the value.
"""

import hashlib
import json
import re
from decimal import Decimal
from typing import Any

import rfc8785

__all__ = [
    "MAX_DEPTH",
    "MAX_DOCUMENT_BYTES",
    "MAX_NUMBER_LENGTH",
    "MAX_SAFE_INTEGER",
    "CanonicalizationError",
    "canonical_json",
    "canonical_sha256",
    "loads_exact",
]

MAX_SAFE_INTEGER = 2**53 - 1
MAX_DOCUMENT_BYTES = 128 * 1024
MAX_DEPTH = 32
MAX_NUMBER_LENGTH = 100
_MAX_SAFE_DIGITS = len(str(MAX_SAFE_INTEGER))
_SURROGATE = re.compile(f"[{chr(0xD800)}-{chr(0xDFFF)}]")  # json leaves only unpaired ones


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
    try:
        _check_floats(payload)
        return rfc8785.dumps(payload)
    except rfc8785.CanonicalizationError as error:
        raise CanonicalizationError("value outside what RFC 8785 hashes exactly") from error
    except RecursionError as error:
        raise CanonicalizationError("value nested too deeply") from error
    except UnicodeEncodeError as error:
        raise CanonicalizationError("unpaired surrogate") from error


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
    if len(text) > MAX_NUMBER_LENGTH:
        raise CanonicalizationError("number literal longer than 100 characters")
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


def _check_depth(text: str) -> None:
    # Counted on the text, so a hostile document never reaches the recursive parser.
    depth, in_string, escaped = 0, False, False
    for char in text:
        if in_string:
            escaped, in_string = (False, True) if escaped else (char == "\\", char != '"')
        elif char == '"':
            in_string = True
        elif char in "[{":
            depth += 1
            if depth > MAX_DEPTH:
                raise CanonicalizationError("nested deeper than 32")
        elif char in "]}":
            depth -= 1


def _check_strings(value: Any) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            _check_strings(key)
            _check_strings(item)
    elif isinstance(value, list):
        for item in value:
            _check_strings(item)
    elif isinstance(value, str) and _SURROGATE.search(value):
        raise CanonicalizationError("unpaired surrogate")


def loads_exact(data: bytes | str) -> Any:
    """Parse untrusted JSON, refusing anything the three languages would not read identically."""
    try:
        raw = data.encode("utf-8") if isinstance(data, str) else data
        if len(raw) > MAX_DOCUMENT_BYTES:
            raise CanonicalizationError("document larger than 128 KiB")
        text = raw.decode("utf-8")
    except UnicodeError as error:
        raise CanonicalizationError("invalid UTF-8") from error
    _check_depth(text)
    try:
        value = json.loads(
            text,
            parse_int=_exact_int,
            parse_float=_exact_float,
            parse_constant=_no_constant,
            object_pairs_hook=_unique_keys,
        )
    except json.JSONDecodeError as error:
        raise CanonicalizationError("malformed JSON") from error
    _check_strings(value)
    return value
