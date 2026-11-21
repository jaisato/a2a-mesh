"""Unit tests for scripts/check-security.py helpers (offline, no Docker required)."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

import httpx
import jwt
import pytest
from temporalio.api.common.v1 import Payload, Payloads
from temporalio.api.history.v1 import (
    HistoryEvent,
    WorkflowExecutionStartedEventAttributes,
)

ROOT = Path(__file__).resolve().parents[2]


def _load_check_security() -> Any:
    spec = importlib.util.spec_from_file_location(
        "check_security", ROOT / "scripts/check-security.py"
    )
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_forged_token_builders_produce_expected_headers() -> None:
    mod = _load_check_security()
    none_tok = mod.forged_alg_none_token("https://iss.test", "ops-agent", "a2a:open_ticket")
    assert jwt.get_unverified_header(none_tok)["alg"] == "none"

    hs_tok = mod.forged_hs256_token("https://iss.test", "ops-agent", "a2a:open_ticket")
    assert jwt.get_unverified_header(hs_tok)["alg"] == "HS256"

    rs_tok = mod.forged_untrusted_rs256_token("https://iss.test", "ops-agent", "a2a:open_ticket")
    assert jwt.get_unverified_header(rs_tok)["alg"] == "RS256"
    assert jwt.get_unverified_header(rs_tok)["kid"].startswith("rogue-")


def test_assert_auth_problem_validates_status_headers_and_code() -> None:
    mod = _load_check_security()
    ok_401 = httpx.Response(
        401,
        headers={
            "Content-Type": "application/problem+json",
            "WWW-Authenticate": 'Bearer realm="a2a-mesh"',
        },
        json={
            "type": "about:blank",
            "title": "Unauthorized",
            "status": 401,
            "code": "invalid_audience",
        },
    )
    mod.assert_auth_problem(ok_401, expected_status=401, expected_code="invalid_audience")

    ok_403 = httpx.Response(
        403,
        headers={
            "Content-Type": "application/problem+json",
            "WWW-Authenticate": 'Bearer realm="a2a-mesh", error="insufficient_scope"',
        },
        json={
            "type": "about:blank",
            "title": "Forbidden",
            "status": 403,
            "code": "insufficient_scope",
        },
    )
    mod.assert_auth_problem(
        ok_403,
        expected_status=403,
        expected_code="insufficient_scope",
        expect_insufficient_scope=True,
    )

    bad_status = httpx.Response(200, json={})
    with pytest.raises(ValueError, match="expected HTTP 401"):
        mod.assert_auth_problem(bad_status, expected_status=401)


def test_assert_card_declares_oauth2() -> None:
    mod = _load_check_security()
    card = {
        "securitySchemes": {
            "oauth2": {
                "oauth2SecurityScheme": {
                    "flows": {
                        "clientCredentials": {
                            "tokenUrl": "https://auth.example/token",
                            "scopes": {"a2a:draft_notice": "draft", "a2a:publish_notice": "pub"},
                        }
                    }
                }
            }
        },
        "securityRequirements": [{"schemes": {"oauth2": {"list": ["a2a:draft_notice"]}}}],
    }
    mod.assert_card_declares_oauth2(card, ("a2a:draft_notice", "a2a:publish_notice"))
    with pytest.raises(ValueError, match="missing scopes"):
        mod.assert_card_declares_oauth2(card, ("a2a:open_ticket",))


def test_verify_encrypted_payloads_accepts_encrypted_and_rejects_plaintext() -> None:
    mod = _load_check_security()
    encrypted_event = HistoryEvent(
        workflow_execution_started_event_attributes=WorkflowExecutionStartedEventAttributes(
            input=Payloads(
                payloads=[
                    Payload(
                        metadata={
                            "encoding": b"binary/encrypted",
                            "encryption-key-id": b"k1",
                        },
                        data=b"ciphertext",
                    )
                ]
            )
        )
    )
    assert mod.verify_encrypted_payloads([encrypted_event]) == 1

    plaintext_event = HistoryEvent(
        workflow_execution_started_event_attributes=WorkflowExecutionStartedEventAttributes(
            input=Payloads(
                payloads=[Payload(metadata={"encoding": b"json/plain"}, data=b'{"secret": true}')]
            )
        )
    )
    with pytest.raises(ValueError, match="unencrypted Temporal payload"):
        mod.verify_encrypted_payloads([plaintext_event])


@pytest.mark.anyio
async def test_temporal_encryption_check_fails_closed_when_zero_workflows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mod = _load_check_security()

    class _EmptyTemporalClient:
        async def list_workflows(self, page_size: int = 1) -> Any:  # noqa: ARG002
            empty: tuple[Any, ...] = ()
            for item in empty:
                yield item

    async def fake_connect(_address: str) -> _EmptyTemporalClient:
        return _EmptyTemporalClient()

    monkeypatch.setattr(mod.TemporalClient, "connect", fake_connect)
    with pytest.raises(SystemExit, match="0 workflows"):
        await mod._check_temporal_encryption("127.0.0.1:18090")
    msg = await mod._check_temporal_encryption("127.0.0.1:18090", allow_no_workflows=True)
    assert "skipped" in msg
