"""Server-side payload rebuilding, edit normalization and ES256 approval minting.

Adapted from ``agentmesh.approvals``: there is ONE definition of how human edits apply to a pending
action's payload, and the console ALWAYS rebuilds the final payload server-side from the
authoritative ``review-request.v1`` fetched from ``diagnosis-agent`` (never from hidden form
fields). Every approved or edited action gets a fresh ES256 JWS signed with the console's private
key (``kid`` = RFC 7638 thumbprint, ``exp <= 10 min``, ``jti`` = UUIDv4), binding
``act.payload_sha256`` to the RFC 8785 (JCS) SHA-256 of that exact rebuilt payload.
"""

import copy
import hashlib
import time
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

import jwt
from cryptography.hazmat.primitives.asymmetric import ec

from a2a_mesh.console.sessions import ROLE_VIEWER
from a2a_mesh.contracts import CanonicalizationError, ContractError, canonical_sha256, validate
from a2a_mesh.security import ALGORITHM, load_private_key, public_jwk
from a2a_mesh.security.approvals import APPROVER_ROLE

__all__ = [
    "NOTICE_EDITABLE_FIELDS",
    "TICKET_EDITABLE_FIELDS",
    "ApprovalMinter",
    "MintedApproval",
    "PayloadEditError",
    "build_submission",
    "normalize_edits",
    "rebuild_payload",
]

_ALLOWED_APPROVAL_ROLES: Final = frozenset({APPROVER_ROLE, ROLE_VIEWER})
NOTICE_EDITABLE_FIELDS: Final = frozenset({"title", "body"})
TICKET_EDITABLE_FIELDS: Final = frozenset({"priority", "title", "description"})
_SKILL_CONTRACTS: Final = {
    "publish_notice": ("notice-draft.v1", NOTICE_EDITABLE_FIELDS),
    "open_ticket": ("ticket-proposal.v1", TICKET_EDITABLE_FIELDS),
}


class PayloadEditError(ValueError):
    """The requested decision or human edit fails validation against its contract."""


@dataclass(frozen=True, slots=True)
class MintedApproval:
    token: str
    jti: str
    jti_sha256: str
    payload_sha256: str


def normalize_edits(
    edits: Mapping[str, Any] | None, *, allowed_fields: frozenset[str]
) -> dict[str, Any]:
    """Effective edits for one action: drops ``None`` and non-editable fields, normalizes newlines.

    - ``None`` means "keep the shown value" and is discarded.
    - Fields outside ``allowed_fields`` (identity, AI Act art. 50 disclosure, dedupe_key, etc.)
      are ignored so form tampering can never alter protected fields.
    - Explicit empty strings are kept so contract validation rejects blank required fields.
    """
    if not edits:
        return {}
    normalized: dict[str, Any] = {}
    for field, value in edits.items():
        if field not in allowed_fields or value is None:
            continue
        if isinstance(value, str):
            normalized[field] = value.replace("\r\n", "\n").replace("\r", "\n").strip()
        else:
            normalized[field] = value
    return normalized


def rebuild_payload(
    action: Mapping[str, Any],
    decision: str,
    edits: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any], str]:
    """Rebuild the authoritative final payload and its JCS SHA-256 server-side."""
    if decision not in {"approve", "edit", "reject"}:
        raise PayloadEditError("decision must be approve, edit or reject")
    skill = str(action.get("skill", ""))
    spec = _SKILL_CONTRACTS.get(skill)
    if spec is None:
        raise PayloadEditError(f"unsupported skill: {skill}")
    contract, allowed_fields = spec
    final = copy.deepcopy(dict(action["payload"]))
    if decision == "reject":
        return final, str(action["payload_sha256"])
    if decision == "edit":
        final.update(normalize_edits(edits, allowed_fields=allowed_fields))
    try:
        validate(contract, final)
        digest = canonical_sha256(final)
    except (ContractError, CanonicalizationError) as error:
        raise PayloadEditError(str(error)) from None
    if decision == "approve" and digest != action["payload_sha256"]:
        raise PayloadEditError("review action payload digest mismatch")
    return final, digest


