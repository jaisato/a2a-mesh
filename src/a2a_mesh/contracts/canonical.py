"""RFC 8785 (JCS) canonical JSON and the SHA-256 that approval tokens bind.

``payload_sha256`` in an approval is always ``canonical_sha256`` of the exact payload the human
approved; the Java and Go agents recompute it with their own JCS implementations over the same
fixtures. Values JSON numbers cannot carry exactly (integers beyond +/-(2**53 - 1), NaN, infinity)
raise ``rfc8785.CanonicalizationError`` instead of being rounded: the approval fails closed.
"""

import hashlib
from typing import Any

import rfc8785

__all__ = ["canonical_json", "canonical_sha256"]


def canonical_json(payload: Any) -> bytes:
    """The RFC 8785 canonical UTF-8 bytes of a JSON value."""
    return rfc8785.dumps(payload)


def canonical_sha256(payload: Any) -> str:
    """Lowercase hex SHA-256 of ``canonical_json(payload)``."""
    return hashlib.sha256(canonical_json(payload)).hexdigest()
