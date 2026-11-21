"""Regenerates the approval-token vectors in contracts/fixtures/approval-signing/.

Runs in the project environment (PyJWT and cryptography are dependencies):

    uv run --frozen python scripts/gen-approval-vectors.py

1. Creates the TEST-ONLY approver key (test-approver-key.pem) when it is missing. It signs these
   vectors and nothing else; it is public by design and its JWK carries ``mesh_test_only``, so
   the agents refuse it outside MESH_ENV=local|test.
2. vectors.json: mints with PyJWT, as the console will, an approval (approval-claims.v1, ES256) for
   the ticket-proposal.v1 fixture r2n-infrastructure-p2, bound to the JCS SHA-256 of its bytes,
   issued a minute before ``now`` for 15 minutes. Go verifies it with that clock and rejects
   tampered copies (services/ops-agent/internal/approval).
3. matrix.json: the verification matrix every verifier must agree on (Python
   ``a2a_mesh.security.approvals``, Go ``internal/approval``, Java comms ``approval``): one token
   per case, for open_ticket at ops-agent and publish_notice at comms-agent, each with the binding
   to check, the clock and the expected result (``ok`` or a reason code). Verifiers hash the named
   payload themselves, so the JCS hash is cross-checked too.

ECDSA is randomised: a rerun writes different, equally valid, signatures.
"""

import base64
import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import jwt
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

from a2a_mesh.contracts import canonical_sha256, loads_exact, validate
from a2a_mesh.security import generate_private_key_pem, private_key_from_pem, public_jwk

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "contracts/fixtures/approval-signing"
FIXTURES = ROOT / "contracts/fixtures"
PROPOSAL = FIXTURES / "ticket-proposal.v1/valid/r2n-infrastructure-p2.json"
NOTICE = FIXTURES / "notice-draft.v1/valid/r2n-ca.json"
NOW = 1795158600  # 2026-11-19T08:30:00Z, inside the bounds of approval-claims.v1
MINUTE = 60


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _sign(key: ec.EllipticCurvePrivateKey, header: dict[str, Any], payload: bytes) -> str:
    return _sign_raw(key, json.dumps(header).encode(), payload)


def _sign_raw(key: ec.EllipticCurvePrivateKey, header: bytes, payload: bytes) -> str:
    signing_input = f"{_b64(header)}.{_b64(payload)}"
    r, s = decode_dss_signature(key.sign(signing_input.encode(), ec.ECDSA(hashes.SHA256())))
    return f"{signing_input}.{_b64(r.to_bytes(32, 'big') + s.to_bytes(32, 'big'))}"


def _vector(key: ec.EllipticCurvePrivateKey, jwk: dict[str, Any]) -> dict[str, Any]:
    proposal = loads_exact(PROPOSAL.read_bytes())
    payload_sha256 = canonical_sha256(proposal)
    claims = {
        "iss": "https://mesh.jasato.com/console",
        "sub": "approver-test",
        "aud": ["ops-agent"],
        "iat": NOW - 60,
        "exp": NOW + 840,
        "jti": "0b6f1847-389a-4fe0-bb49-0774600d1a09",
        "roles": ["incident-approver"],
        "act": {
            "incident_id": proposal["incident_id"],
            "action_id": proposal["action_id"],
            "skill": "open_ticket",
            "payload_sha256": payload_sha256,
        },
    }
    validate("approval-claims.v1", claims)
    return {
        "_comment": "TEST-ONLY approver key and token: PR 8 interop vector, never a real approval.",
        "now": NOW,
        "proposal": proposal,
        "payload_sha256": payload_sha256,
        "jwks": {"keys": [jwk]},
        "approval": jwt.encode(claims, key, algorithm="ES256", headers={"kid": jwk["kid"]}),
    }


