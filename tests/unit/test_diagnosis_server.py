"""The diagnosis agent's A2A server: signed card, version header, input validation, task start."""

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import httpx
import pytest
from a2a.server.tasks import InMemoryTaskStore
from starlette.applications import Starlette

from a2a_mesh.diagnosis.runner import own_usage
from a2a_mesh.diagnosis.server import (
    SKILL,
    ServerSettings,
    agent_card,
    build_app,
    build_runtime,
)
from a2a_mesh.diagnosis.task_state import TaskRef
from a2a_mesh.diagnosis.workflow import workflow_id
from a2a_mesh.registry import AgentConfig, AgentRegistry, RegistryConfig
from a2a_mesh.security import generate_private_key_pem
from tests.support.cards import TestKey
from tests.support.graph import scenario

BASE = "http://diagnosis-agent:8080"


class RecordingStarter:
    def __init__(self) -> None:
        self.started: list[tuple[Mapping[str, Any], TaskRef]] = []

    async def start(self, request: Mapping[str, Any], task: TaskRef) -> str:
        self.started.append((request, task))
        return workflow_id(request["incident"]["incident_id"])


class FailingStarter:
    async def start(self, request: Mapping[str, Any], task: TaskRef) -> str:  # noqa: ARG002
        raise RuntimeError("boom with secret incident text")


def _app(key: TestKey, starter: Any) -> Starlette:
    card = key.sign(agent_card(BASE), jku=f"{BASE}/.well-known/jwks.json")
    return build_app(card, {"keys": [key.jwk]}, starter, InMemoryTaskStore())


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
    app = _app(key, FailingStarter())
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
async def test_an_incident_is_started_and_answered_as_working_at_once() -> None:
    starter = RecordingStarter()
    app = _app(TestKey(), starter)
    async with _client(app) as http:
        response = (await http.post("/", json=_send(_request(), "m-7"))).json()
        task = response["result"]["task"]
        body = {"jsonrpc": "2.0", "id": "2", "method": "GetTask", "params": {"id": task["id"]}}
        stored = (await http.post("/", json=body)).json()["result"]

    incident_id = _request()["incident"]["incident_id"]
    assert task["status"]["state"] == "TASK_STATE_WORKING"
    assert task["metadata"] == {"mesh.seq": 0, "mesh.workflow_id": workflow_id(incident_id)}
    assert stored["status"]["state"] == "TASK_STATE_WORKING"
    [(request, ref)] = starter.started
    assert request == _request()
    assert (ref["task_id"], ref["context_id"]) == (task["id"], task["contextId"])
    assert ref["message"] is not None
    assert ref["message"]["messageId"] == "m-7"


@pytest.mark.anyio
async def test_a_follow_up_message_to_a_running_task_starts_nothing() -> None:
    starter = RecordingStarter()
    app = _app(TestKey(), starter)
    async with _client(app) as http:
        task = (await http.post("/", json=_send(_request(), "m-1"))).json()["result"]["task"]
        follow = _send(_request(), "m-2")
        follow["params"]["message"]["taskId"] = task["id"]
        again = (await http.post("/", json=follow)).json()["result"]["task"]

    assert len(starter.started) == 1
    assert again["id"] == task["id"]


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
    starter = RecordingStarter()
    app = _app(TestKey(), starter)
    async with _client(app) as http:
        response = (await http.post("/", json=_send(data))).json()
    task = response["result"]["task"]
    assert task["status"]["state"] == "TASK_STATE_REJECTED"
    reason = task["status"]["message"]["parts"][0]["text"]
    assert reason.startswith("diagnose-incident-input.v1 rejected")
    assert "not an object" not in reason
    assert starter.started == []


@pytest.mark.anyio
@pytest.mark.parametrize("version", [None, "0.3", "2.0", "1.0<script>alert(1)</script>"])
async def test_requests_without_a2a_version_1_0_are_refused(version: str | None) -> None:
    app = _app(TestKey(), FailingStarter())
    async with _client(app, version=version) as http:
        response = (await http.post("/", json=_send(_request()))).json()
    assert response == {
        "jsonrpc": "2.0",
        "id": None,
        "error": {"code": -32009, "message": "A2A-Version 1.0 is required"},
    }


@pytest.mark.anyio
async def test_a_1_x_version_reaches_the_sdk() -> None:
    app = _app(TestKey(), FailingStarter())
    async with _client(app, version="1.0.1") as http:
        response = (await http.post("/", json=_send(_request()))).json()
    assert response["result"]["task"]["status"]["state"] == "TASK_STATE_FAILED"


@pytest.mark.anyio
async def test_a_failed_start_fails_the_task_without_leaking_details() -> None:
    app = _app(TestKey(), FailingStarter())
    async with _client(app) as http:
        response = (await http.post("/", json=_send(_request()))).json()
    task = response["result"]["task"]
    assert task["status"]["state"] == "TASK_STATE_FAILED"
    assert "secret" not in json.dumps(task)


@pytest.mark.anyio
async def test_cancel_is_not_supported_yet() -> None:
    app = _app(TestKey(), FailingStarter())
    body = {"jsonrpc": "2.0", "id": "2", "method": "CancelTask", "params": {"id": "missing"}}
    async with _client(app) as http:
        response = (await http.post("/", json=body)).json()
    assert "error" in response


def test_own_usage_sums_only_this_agent() -> None:
    usage = {"model": "fast", "input_tokens": 10, "output_tokens": 5, "cost_usd": 0.1}
    ledger = [
        {"step": "diagnose", "agent": "diagnosis-agent", "usage": usage},
        {"step": "delegate_drafts", "agent": "comms-agent", "usage": {**usage, "model": "m"}},
    ]
    assert own_usage(ledger) == usage
    assert own_usage(ledger[1:]) is None


def test_settings_require_a_signing_key_and_a_database_password() -> None:
    with pytest.raises(ValueError, match="MESH_AGENT_SIGNING_KEY_PATH"):
        ServerSettings.from_env({})
    with pytest.raises(ValueError, match="MESH_DIAGNOSIS_DB_PASSWORD"):
        ServerSettings.from_env({"MESH_AGENT_SIGNING_KEY_PATH": "/k.pem"})
    settings = ServerSettings.from_env(
        {"MESH_AGENT_SIGNING_KEY_PATH": "/k.pem", "PORT": "9000", "MESH_DIAGNOSIS_DB_PASSWORD": "p"}
    )
    assert (settings.public_url, settings.port) == ("http://diagnosis-agent:8080", 9000)


@pytest.mark.anyio
async def test_runtime_wires_card_temporal_and_store_from_the_environment(
    tmp_path: Path,
) -> None:
    key_path = tmp_path / "diagnosis-agent.pem"
    key_path.write_bytes(generate_private_key_pem())
    env = {
        "MESH_AGENT_SIGNING_KEY_PATH": str(key_path),
        "MESH_DIAGNOSIS_DB_URL": f"sqlite+aiosqlite:///{tmp_path}/tasks.db",
        "MESH_DIAGNOSIS_DB_PASSWORD": "unused-by-sqlite",
        "MESH_TEMPORAL_ADDRESS": "127.0.0.1:1",  # lazy: nothing connects while wiring
    }
    app, store = await build_runtime(ServerSettings.from_env(env))
    await store.initialize()
    async with _client(app) as http:
        card = (await http.get("/.well-known/agent-card.json")).json()
        jwks = (await http.get("/.well-known/jwks.json")).json()
    assert card["name"] == "diagnosis-agent"
    assert card["signatures"]
    assert jwks["keys"][0]["kid"]
