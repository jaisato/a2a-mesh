"""Verify the human approval token (compact JWS, ES256) that every side effect needs.

The one Python implementation of the rules ops-agent (Go) and comms-agent (Java) apply too, used by
the review Update's validator inside ``IncidentResponseWorkflow`` and by the tests; the three agree
on every case of ``contracts/fixtures/approval-signing/matrix.json``. A token verifies when it is
signed with ES256 by a pinned key (``kid`` = RFC 7638 thumbprint; ``jku`` and any key URL are
ignored, nothing is fetched), its claims are ``approval-claims.v1`` and they are valid now and bound
to the exact action, incident, skill, audience and payload hash. Failures are fixed reason codes,
checked in the same order as Go, that never echo the token. The ``jti`` comes back unchecked: single
use is the job of whoever owns the side effect (and of the review, within one incident).

Pure and deterministic given ``now``: the workflow calls it with ``workflow.now()``.
"""

import base64
import binascii
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

from a2a_mesh.contracts import CanonicalizationError, ContractError, loads_exact, validate
from a2a_mesh.security.keys import ALGORITHM, jwk_thumbprint

__all__ = [
    "APPROVER_ROLE",
    "MAX_CLOCK_SKEW_SECONDS",
    "MAX_LIFETIME_SECONDS",
    "REASONS",
    "ApprovalRejected",
    "Binding",
    "JwksError",
    "is_test_only",
    "parse_jwks",
    "verify_approval",
]

MAX_CLOCK_SKEW_SECONDS: Final = 60
MAX_LIFETIME_SECONDS: Final = 900
APPROVER_ROLE: Final = "incident-approver"
REASONS: Final = (
    "approval_malformed",
    "approval_algorithm",
    "approval_unknown_key",
    "approval_signature",
    "approval_claims",
    "approval_expired",
    "approval_not_yet_valid",
    "approval_lifetime",
    "approval_audience",
    "approval_role",
    "approval_skill",
    "approval_action",
    "approval_incident",
    "approval_payload",
)
_B64URL: Final = re.compile(r"[A-Za-z0-9_-]*")
_SIGNATURE_BYTES: Final = 64
_COORDINATE_BYTES: Final = 32


class ApprovalRejected(ValueError):  # noqa: N818 - a verdict, named like Go's approval.Rejection
    """A token that must not authorise anything; ``code`` is one of ``REASONS``.

    ``claims`` is set only when expiry is the one failure (signature, claims, audience, role and
    binding all hold): an agent may then look the ``jti`` up, read-only, to answer a redelivery of
    what it already did with the first result (ADR-0006). It never authorises anything new.
    """

    def __init__(self, code: str, claims: dict[str, Any] | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.claims = claims


class JwksError(ValueError):
    """The pinned JWKS is not a set of ES256 keys whose kid is their own thumbprint."""


@dataclass(frozen=True, slots=True)
class Binding:
    """What the token must name: the side effect, its action and incident, the JCS payload hash."""

    skill: str
    action_id: str
    incident_id: str
    payload_sha256: str


def _b64decode(segment: str) -> bytes:
    """Strict base64url without padding (Go's ``RawURLEncoding.Strict()``)."""
    if not _B64URL.fullmatch(segment) or len(segment) % 4 == 1:
        raise ApprovalRejected("approval_malformed")
    # The alphabet and length checks above leave nothing urlsafe_b64decode could refuse.
    data = base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))
    if base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii") != segment:
        raise ApprovalRejected("approval_malformed")  # non-zero padding bits
    return data


def _coordinate(value: object) -> int:
    if not isinstance(value, str) or not _B64URL.fullmatch(value):
        raise JwksError("malformed coordinates")
    try:
        data = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    except (binascii.Error, ValueError):
        raise JwksError("malformed coordinates") from None
    if len(data) != _COORDINATE_BYTES:
        raise JwksError("malformed coordinates")
    return int.from_bytes(data, "big")


