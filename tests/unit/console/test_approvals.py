"""Server-side payload rebuilding, edit normalization and approval minting verified by security."""

import time
from pathlib import Path
from typing import Any

import pytest

from a2a_mesh.console.approvals import (
    NOTICE_EDITABLE_FIELDS,
    ApprovalMinter,
    PayloadEditError,
    build_submission,
    normalize_edits,
    rebuild_payload,
)
from a2a_mesh.contracts import canonical_sha256
from a2a_mesh.security import generate_private_key_pem, private_key_from_pem
from a2a_mesh.security.approvals import Binding, is_test_only, parse_jwks, verify_approval


def _notice_action() -> dict[str, Any]:
    draft: dict[str, Any] = {
        "notice_id": "ntc-r1-ca",
        "incident_id": "AVISO_525812",
        "action_id": "act-notice-1",
        "language": "ca",
        "title": "Incidència a la línia R1",
        "body": "Retards a la línia R1 per incidència a la infraestructura.",
        "lines": ["R1"],
        "channels": ["web", "app"],
        "ai_disclosure": {"generated": True, "text": "Avís generat amb IA (Reglament UE)."},
        "generated_by": {"agent": "comms-agent", "model": "fake-llm"},
    }
    return {
        "action_id": "act-notice-1-ca",
        "skill": "publish_notice",
        "agent": "comms-agent",
        "payload": draft,
        "payload_sha256": canonical_sha256(draft),
    }


def _ticket_action() -> dict[str, Any]:
    proposal: dict[str, Any] = {
        "proposal_id": "tkp-r1-1",
        "incident_id": "AVISO_525812",
        "action_id": "act-ticket-1",
        "dedupe_key": canonical_sha256(
            {"incident_id": "AVISO_525812", "category": "infrastructure"}
        ),
        "category": "infrastructure",
        "priority": "P2",
        "title": "Incidencia en infraestructura R1",
        "description": "Corte entre El Clot y Sant Adrià.",
        "affected_lines": ["R1"],
    }
    return {
        "action_id": "act-ticket-1",
        "skill": "open_ticket",
        "agent": "ops-agent",
        "payload": proposal,
        "payload_sha256": canonical_sha256(proposal),
    }


def _review(action: dict[str, Any]) -> dict[str, Any]:
    return {
        "review_id": "rev-abc123-def456",
        "incident_id": "AVISO_525812",
        "stage": "pending",
        "opened_at": "2026-11-21T10:00:00Z",
        "remind_at": "2026-11-21T10:15:00Z",
        "escalate_at": "2026-11-21T10:45:00Z",
        "deadline": "2026-11-21T13:00:00Z",
        "actions": [action],
    }


def test_normalize_edits_strips_crlf_ignores_none_and_drops_protected_fields() -> None:
    assert normalize_edits(None, allowed_fields=NOTICE_EDITABLE_FIELDS) == {}
    cleaned = normalize_edits(
        {
            "title": "  Nou títol R1 \r\n",
            "body": None,
            "notice_id": "tampered",
            "ai_disclosure": {"generated": False, "text": "removed"},
        },
        allowed_fields=NOTICE_EDITABLE_FIELDS,
    )
    assert cleaned == {"title": "Nou títol R1"}