def _matrix(key: ec.EllipticCurvePrivateKey, jwk: dict[str, Any]) -> dict[str, Any]:
    stranger = ec.generate_private_key(ec.SECP256R1())
    stranger_kid = public_jwk(stranger)["kid"]
    payloads = {
        "proposal": loads_exact(PROPOSAL.read_bytes()),
        "notice": loads_exact(NOTICE.read_bytes()),
    }
    payloads["proposal_tampered"] = {**payloads["proposal"], "priority": "P1"}
    payloads["notice_tampered"] = {**payloads["notice"], "body": "Tot funciona amb normalitat."}
    for name in ("proposal", "proposal_tampered"):
        validate("ticket-proposal.v1", payloads[name])
    for name in ("notice", "notice_tampered"):
        validate("notice-draft.v1", payloads[name])
    targets = {
        "ops": {
            "audience": "ops-agent",
            "skill": "open_ticket",
            "action_id": payloads["proposal"]["action_id"],
            "incident_id": payloads["proposal"]["incident_id"],
            "payload": "proposal",
        },
        "comms": {
            "audience": "comms-agent",
            "skill": "publish_notice",
            "action_id": f"{payloads['notice']['action_id']}-{payloads['notice']['language']}",
            "incident_id": payloads["notice"]["incident_id"],
            "payload": "notice",
        },
    }
    header = {"alg": "ES256", "typ": "JWT", "kid": jwk["kid"]}

    def claims(target: str, **changes: Any) -> dict[str, Any]:
        t = targets[target]
        act = {
            "incident_id": t["incident_id"],
            "action_id": t["action_id"],
            "skill": t["skill"],
            "payload_sha256": canonical_sha256(payloads[t["payload"]]),
        }
        document = {
            "iss": "https://mesh.jasato.com/console",
            "sub": "approver-test",
            "aud": [t["audience"]],
            "iat": NOW - MINUTE,
            "exp": NOW + 14 * MINUTE,
            "jti": "7c2e9b14-4a6f-4d0b-b3e8-5f1a2c9d8e47",
            "roles": ["incident-approver"],
            "act": act,
        }
        document["act"] = {**act, **changes.pop("act", {})}
        return {**document, **changes}

    def token(target: str, **changes: Any) -> str:
        return _sign(key, header, json.dumps(claims(target, **changes)).encode())

    def with_header(**changes: Any) -> str:
        return _sign(key, {**header, **changes}, json.dumps(claims("ops")).encode())

    valid = token("ops")
    h, p, s = valid.split(".")
    altered = json.loads(base64.urlsafe_b64decode(p + "=" * (-len(p) % 4)))
    altered["roles"] = ["incident-approver", "admin"]
    cases: list[tuple[str, str, str, dict[str, Any]]] = [
        ("valid open_ticket approval", "ops", valid, {}),
        ("valid publish_notice approval", "comms", token("comms"), {}),
        (
            "two audiences, verified by comms",
            "comms",
            token("comms", aud=["ops-agent", "comms-agent"]),
            {},
        ),
        ("jku header is ignored", "ops", with_header(jku="https://evil.example/jwks.json"), {}),
        ("expired within the skew", "ops", token("ops", iat=NOW - 15 * MINUTE, exp=NOW - 59), {}),
        (
            "lifetime exactly 900 s",
            "ops",
            token("ops", iat=NOW - MINUTE, exp=NOW + 14 * MINUTE),
            {},
        ),
        ("malformed: two segments", "ops", f"{h}.{p}", {"want": "approval_malformed"}),
        ("malformed: four segments", "ops", f"{valid}.x", {"want": "approval_malformed"}),
        ("malformed: padded payload", "ops", f"{h}.{p}=.{s}", {"want": "approval_malformed"}),
        (
            "malformed: header not json",
            "ops",
            f"{_b64(b'x')}.{p}.{s}",
            {"want": "approval_malformed"},
        ),
        (
            "malformed: critical header",
            "ops",
            with_header(crit=["exp"]),
            {"want": "approval_malformed"},
        ),
        ("malformed: short signature", "ops", f"{h}.{p}.{s[:40]}", {"want": "approval_malformed"}),
        (
            "malformed: newline in signature",
            "ops",
            f"{h}.{p}.{s[:10]}\n{s[10:]}",
            {"want": "approval_malformed"},
        ),
        (
            "wrong alg: none",
            "ops",
            f"{_b64(json.dumps({'alg': 'none', 'kid': jwk['kid']}).encode())}.{p}.{s}",
            {"want": "approval_algorithm"},
        ),
        ("wrong alg: HS256", "ops", with_header(alg="HS256"), {"want": "approval_algorithm"}),
        ("wrong alg: ES384", "ops", with_header(alg="ES384"), {"want": "approval_algorithm"}),
        (
            "unknown kid",
            "ops",
            _sign(stranger, {**header, "kid": stranger_kid}, json.dumps(claims("ops")).encode()),
            {"want": "approval_unknown_key"},
        ),
        (
            "pinned kid, other key",
            "ops",
            _sign(stranger, header, json.dumps(claims("ops")).encode()),
            {"want": "approval_signature"},
        ),
        (
            "tampered claims",
            "ops",
            f"{h}.{_b64(json.dumps(altered).encode())}.{s}",
            {"want": "approval_signature"},
        ),
        ("claims not json", "ops", _sign(key, header, b"{"), {"want": "approval_claims"}),
        ("claims off contract", "ops", token("ops", scope="all"), {"want": "approval_claims"}),
        (
            "claims with a duplicate key",
            "ops",
            _sign(
                key, header, json.dumps(claims("ops"))[:-1].encode() + b', "sub": "approver-evil"}'
            ),
            {"want": "approval_claims"},
        ),
        (
            "expired beyond the skew",
            "ops",
            token("ops", iat=NOW - 15 * MINUTE, exp=NOW - 61),
            {"want": "approval_expired", "lookup": True},
        ),
        (
            "expired and for another audience",
            "comms",
            token("ops", iat=NOW - 15 * MINUTE, exp=NOW - 61),
            {"want": "approval_expired"},
        ),
        (
            "expired exactly at the skew",
            "ops",
            token("ops", iat=NOW - 15 * MINUTE, exp=NOW - MINUTE),
            {"want": "approval_expired", "lookup": True},
        ),
        # Header edges: member names are case-sensitive, null is absent, duplicates are refused.
        ("header: alg null", "ops", with_header(alg=None), {"want": "approval_algorithm"}),
        ("header: kid null", "ops", with_header(kid=None), {"want": "approval_unknown_key"}),
        ("header: alg a number", "ops", with_header(alg=256), {"want": "approval_malformed"}),
        (
            "header: null",
            "ops",
            _sign_raw(key, b"null", json.dumps(claims("ops")).encode()),
            {"want": "approval_malformed"},
        ),
        (
            "header: duplicate member",
            "ops",
            _sign_raw(
                key,
                json.dumps(header).encode()[:-1] + b', "alg": "ES256"}',
                json.dumps(claims("ops")).encode(),
            ),
            {"want": "approval_malformed"},
        ),
        ("header: CRIT is not crit", "ops", with_header(CRIT=["exp"]), {}),
        (
            "header: ALG is not alg",
            "ops",
            _sign(key, {"ALG": "ES256", "kid": jwk["kid"]}, json.dumps(claims("ops")).encode()),
            {"want": "approval_algorithm"},
        ),
        (
            "issued in the future",
            "ops",
            token("ops", iat=NOW + 2 * MINUTE, exp=NOW + 10 * MINUTE),
            {"want": "approval_not_yet_valid"},
        ),
        (
            "too long-lived",
            "ops",
            token("ops", iat=NOW - MINUTE, exp=NOW - MINUTE + 901),
            {"want": "approval_lifetime"},
        ),
        (
            "exp before iat",
            "ops",
            token("ops", iat=NOW + MINUTE, exp=NOW + 30),
            {"want": "approval_lifetime"},
        ),
        ("ops approval presented to comms", "comms", token("ops"), {"want": "approval_audience"}),
        (
            "missing role",
            "comms",
            token("comms", roles=["incident-viewer"]),
            {"want": "approval_role"},
        ),
        (
            "wrong skill",
            "comms",
            token("comms", act={"skill": "open_ticket"}),
            {"want": "approval_skill"},
        ),
        (
            "wrong action",
            "comms",
            token("comms", act={"action_id": "act-r2n-notice-es"}),
            {"want": "approval_action"},
        ),
        (
            "wrong incident",
            "comms",
            token("comms", act={"incident_id": "rp-20261120-0800-r1"}),
            {"want": "approval_incident"},
        ),
        (
            "notice altered after approval",
            "comms",
            token("comms"),
            {"payload": "notice_tampered", "want": "approval_payload"},
        ),
        (
            "proposal altered after approval",
            "ops",
            valid,
            {"payload": "proposal_tampered", "want": "approval_payload"},
        ),
    ]
    entries = []
    for name, target, tok, extra in cases:
        t = targets[target]
        entries.append(
            {
                "name": name,
                "token": tok,
                "audience": t["audience"],
                "skill": t["skill"],
                "action_id": t["action_id"],
                "incident_id": t["incident_id"],
                "payload": extra.get("payload", t["payload"]),
                "now": NOW,
                "want": extra.get("want", "ok"),
                # Only when expiry is the one failure: the claims are given for a read-only lookup.
                "lookup": extra.get("lookup", False),
            }
        )
    return {
        "_comment": (
            "TEST-ONLY approver key: the approval verification matrix every verifier must agree on "
            "(scripts/gen-approval-vectors.py). Hash `payloads[payload]` with JCS for the binding."
        ),
        "jwks": {"keys": [jwk]},
        "payloads": payloads,
        "cases": entries,
    }


def _write(name: str, document: dict[str, Any]) -> None:
    text = json.dumps(document, indent=2, ensure_ascii=False) + "\n"
    (OUT / name).write_text(text, encoding="utf-8")


def main(write: Callable[[str, dict[str, Any]], None] = _write) -> int:
    key_path = OUT / "test-approver-key.pem"
    if not key_path.exists():
        OUT.mkdir(parents=True, exist_ok=True)
        key_path.write_bytes(generate_private_key_pem())
    key = private_key_from_pem(key_path.read_bytes())
    jwk = {**public_jwk(key), "mesh_test_only": True}
    write("vectors.json", _vector(key, jwk))
    write("matrix.json", _matrix(key, jwk))
    print(f"approval vectors written with kid {jwk['kid']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
