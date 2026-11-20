"""The diagnosis agent's A2A server: signed card, version header, input validation, artifacts."""

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import httpx
import pytest
from google.protobuf import json_format, struct_pb2
from starlette.applications import Starlette

from a2a_mesh.adapters.a2a_client import from_struct
from a2a_mesh.contracts import validate
from a2a_mesh.diagnosis.runner import IncidentResult, InProcessRunner, StepCallback, own_usage
from a2a_mesh.diagnosis.server import (
    SKILL,
    ServerSettings,
    agent_card,
    build_app,
    build_runtime,
)
from a2a_mesh.registry import AgentConfig, AgentRegistry, RegistryConfig
from a2a_mesh.security import generate_private_key_pem
from tests.support.cards import TestKey
from tests.support.fake_comms import FakeComms
from tests.support.graph import make_deps, scenario

BASE = "http://diagnosis-agent:8080"


class FailingRunner:
    async def run(self, request: Mapping[str, Any], on_step: StepCallback) -> IncidentResult:  # noqa: ARG002
        await on_step("gather_context")
        raise RuntimeError("boom with secret incident text")


def _app(key: TestKey, runner: Any) -> Starlette:
    card = key.sign(agent_card(BASE), jku=f"{BASE}/.well-known/jwks.json")
    return build_app(card, {"keys": [key.jwk]}, runner)


def _client(app: Starlette, *, version: str | None = "1.0") -> httpx.AsyncClient:
    headers = {"A2A-Version": version} if version else {}
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE, headers=headers)


def _send(data: Any, message_id: str = "m-1") -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": "1",
        "method": "SendMessage",
        "params": {
            "message": {
                "messageId": message_id,
                "role": "ROLE_USER",
                "parts": [{"data": data, "mediaType": "application/json"}],
                "metadata": {"mesh.skill": SKILL},
            }
        },
    }


def _request(name: str = "renfe-r1-infrastructure") -> dict[str, Any]:
    return {"incident": scenario(name)["incident"], "requested_by": "tests"}


@pytest.mark.anyio
async def test_the_signed_card_verifies_against_its_pinned_key() -> None:
    key = TestKey()
    app = _app(key, FailingRunner())
    config = RegistryConfig(
        (
            AgentConfig(
                "diagnosis-agent", BASE, f"{BASE}/.well-known/jwks.json", frozenset({SKILL})
            ),
        ),
        cache_ttl_seconds=60,
    )
    async with _client(app) as http:
        endpoint = await AgentRegistry(
            config, {"diagnosis-agent": frozenset({key.kid})}, http
        ).resolve(SKILL)
        health = await http.get("/healthz")
    assert endpoint.url == f"{BASE}/"
    assert endpoint.skills == {SKILL}
    assert health.json() == {"status": "ok"}


@pytest.mark.anyio
async def test_an_incident_completes_with_one_artifact_per_contract() -> None:
    key, comms = TestKey(), FakeComms()
    app = _app(key, InProcessRunner(make_deps(comms)))
    async with _client(app) as http:
        response = (await http.post("/", json=_send(_request()))).json()
    task = response["result"]["task"]
    assert task["status"]["state"] == "TASK_STATE_COMPLETED"
    artifacts = [(a["name"], a["metadata"]["mesh.contract"]) for a in task["artifacts"]]
    assert artifacts == [
        ("diagnosis", "diagnosis.v1"),
        ("action-plan", "action-plan.v1"),
        ("notice-draft-ca", "notice-draft.v1"),
        ("notice-draft-es", "notice-draft.v1"),
        ("incident-report", "incident-report.v1"),
    ]
    for artifact in task["artifacts"]:
        value = json.loads(json.dumps(artifact["parts"][0]["data"]))
        value = _integral(value)
        validate(artifact["metadata"]["mesh.contract"], value)
    usage = _integral(task["metadata"]["mesh.usage"])
    validate("usage.v1", usage)
    assert usage["input_tokens"] == 1850 + 2600 + 3100 + 2400
    assert comms.headers[0]["a2a-version"] == "1.0"


def _integral(value: Any) -> Any:
    return from_struct(json_format.ParseDict(value, struct_pb2.Value()))


@pytest.mark.anyio
@pytest.mark.parametrize(
    "data",
    [
        {"incident": {"incident_id": "x"}, "requested_by": "tests"},
        {**_request(), "requested_by": ""},
        "not an object",
    ],
)
async def test_invalid_input_is_rejected_without_echoing_it(data: Any) -> None:
    app = _app(TestKey(), FailingRunner())
    async with _client(app) as http:
        response = (await http.post("/", json=_send(data))).json()
    task = response["result"]["task"]
    assert task["status"]["state"] == "TASK_STATE_REJECTED"
    reason = task["status"]["message"]["parts"][0]["text"]
    assert reason.startswith("diagnose-incident-input.v1 rejected")
    assert "not an object" not in reason