def test_rebuild_payload_protects_identity_and_validates_contracts() -> None:
    notice = _notice_action()
    approved_payload, approved_hash = rebuild_payload(notice, "approve")
    assert approved_payload == notice["payload"]
    assert approved_hash == notice["payload_sha256"]

    edited, edited_hash = rebuild_payload(
        notice,
        "edit",
        {
            "title": "R1: Servei restablert parcialment",
            "body": "Línia R1: circulació restablerta amb demores.\r\nDisculpeu les molèsties.",
            "notice_id": "ntc-hijack",
            "ai_disclosure": {"generated": False, "text": "hack"},
        },
    )
    assert edited["title"] == "R1: Servei restablert parcialment"
    assert "\r" not in edited["body"]
    assert edited["notice_id"] == "ntc-r1-ca"
    assert edited["ai_disclosure"] == notice["payload"]["ai_disclosure"]
    assert edited_hash == canonical_sha256(edited)
    assert edited_hash != notice["payload_sha256"]

    ticket = _ticket_action()
    edited_ticket, _ = rebuild_payload(
        ticket,
        "edit",
        {
            "priority": "P1",
            "title": "Urgente R1",
            "description": "Detalle actualizado",
            "dedupe_key": "0" * 64,
            "category": "other",
        },
    )
    assert edited_ticket["priority"] == "P1"
    assert edited_ticket["dedupe_key"] == ticket["payload"]["dedupe_key"]
    assert edited_ticket["category"] == "infrastructure"

    # Empty edited title fails contract validation
    with pytest.raises(PayloadEditError):
        rebuild_payload(notice, "edit", {"title": "   "})
    with pytest.raises(PayloadEditError):
        rebuild_payload(ticket, "edit", {"priority": "P9"})
    with pytest.raises(PayloadEditError, match="decision"):
        rebuild_payload(notice, "autoapprove")
    with pytest.raises(PayloadEditError, match="unsupported skill"):
        rebuild_payload({**notice, "skill": "unknown"}, "approve")
    with pytest.raises(PayloadEditError, match="digest mismatch"):
        rebuild_payload({**notice, "payload_sha256": "0" * 64}, "approve")


def test_minter_signs_console_approvals_verified_by_shared_verifier(tmp_path: Path) -> None:
    key_path = tmp_path / "console-approver.pem"
    pem = generate_private_key_pem()
    key_path.write_bytes(pem)
    minter = ApprovalMinter.from_path(key_path, issuer="mesh-console", ttl_seconds=600)

    jwks = minter.jwks()
    assert not is_test_only(jwks)
    pinned = parse_jwks(jwks)
    assert minter.kid in pinned

    notice = _notice_action()
    review = _review(notice)
    final_payload, final_hash = rebuild_payload(notice, "edit", {"title": "R1 actualitzat"})
    now = time.time()
    minted = minter.mint(
        review,
        notice,
        final_payload,
        subject="kc-approver-uuid",
        roles=[
            "default-roles-mesh",
            "incident-approver",
            "incident-viewer",
            "offline_access",
            "uma_authorization",
        ],
        now=now,
    )
    claims = verify_approval(
        minted.token,
        Binding("publish_notice", notice["action_id"], review["incident_id"], final_hash),
        keys=pinned,
        audience="comms-agent",
        now=now + 10,
    )
    assert claims["iss"] == "mesh-console"
    assert claims["sub"] == "kc-approver-uuid"
    assert claims["roles"] == ["incident-approver", "incident-viewer"]
    assert claims["exp"] - claims["iat"] == 600
    assert claims["act"]["payload_sha256"] == final_hash

    sub = build_submission(
        review,
        notice,
        decision="edit",
        final_payload=final_payload,
        approval=minted,
        comment="  revisat pel centre  ",
    )
    assert sub["decisions"][0]["review"]["comment"] == "revisat pel centre"
    assert sub["decisions"][0]["approval"] == minted.token

    rej = build_submission(
        review,
        notice,
        decision="reject",
        final_payload=notice["payload"],
        approval=None,
        comment="   ",
    )
    assert "approval" not in rej["decisions"][0]
    assert "comment" not in rej["decisions"][0]["review"]

    with pytest.raises(PermissionError, match="incident-approver"):
        minter.mint(review, notice, final_payload, subject="u", roles=["incident-viewer"])
    with pytest.raises(ValueError, match="ttl_seconds"):
        ApprovalMinter(private_key_from_pem(pem), ttl_seconds=900)
    with pytest.raises(PayloadEditError, match="approval token is required"):
        build_submission(
            review, notice, decision="approve", final_payload=final_payload, approval=None
        )
