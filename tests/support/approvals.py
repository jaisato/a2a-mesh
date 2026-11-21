"""A TEST approver: a fresh P-256 key per run that mints approvals as the console will (PR 7b)."""

import time
import uuid
from collections.abc import Mapping
from typing import Any

import jwt

from a2a_mesh.contracts import canonical_sha256
from a2a_mesh.security import generate_private_key_pem, private_key_from_pem, public_jwk


class TestApprover:
    """Mints ``approval-claims.v1`` tokens for review actions; ``jwks`` is what the worker pins."""

    __test__ = False  # not a pytest class

    def __init__(self) -> None:
        self.key = private_key_from_pem(generate_private_key_pem())
        self.jwk = public_jwk(self.key)
        self.jwks: dict[str, Any] = {"keys": [{**self.jwk, "mesh_test_only": True}]}

    def approve(
        self,
        review: Mapping[str, Any],
        action: Mapping[str, Any],
        payload: Mapping[str, Any] | None = None,
        *,
        now: float | None = None,
        **changes: Any,
    ) -> str:
        """An approval of ``action`` (of ``review``) over ``payload`` (the action's by default)."""
        issued = int(time.time() if now is None else now)
        claims: dict[str, Any] = {
            "iss": "https://mesh.jasato.com/console",
            "sub": "approver-test",
            "aud": [action["agent"]],
            "iat": issued - 5,
            "exp": issued + 600,
            "jti": str(uuid.uuid4()),
            "roles": ["incident-approver"],
            "act": {
                "incident_id": review["incident_id"],
                "action_id": action["action_id"],
                "skill": action["skill"],
                "payload_sha256": canonical_sha256(
                    action["payload"] if payload is None else payload
                ),
            },
        }
        act = changes.pop("act", {})
        claims = {**claims, **changes, "act": {**claims["act"], **act}}
        return jwt.encode(claims, self.key, algorithm="ES256", headers={"kid": self.jwk["kid"]})