@pytest.mark.anyio
@pytest.mark.parametrize("version", [None, "0.3", "2.0", "1.0<script>alert(1)</script>"])
async def test_requests_without_a2a_version_1_0_are_refused(version: str | None) -> None:
    app = _app(TestKey(), FailingRunner())
    async with _client(app, version=version) as http:
        response = (await http.post("/", json=_send(_request()))).json()
    assert response == {
        "jsonrpc": "2.0",
        "id": None,
        "error": {"code": -32009, "message": "A2A-Version 1.0 is required"},
    }


@pytest.mark.anyio
async def test_a_1_x_version_reaches_the_sdk() -> None:
    app = _app(TestKey(), FailingRunner())
    async with _client(app, version="1.0.1") as http:
        response = (await http.post("/", json=_send(_request()))).json()
    assert response["result"]["task"]["status"]["state"] == "TASK_STATE_FAILED"


@pytest.mark.anyio
async def test_a_crashing_run_fails_the_task_without_leaking_details() -> None:
    app = _app(TestKey(), FailingRunner())
    async with _client(app) as http:
        response = (await http.post("/", json=_send(_request()))).json()
    task = response["result"]["task"]
    assert task["status"]["state"] == "TASK_STATE_FAILED"
    assert "secret" not in json.dumps(task)


@pytest.mark.anyio
async def test_cancel_is_not_supported_yet() -> None:
    app = _app(TestKey(), FailingRunner())
    body = {"jsonrpc": "2.0", "id": "2", "method": "CancelTask", "params": {"id": "missing"}}
    async with _client(app) as http:
        response = (await http.post("/", json=body)).json()
    assert "error" in response


def test_own_usage_sums_only_this_agent() -> None:
    usage = {"model": "m", "input_tokens": 10, "output_tokens": 5, "cost_usd": 0.1}
    ledger = [
        {"step": "diagnose", "agent": "diagnosis-agent", "usage": usage},
        {"step": "delegate_drafts", "agent": "comms-agent", "usage": usage},
    ]
    assert own_usage(ledger, "fast") == {
        "model": "fast",
        "input_tokens": 10,
        "output_tokens": 5,
        "cost_usd": 0.1,
    }
    assert own_usage(ledger[1:], "fast") is None


def test_settings_require_a_signing_key() -> None:
    with pytest.raises(ValueError, match="MESH_AGENT_SIGNING_KEY_PATH"):
        ServerSettings.from_env({})
    settings = ServerSettings.from_env({"MESH_AGENT_SIGNING_KEY_PATH": "/k.pem", "PORT": "9000"})
    assert (settings.public_url, settings.mcp_url, settings.port) == (
        "http://diagnosis-agent:8080",
        "http://mesh-tools:8080/mcp",
        9000,
    )


@pytest.mark.anyio
async def test_runtime_wires_everything_from_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key_path = tmp_path / "diagnosis-agent.pem"
    key_path.write_bytes(generate_private_key_pem())
    trust = tmp_path / "trust.json"
    trust.write_text(json.dumps({"comms-agent": []}), encoding="utf-8")
    monkeypatch.setenv("MESH_TRUST_FILE", str(trust))
    monkeypatch.setenv("MESH_LLM_PROVIDER", "fake")
    monkeypatch.setenv("MESH_ENV", "test")
    app = build_runtime(ServerSettings(BASE, key_path, "http://mesh-tools:8080/mcp", 8080))
    async with _client(app) as http:
        card = (await http.get("/.well-known/agent-card.json")).json()
        jwks = (await http.get("/.well-known/jwks.json")).json()
    assert card["name"] == "diagnosis-agent"
    assert card["signatures"]
    assert jwks["keys"][0]["kid"]


def test_production_refuses_the_fake_llm_at_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key_path = tmp_path / "diagnosis-agent.pem"
    key_path.write_bytes(generate_private_key_pem())
    monkeypatch.delenv("MESH_ENV", raising=False)
    monkeypatch.setenv("MESH_LLM_PROVIDER", "fake")
    with pytest.raises(
        ValueError, match="MESH_LLM_PROVIDER=fake is refused when MESH_ENV is production"
    ):
        build_runtime(ServerSettings(BASE, key_path, "http://mesh-tools:8080/mcp", 8080))