def parse_jwks(document: object) -> dict[str, ec.EllipticCurvePublicKey]:
    """The pinned keys by kid, with the same rules as ops-agent's ``jose.ParseJWKS``."""
    keys_doc = document.get("keys") if isinstance(document, Mapping) else None
    if not isinstance(keys_doc, list):
        raise JwksError("not a JWKS document")
    keys: dict[str, ec.EllipticCurvePublicKey] = {}
    for position, jwk in enumerate(keys_doc):
        if (
            not isinstance(jwk, Mapping)
            or jwk.get("kty") != "EC"
            or jwk.get("crv") != "P-256"
            or jwk.get("alg", ALGORITHM) != ALGORITHM
            or jwk.get("use", "sig") != "sig"
        ):
            raise JwksError(f"key {position} is not an ES256 signing key")
        numbers = ec.EllipticCurvePublicNumbers(
            _coordinate(jwk.get("x")), _coordinate(jwk.get("y")), ec.SECP256R1()
        )
        try:
            key = numbers.public_key()
        except ValueError:
            raise JwksError(f"key {position} is not on P-256") from None
        if jwk.get("kid") != jwk_thumbprint(jwk):
            raise JwksError(f"key {position}: kid is not its RFC 7638 thumbprint")
        if jwk["kid"] in keys:
            raise JwksError(f"key {position} repeats a kid")
        keys[jwk["kid"]] = key
    if not keys:
        raise JwksError("no keys")
    return keys


def is_test_only(document: object) -> bool:
    """Whether a JWKS holds a key marked ``mesh_test_only`` (``make keys``' test approver)."""
    keys = document.get("keys") if isinstance(document, Mapping) else None
    return isinstance(keys, list) and any(
        isinstance(key, Mapping) and key.get("mesh_test_only") is True for key in keys
    )


def _header(raw: bytes) -> Mapping[str, Any]:
    """A JSON object read with the strict parser (no duplicate members), as Go and Java read it.

    Member names are case-sensitive (RFC 7515): only ``crit`` is critical, ``CRIT`` is just an
    unknown member. ``alg`` and ``kid`` are strings or absent; ``null`` counts as absent and any
    other type is malformed, the same in the three languages.
    """
    try:
        header = loads_exact(raw)
    except CanonicalizationError:
        raise ApprovalRejected("approval_malformed") from None
    if (
        not isinstance(header, dict)
        or "crit" in header
        or any(
            header.get(name) is not None and not isinstance(header[name], str)
            for name in ("alg", "kid")
        )
    ):
        raise ApprovalRejected("approval_malformed")
    return header


def verify_approval(
    token: str,
    binding: Binding,
    *,
    keys: Mapping[str, ec.EllipticCurvePublicKey],
    audience: str,
    now: float,
) -> dict[str, Any]:
    """The claims of a token signed by a pinned key, valid at ``now`` and bound to ``binding``."""
    parts = token.split(".")
    if len(parts) != 3:  # header.payload.signature
        raise ApprovalRejected("approval_malformed")
    raw_header, payload, signature = (_b64decode(part) for part in parts)
    header = _header(raw_header)
    if len(signature) != _SIGNATURE_BYTES:
        raise ApprovalRejected("approval_malformed")
    if header.get("alg") != ALGORITHM:
        raise ApprovalRejected("approval_algorithm")
    key = keys.get(header.get("kid") or "")
    if key is None:
        raise ApprovalRejected("approval_unknown_key")
    r, s = (int.from_bytes(half, "big") for half in (signature[:32], signature[32:]))
    try:
        key.verify(
            encode_dss_signature(r, s),
            f"{parts[0]}.{parts[1]}".encode("ascii"),
            ec.ECDSA(hashes.SHA256()),
        )
    except InvalidSignature:
        raise ApprovalRejected("approval_signature") from None
    try:
        claims: dict[str, Any] = loads_exact(payload)
        validate("approval-claims.v1", claims)
    except (CanonicalizationError, ContractError):
        raise ApprovalRejected("approval_claims") from None
    act = claims["act"]
    checks = (
        (now >= claims["exp"] + MAX_CLOCK_SKEW_SECONDS, "approval_expired"),
        (claims["iat"] > now + MAX_CLOCK_SKEW_SECONDS, "approval_not_yet_valid"),
        (
            claims["exp"] <= claims["iat"] or claims["exp"] - claims["iat"] > MAX_LIFETIME_SECONDS,
            "approval_lifetime",
        ),
        (audience not in claims["aud"], "approval_audience"),
        (APPROVER_ROLE not in claims["roles"], "approval_role"),
        (act["skill"] != binding.skill, "approval_skill"),
        (act["action_id"] != binding.action_id, "approval_action"),
        (act["incident_id"] != binding.incident_id, "approval_incident"),
        (act["payload_sha256"] != binding.payload_sha256, "approval_payload"),
    )
    failures = [code for failed, code in checks if failed]
    if failures == ["approval_expired"]:
        raise ApprovalRejected("approval_expired", claims)
    if failures:
        raise ApprovalRejected(failures[0])
    return claims