class ApprovalMinter:
    """Holds the console's ES256 private key and mints ``approval-claims.v1`` JWS tokens."""

    def __init__(
        self,
        private_key: ec.EllipticCurvePrivateKey,
        *,
        issuer: str = "mesh-console",
        ttl_seconds: int = 600,
    ) -> None:
        if not 60 <= ttl_seconds <= 600:
            raise ValueError("approval ttl_seconds must be between 60 and 600")
        self._key = private_key
        self._jwk = public_jwk(private_key)
        self._kid = self._jwk["kid"]
        self._issuer = issuer
        self._ttl_seconds = ttl_seconds

    @classmethod
    def from_path(
        cls,
        path: Path,
        *,
        issuer: str = "mesh-console",
        ttl_seconds: int = 600,
    ) -> "ApprovalMinter":
        return cls(load_private_key(path), issuer=issuer, ttl_seconds=ttl_seconds)

    @property
    def kid(self) -> str:
        return self._kid

    def jwks(self) -> dict[str, list[dict[str, str]]]:
        """Public JWKS published at ``/.well-known/jwks.json`` (never marked ``mesh_test_only``)."""
        return {"keys": [dict(self._jwk)]}

    def mint(
        self,
        review: Mapping[str, Any],
        action: Mapping[str, Any],
        final_payload: Mapping[str, Any],
        *,
        subject: str,
        roles: Sequence[str],
        now: float | None = None,
    ) -> MintedApproval:
        clean_roles = sorted({r for r in roles if r in _ALLOWED_APPROVAL_ROLES})
        if APPROVER_ROLE not in clean_roles:
            raise PermissionError(f"{APPROVER_ROLE} role is required to mint approvals")
        payload_sha256 = canonical_sha256(final_payload)
        issued_at = int(time.time() if now is None else now)
        jti = str(uuid.uuid4())
        claims: dict[str, Any] = {
            "iss": self._issuer,
            "sub": subject,
            "aud": [str(action["agent"])],
            "iat": issued_at,
            "exp": issued_at + self._ttl_seconds,
            "jti": jti,
            "roles": clean_roles,
            "act": {
                "incident_id": str(review["incident_id"]),
                "action_id": str(action["action_id"]),
                "skill": str(action["skill"]),
                "payload_sha256": payload_sha256,
            },
        }
        validate("approval-claims.v1", claims)
        token = jwt.encode(claims, self._key, algorithm=ALGORITHM, headers={"kid": self._kid})
        jti_sha256 = hashlib.sha256(jti.encode("utf-8")).hexdigest()
        return MintedApproval(
            token=token,
            jti=jti,
            jti_sha256=jti_sha256,
            payload_sha256=payload_sha256,
        )


def build_submission(
    review: Mapping[str, Any],
    action: Mapping[str, Any],
    *,
    decision: str,
    final_payload: Mapping[str, Any],
    approval: MintedApproval | None,
    comment: str | None = None,
) -> dict[str, Any]:
    """Assemble and contract-validate a ``review-submission.v1`` for one action."""
    review_entry: dict[str, Any] = {
        "action_id": str(action["action_id"]),
        "decision": decision,
    }
    if decision == "edit":
        review_entry["edited_payload"] = dict(final_payload)
    if comment is not None:
        cleaned = comment.replace("\r\n", "\n").replace("\r", "\n").strip()
        if cleaned:
            review_entry["comment"] = cleaned[:500]
    item: dict[str, Any] = {"review": review_entry}
    if decision != "reject":
        if approval is None:
            raise PayloadEditError("approval token is required for approve or edit")
        item["approval"] = approval.token
    submission = {"review_id": str(review["review_id"]), "decisions": [item]}
    validate("review-submission.v1", submission)
    return submission
