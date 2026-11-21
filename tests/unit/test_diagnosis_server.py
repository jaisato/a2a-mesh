"""The diagnosis agent's A2A server: signed card, version header, input validation, task start."""

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import httpx
import pytest
from a2a.server.context import ServerCallContext
from a2a.server.tasks import InMemoryTaskStore
from a2a.types import Task, TaskState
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
from a2a_mesh.diagnosis.temporal_runner import ReviewRefused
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
    assert ref == {"task_id": task["id"], "context_id": task["contextId"], "owner": ""}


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
    store = InMemoryTaskStore()
    await _waiting_task(store, workflow="incident-1")
    key = TestKey()
    card = key.sign(agent_card(BASE), jku=f"{BASE}/.well-known/jwks.json")
    app = build_app(card, {"keys": [key.jwk]}, ReviewingStarter(), store)
    async with _client(app) as http:
        missing = (
            await http.post(
                "/",
                json={
                    "jsonrpc": "2.0",
                    "id": "2",
                    "method": "CancelTask",
                    "params": {"id": "nope"},
                },
            )
        ).json()
        existing = (
            await http.post(
                "/",
                json={
                    "jsonrpc": "2.0",
                    "id": "3",
                    "method": "CancelTask",
                    "params": {"id": "task-r"},
                },
            )
        ).json()
    assert missing["error"]["code"] == -32001
    assert existing["error"]["code"] == -32004
    stored = await store.get("task-r", ServerCallContext())
    assert stored is not None
    assert stored.status.state == TaskState.TASK_STATE_INPUT_REQUIRED


def test_own_usage_sums_only_this_agent() -> None:
    usage = {"model": "fast", "input_tokens": 10, "output_tokens": 5, "cost_usd": 0.1}
    ledger = [
        {"step": "diagnose", "agent": "diagnosis-agent", "usage": usage},
        {"step": "delegate_drafts", "agent": "comms-agent", "usage": {**usage, "model": "m"}},
    ]
    assert own_usage(ledger) == usage
    assert own_usage(ledger[1:]) is None


def test_settings_require_a_signing_key_and_a_database_password() -> None:
    from a2a_mesh.security import ProductionGuardError

    with pytest.raises(ValueError, match="MESH_AGENT_SIGNING_KEY_PATH"):
        ServerSettings.from_env({})
    with pytest.raises(ValueError, match="MESH_AUTH_ISSUER"):
        ServerSettings.from_env({"MESH_AGENT_SIGNING_KEY_PATH": "/k.pem"})
    with pytest.raises(ValueError, match="MESH_AUTH_JWKS_URL"):
        ServerSettings.from_env(
            {
                "MESH_AGENT_SIGNING_KEY_PATH": "/k.pem",
                "MESH_AUTH_ISSUER": "https://auth.mesh.jasato.com/realms/mesh",
            }
        )
    with pytest.raises(ProductionGuardError, match="MESH_AUTH_DISABLED"):
        ServerSettings.from_env(
            {
                "MESH_AGENT_SIGNING_KEY_PATH": "/k.pem",
                "MESH_AUTH_DISABLED": "true",
                "MESH_DIAGNOSIS_DB_PASSWORD": "p",
            }
        )
    with pytest.raises(ValueError, match="MESH_DIAGNOSIS_DB_PASSWORD"):
        ServerSettings.from_env(
            {
                "MESH_ENV": "test",
                "MESH_AGENT_SIGNING_KEY_PATH": "/k.pem",
                "MESH_AUTH_DISABLED": "true",
            }
        )
    with pytest.raises(ValueError, match="MESH_TEMPORAL_CODEC_KEY"):
        ServerSettings.from_env(
            {
                "MESH_AGENT_SIGNING_KEY_PATH": "/k.pem",
                "MESH_AUTH_ISSUER": "https://auth.mesh.jasato.com/realms/mesh",
                "MESH_AUTH_JWKS_URL": "http://keycloak:8080/realms/mesh/protocol/openid-connect/certs",
                "MESH_DIAGNOSIS_DB_PASSWORD": "p",
            }
        )
    settings = ServerSettings.from_env(
        {
            "MESH_AGENT_SIGNING_KEY_PATH": "/k.pem",
            "PORT": "9000",
            "MESH_DIAGNOSIS_DB_PASSWORD": "p",
            "MESH_AUTH_ISSUER": "https://auth.mesh.jasato.com/realms/mesh",
            "MESH_AUTH_JWKS_URL": "http://keycloak:8080/realms/mesh/protocol/openid-connect/certs",
            "MESH_TEMPORAL_CODEC_KEY": "a" * 64,
        }
    )
    assert (settings.public_url, settings.port) == ("http://diagnosis-agent:8080", 9000)
    assert settings.auth_disabled is False
    assert settings.backends.payload_codec is not None


@pytest.mark.anyio
async def test_runtime_wires_card_temporal_and_store_from_the_environment(
    tmp_path: Path,
) -> None:
    key_path = tmp_path / "diagnosis-agent.pem"
    key_path.write_bytes(generate_private_key_pem())
    env = {
        "MESH_ENV": "test",
        "MESH_AGENT_SIGNING_KEY_PATH": str(key_path),
        "MESH_DIAGNOSIS_DB_URL": f"sqlite+aiosqlite:///{tmp_path}/tasks.db",
        "MESH_DIAGNOSIS_DB_PASSWORD": "unused-by-sqlite",
        "MESH_TEMPORAL_ADDRESS": "127.0.0.1:1",  # lazy: nothing connects while wiring
        "MESH_AUTH_ISSUER": "https://auth.mesh.jasato.com/realms/mesh",
        "MESH_AUTH_JWKS_URL": "http://keycloak:8080/realms/mesh/protocol/openid-connect/certs",
    }
    app, store = await build_runtime(ServerSettings.from_env(env))
    try:
        await store.initialize()
        async with _client(app) as http:
            card = (await http.get("/.well-known/agent-card.json")).json()
            jwks = (await http.get("/.well-known/jwks.json")).json()
            unauth = await http.post("/", json=_send(_request()))
        assert card["name"] == "diagnosis-agent"
        assert card["signatures"]
        assert "oauth2" in card["securitySchemes"]
        assert card["securityRequirements"]
        assert jwks["keys"][0]["kid"]
        assert unauth.status_code == 401
        assert unauth.headers["www-authenticate"] == 'Bearer realm="a2a-mesh"'
        assert unauth.json()["code"] == "missing_bearer"
    finally:
        await store.engine.dispose()


class ReviewingStarter(RecordingStarter):
    """Records the reviews it is handed; ``refusal`` makes it refuse them with that code."""

    def __init__(self, refusal: str | None = None) -> None:
        super().__init__()
        self.reviews: list[tuple[str, Mapping[str, Any]]] = []
        self.refusal = refusal

    async def review(self, wid: str, submission: Mapping[str, Any]) -> dict[str, Any]:
        self.reviews.append((wid, submission))
        if self.refusal is not None:
            raise ReviewRefused(self.refusal)
        return {"review_id": submission["review_id"], "decided": [], "undecided": []}


async def _waiting_task(
    store: InMemoryTaskStore,
    *,
    workflow: str | None,
    state: "TaskState" = TaskState.TASK_STATE_INPUT_REQUIRED,
) -> Task:
    task = Task(id="task-r", context_id="ctx-r")
    task.status.state = state
    if workflow is not None:
        task.metadata.update({"mesh.workflow_id": workflow})
    await store.save(task, ServerCallContext())
    return task


def _reply(data: Any) -> dict[str, Any]:
    body = _send(data, "m-r")
    body["params"]["message"] |= {"taskId": "task-r", "contextId": "ctx-r"}
    return body


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("data", "workflow", "refusal", "code"),
    [
        ("a text, not an object", "incident-1", None, "submission_malformed"),
        ({"review_id": "rev-1-1", "decisions": []}, None, None, "review_closed"),
        (
            {"review_id": "rev-1-1", "decisions": []},
            "incident-1",
            "approval_payload",
            "approval_payload",
        ),
    ],
)
async def test_a_refused_review_is_an_invalid_params_error_with_its_code_only(
    data: Any, workflow: str | None, refusal: str | None, code: str
) -> None:
    store, starter, key = InMemoryTaskStore(), ReviewingStarter(refusal), TestKey()
    await _waiting_task(store, workflow=workflow)
    card = key.sign(agent_card(BASE), jku=f"{BASE}/.well-known/jwks.json")
    async with _client(build_app(card, {"keys": [key.jwk]}, starter, store)) as http:
        error = (await http.post("/", json=_reply(data))).json()["error"]
        stored = await store.get("task-r", ServerCallContext())
    assert (error["code"], error["message"]) == (-32602, code)
    assert [detail["reason"] for detail in error["data"]] == ["INVALID_PARAMS"]  # nothing echoed
    assert stored is not None
    assert stored.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
    assert not stored.history  # the submission, approvals and all, is never kept


@pytest.mark.anyio
async def test_an_accepted_review_answers_with_the_task() -> None:
    store, starter, key = InMemoryTaskStore(), ReviewingStarter(), TestKey()
    await _waiting_task(store, workflow="incident-1")
    card = key.sign(agent_card(BASE), jku=f"{BASE}/.well-known/jwks.json")
    submission = {"review_id": "rev-1-1", "decisions": []}
    async with _client(build_app(card, {"keys": [key.jwk]}, starter, store)) as http:
        task = (await http.post("/", json=_reply(submission))).json()["result"]["task"]
    assert task["id"] == "task-r"
    assert starter.reviews == [("incident-1", submission)]
    assert starter.started == []


@pytest.mark.anyio
async def test_a_review_sent_while_the_run_applies_another_still_reaches_the_update() -> None:
    """A task is ``working`` while approved side effects run: the review must not be dropped."""
    store, starter, key = InMemoryTaskStore(), ReviewingStarter(), TestKey()
    await _waiting_task(store, workflow="incident-1", state=TaskState.TASK_STATE_WORKING)
    card = key.sign(agent_card(BASE), jku=f"{BASE}/.well-known/jwks.json")
    submission = {"review_id": "rev-1-1", "decisions": []}
    async with _client(build_app(card, {"keys": [key.jwk]}, starter, store)) as http:
        task = (await http.post("/", json=_reply(submission))).json()["result"]["task"]
    assert task["status"]["state"] == "TASK_STATE_WORKING"
    assert starter.reviews == [("incident-1", submission)]


@pytest.mark.anyio
async def test_a_malformed_review_without_review_id_on_a_working_task_is_refused() -> None:
    store, starter, key = InMemoryTaskStore(), ReviewingStarter("submission_malformed"), TestKey()
    await _waiting_task(store, workflow="incident-1", state=TaskState.TASK_STATE_WORKING)
    card = key.sign(agent_card(BASE), jku=f"{BASE}/.well-known/jwks.json")
    async with _client(build_app(card, {"keys": [key.jwk]}, starter, store)) as http:
        answer = (await http.post("/", json=_reply({"decisions": []}))).json()
    assert (answer["error"]["code"], answer["error"]["message"]) == (-32602, "submission_malformed")
    assert starter.reviews == [("incident-1", {"decisions": []})]


@pytest.mark.anyio
async def test_a_review_of_a_finished_task_is_refused_and_never_answered_as_done() -> None:
    store, starter, key = InMemoryTaskStore(), ReviewingStarter(), TestKey()
    await _waiting_task(store, workflow="incident-1", state=TaskState.TASK_STATE_COMPLETED)
    card = key.sign(agent_card(BASE), jku=f"{BASE}/.well-known/jwks.json")
    async with _client(build_app(card, {"keys": [key.jwk]}, starter, store)) as http:
        answer = (await http.post("/", json=_reply({"review_id": "rev-1-1"}))).json()
    assert (answer["error"]["code"], answer["error"]["message"]) == (-32602, "review_closed")
    assert starter.reviews == []


@pytest.mark.anyio
async def test_list_tasks_supports_status_filter_and_pagination(tmp_path: Path) -> None:
    from sqlalchemy.ext.asyncio import create_async_engine

    from a2a_mesh.diagnosis.task_state import TaskStateStore, publish_update

    store = TaskStateStore(create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/list.db"))
    try:
        await store.initialize()
        await publish_update(
            store,
            {
                "tasks": [{"task_id": "t-1", "context_id": "c-1", "owner": ""}],
                "seq": 1,
                "state": "working",
                "text": "diagnose finished",
                "at": "2026-11-21T10:00:00+00:00",
                "workflow_id": "incident-1",
            },
        )
        await publish_update(
            store,
            {
                "tasks": [{"task_id": "t-2", "context_id": "c-2", "owner": ""}],
                "seq": 2,
                "state": "input-required",
                "text": "awaiting human review",
                "at": "2026-11-21T10:01:00+00:00",
                "workflow_id": "incident-2",
            },
        )
        await publish_update(
            store,
            {
                "tasks": [{"task_id": "t-3", "context_id": "c-3", "owner": ""}],
                "seq": 3,
                "state": "completed",
                "text": None,
                "at": "2026-11-21T10:02:00+00:00",
                "workflow_id": "incident-3",
            },
        )
        key = TestKey()
        card = key.sign(agent_card(BASE), jku=f"{BASE}/.well-known/jwks.json")
        app = build_app(card, {"keys": [key.jwk]}, ReviewingStarter(), store)
        async with _client(app) as http:
            page1 = (
                await http.post(
                    "/",
                    json={
                        "jsonrpc": "2.0",
                        "id": "l1",
                        "method": "ListTasks",
                        "params": {"pageSize": 2, "includeArtifacts": True},
                    },
                )
            ).json()["result"]
            page2 = (
                await http.post(
                    "/",
                    json={
                        "jsonrpc": "2.0",
                        "id": "l2",
                        "method": "ListTasks",
                        "params": {"pageSize": 2, "pageToken": page1["nextPageToken"]},
                    },
                )
            ).json()["result"]
            waiting = (
                await http.post(
                    "/",
                    json={
                        "jsonrpc": "2.0",
                        "id": "l3",
                        "method": "ListTasks",
                        "params": {"status": "TASK_STATE_INPUT_REQUIRED"},
                    },
                )
            ).json()["result"]
        assert page1["totalSize"] == 3
        assert [t["id"] for t in page1["tasks"]] == ["t-3", "t-2"]
        assert page1["nextPageToken"]
        assert [t["id"] for t in page2["tasks"]] == ["t-1"]
        assert not page2["nextPageToken"]
        assert waiting["totalSize"] == 1
        assert [t["id"] for t in waiting["tasks"]] == ["t-2"]
    finally:
        await store.engine.dispose()


@pytest.mark.anyio
async def test_bearer_auth_scopes_and_task_ownership_isolation(tmp_path: Path) -> None:
    import time

    import jwt
    from cryptography.hazmat.primitives.asymmetric import rsa
    from sqlalchemy.ext.asyncio import create_async_engine

    from a2a_mesh.diagnosis.task_state import TaskStateStore, publish_update
    from a2a_mesh.security import BearerTokenVerifier

    issuer = "https://auth.mesh.jasato.com/realms/mesh"
    jwks_url = f"{issuer}/protocol/openid-connect/certs"
    rsa_priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(rsa_priv.public_key()))
    jwk["kid"] = "kc-k1"
    jwk["use"] = "sig"
    jwk["alg"] = "RS256"

    def mint(
        *,
        sub: str,
        scope: str,
        aud: str = "diagnosis-agent",
        exp_offset: int = 300,
    ) -> str:
        now = int(time.time())
        return str(
            jwt.encode(
                {
                    "iss": issuer,
                    "sub": sub,
                    "azp": sub,
                    "aud": aud,
                    "scope": scope,
                    "iat": now - 5,
                    "exp": now + exp_offset,
                },
                rsa_priv,
                algorithm="RS256",
                headers={"kid": "kc-k1"},
            )
        )

    verifier = BearerTokenVerifier(
        jwks_url,
        issuer,
        "diagnosis-agent",
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"keys": [jwk]})),
    )
    store = TaskStateStore(create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/auth.db"))
    starter = ReviewingStarter()
    key = TestKey()
    card = key.sign(agent_card(BASE), jku=f"{BASE}/.well-known/jwks.json")
    app = build_app(card, {"keys": [key.jwk]}, starter, store, verifier=verifier)

    try:
        await store.initialize()
        async with _client(app) as http:
            # Public endpoints need no bearer token.
            assert (await http.get("/.well-known/agent-card.json")).status_code == 200
            assert (await http.get("/.well-known/jwks.json")).status_code == 200
            assert (await http.get("/healthz")).status_code == 200

            # Missing bearer -> 401.
            r_unauth = await http.post("/", json=_send(_request()))
            assert r_unauth.status_code == 401
            assert r_unauth.json()["code"] == "missing_bearer"

            # Wrong audience -> 401.
            wrong_aud = mint(sub="worker", scope="a2a:draft_notice", aud="comms-agent")
            r_aud = await http.post(
                "/", json=_send(_request()), headers={"Authorization": f"Bearer {wrong_aud}"}
            )
            assert r_aud.status_code == 401
            assert r_aud.json()["code"] == "invalid_audience"

            # Expired token -> 401.
            expired = mint(sub="intake", scope="a2a:diagnose_incident", exp_offset=-120)
            r_exp = await http.post(
                "/", json=_send(_request()), headers={"Authorization": f"Bearer {expired}"}
            )
            assert r_exp.status_code == 401
            assert r_exp.json()["code"] == "token_expired"

            # Missing A2A-Version with valid bearer -> -32009 JSON-RPC error.
            intake_tok = mint(sub="intake-svc", scope="a2a:diagnose_incident")
            async with _client(app, version=None) as no_ver:
                r_ver = await no_ver.post(
                    "/", json=_send(_request()), headers={"Authorization": f"Bearer {intake_tok}"}
                )
            assert r_ver.json()["error"]["code"] == -32009

            # Intake (a2a:diagnose_incident) starts incident A -> owner == "intake-svc".
            r_a = await http.post(
                "/",
                json=_send(_request(), "m-a"),
                headers={"Authorization": f"Bearer {intake_tok}"},
            )
            assert r_a.status_code == 200
            task_a = r_a.json()["result"]["task"]
            assert starter.started[-1][1]["owner"] == "intake-svc"

            # Second caller (other-svc) starts incident B -> owner == "other-svc".
            other_tok = mint(sub="other-svc", scope="a2a:diagnose_incident")
            r_b = await http.post(
                "/", json=_send(_request(), "m-b"), headers={"Authorization": f"Bearer {other_tok}"}
            )
            task_b = r_b.json()["result"]["task"]
            assert starter.started[-1][1]["owner"] == "other-svc"

            # Cross-caller isolation: intake-svc cannot read or list other-svc's task B.
            get_b_as_intake = await http.post(
                "/",
                json={
                    "jsonrpc": "2.0",
                    "id": "g1",
                    "method": "GetTask",
                    "params": {"id": task_b["id"]},
                },
                headers={"Authorization": f"Bearer {intake_tok}"},
            )
            assert get_b_as_intake.json()["error"]["code"] == -32001

            list_as_intake = await http.post(
                "/",
                json={"jsonrpc": "2.0", "id": "l1", "method": "ListTasks", "params": {}},
                headers={"Authorization": f"Bearer {intake_tok}"},
            )
            assert [t["id"] for t in list_as_intake.json()["result"]["tasks"]] == [task_a["id"]]

            # Scope enforcement: intake-svc CANNOT submit a review (requires a2a:review_incident).
            review_msg = _send({"review_id": "rev-1", "decisions": []}, "m-rev")
            review_msg["params"]["message"] |= {
                "taskId": task_a["id"],
                "contextId": task_a["contextId"],
            }
            r_rev_denied = await http.post(
                "/", json=review_msg, headers={"Authorization": f"Bearer {intake_tok}"}
            )
            assert r_rev_denied.status_code == 403
            assert r_rev_denied.headers["www-authenticate"] == 'Bearer error="insufficient_scope"'
            assert r_rev_denied.json()["code"] == "insufficient_scope"

            # Reviewer-only token CANNOT start a new incident even with a review_id-shaped part
            # (P1-4: 2-part payload without taskId must require a2a:diagnose_incident).
            reviewer_tok = mint(sub="console-svc", scope="a2a:review_incident")
            r_start_denied = await http.post(
                "/",
                json=_send(_request(), "m-c"),
                headers={"Authorization": f"Bearer {reviewer_tok}"},
            )
            assert r_start_denied.status_code == 403
            assert r_start_denied.json()["code"] == "insufficient_scope"

            two_part_bypass = {
                "jsonrpc": "2.0",
                "id": "bypass-1",
                "method": "SendMessage",
                "params": {
                    "message": {
                        "messageId": "m-bypass",
                        "role": "ROLE_USER",
                        "parts": [
                            {"data": _request(), "mediaType": "application/json"},
                            {"data": {"review_id": "fake"}, "mediaType": "application/json"},
                        ],
                        "metadata": {"mesh.skill": SKILL},
                    }
                },
            }
            r_bypass_denied = await http.post(
                "/", json=two_part_bypass, headers={"Authorization": f"Bearer {reviewer_tok}"}
            )
            assert r_bypass_denied.status_code == 403
            assert r_bypass_denied.json()["code"] == "insufficient_scope"

            # P2-1: snake_case task_id follow-up still requires a2a:review_incident.
            snake_review = _send({"review_id": "rev-1", "decisions": []}, "m-snake")
            snake_review["params"]["message"]["task_id"] = task_a["id"]
            r_snake_denied = await http.post(
                "/", json=snake_review, headers={"Authorization": f"Bearer {intake_tok}"}
            )
            assert r_snake_denied.status_code == 403
            assert r_snake_denied.json()["code"] == "insufficient_scope"

            # Malformed or non-object JSON fails closed with HTTP 400 RFC 9457.
            r_bad_json = await http.post(
                "/",
                content=b"{broken",
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {intake_tok}",
                },
            )
            assert r_bad_json.status_code == 400
            assert r_bad_json.headers["content-type"] == "application/problem+json"
            r_batch = await http.post(
                "/",
                json=[_send(_request(), "m-batch")],
                headers={"Authorization": f"Bearer {intake_tok}"},
            )
            assert r_batch.status_code == 400

            # P2-3: Oversized payload (> 256 KiB) fails closed with HTTP 413 RFC 9457.
            r_huge = await http.post(
                "/",
                content=b"{" + b" " * (256 * 1024 + 16) + b"}",
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {intake_tok}",
                },
            )
            assert r_huge.status_code == 413
            assert r_huge.headers["content-type"] == "application/problem+json"

            # P2-2: CancelTask on another caller's task returns -32001; on own/reviewer returns
            # -32004 without mutating state or ownership.
            r_cancel_cross = await http.post(
                "/",
                json={
                    "jsonrpc": "2.0",
                    "id": "c1",
                    "method": "CancelTask",
                    "params": {"id": task_b["id"]},
                },
                headers={"Authorization": f"Bearer {intake_tok}"},
            )
            assert r_cancel_cross.json()["error"]["code"] == -32001
            r_cancel_rev = await http.post(
                "/",
                json={
                    "jsonrpc": "2.0",
                    "id": "c2",
                    "method": "CancelTask",
                    "params": {"id": task_a["id"]},
                },
                headers={"Authorization": f"Bearer {reviewer_tok}"},
            )
            assert r_cancel_rev.json()["error"]["code"] == -32004
            # Original owner intake-svc still owns and reads task_a!
            r_own_after_cancel = await http.post(
                "/",
                json={
                    "jsonrpc": "2.0",
                    "id": "g-own",
                    "method": "GetTask",
                    "params": {"id": task_a["id"]},
                },
                headers={"Authorization": f"Bearer {intake_tok}"},
            )
            assert r_own_after_cancel.json()["result"]["id"] == task_a["id"]

            # Console reviewer sees ALL tasks across owners and can review intake-svc's task A!
            list_as_reviewer = await http.post(
                "/",
                json={"jsonrpc": "2.0", "id": "l2", "method": "ListTasks", "params": {}},
                headers={"Authorization": f"Bearer {reviewer_tok}"},
            )
            assert {t["id"] for t in list_as_reviewer.json()["result"]["tasks"]} == {
                task_a["id"],
                task_b["id"],
            }
            await publish_update(
                store,
                {
                    "tasks": [
                        {
                            "task_id": task_a["id"],
                            "context_id": task_a["contextId"],
                            "owner": "intake-svc",
                        }
                    ],
                    "seq": 2,
                    "state": "input-required",
                    "text": "awaiting review",
                    "at": "2026-11-21T10:05:00+00:00",
                    "workflow_id": "incident-r1",
                },
            )
            r_rev_ok = await http.post(
                "/", json=review_msg, headers={"Authorization": f"Bearer {reviewer_tok}"}
            )
            assert r_rev_ok.status_code == 200
            assert r_rev_ok.json()["result"]["task"]["id"] == task_a["id"]
            assert starter.reviews == [("incident-r1", {"review_id": "rev-1", "decisions": []})]
    finally:
        await verifier.aclose()
        await store.engine.dispose()


@pytest.mark.anyio
async def test_handler_and_executor_enforce_scopes_in_depth() -> None:
    from a2a.server.agent_execution import RequestContext
    from a2a.server.events import EventQueue
    from a2a.types import Message, Part, Role, SendMessageRequest
    from a2a.utils.errors import InvalidParamsError

    from a2a_mesh.adapters.a2a_client import to_value
    from a2a_mesh.diagnosis.server import (
        SCOPE_DIAGNOSE,
        SCOPE_REVIEW,
        DiagnosisExecutor,
        DiagnosisRequestHandler,
    )
    from a2a_mesh.security import AuthenticatedCaller

    store = InMemoryTaskStore()
    await _waiting_task(store, workflow="incident-1")
    starter = ReviewingStarter()
    key = TestKey()
    card = key.sign(agent_card(BASE), jku=f"{BASE}/.well-known/jwks.json")
    handler = DiagnosisRequestHandler(starter, store, card)

    # Diagnose-only caller calling _dispatch_message directly with a review -> InvalidParamsError.
    diag_ctx = ServerCallContext(
        state={"caller": AuthenticatedCaller("intake", "intake", frozenset({SCOPE_DIAGNOSE}))}
    )
    review_req = SendMessageRequest(
        message=Message(
            message_id="m-dir-rev",
            task_id="task-r",
            context_id="ctx-r",
            role=Role.ROLE_USER,
            parts=[Part(data=to_value({"review_id": "rev-1", "decisions": []}))],
        )
    )
    with pytest.raises(InvalidParamsError, match="insufficient_scope"):
        await handler._dispatch_message(review_req, diag_ctx)

    # Review-only caller calling _dispatch_message directly for a new incident -> refused.
    rev_ctx = ServerCallContext(
        state={"caller": AuthenticatedCaller("console", "console", frozenset({SCOPE_REVIEW}))}
    )
    new_req = SendMessageRequest(
        message=Message(
            message_id="m-dir-new",
            role=Role.ROLE_USER,
            parts=[Part(data=to_value(_request()))],
        )
    )
    with pytest.raises(InvalidParamsError, match="insufficient_scope"):
        await handler._dispatch_message(new_req, rev_ctx)

    # Review-only caller invoking DiagnosisExecutor.execute directly -> rejected, nothing started.
    class _RecordingQueue(EventQueue):
        def __init__(self) -> None:
            self.events: list[Any] = []

        async def enqueue_event(self, event: Any) -> None:
            self.events.append(event)

    queue = _RecordingQueue()
    req_ctx = RequestContext(
        request=new_req, task_id="t-dir", context_id="c-dir", call_context=rev_ctx
    )
    await DiagnosisExecutor(starter).execute(req_ctx, queue)
    assert starter.started == []
    assert queue.events[-1].status.state == TaskState.TASK_STATE_REJECTED


@pytest.mark.anyio
async def test_conformance_scenarios_work_in_test_and_are_refused_in_production() -> None:
    from a2a_mesh.diagnosis.settings import Backends
    from a2a_mesh.security import ProductionGuardError

    with pytest.raises(ProductionGuardError, match="MESH_A2A_CONFORMANCE_SCENARIOS"):
        ServerSettings.from_env(
            {
                "MESH_AGENT_SIGNING_KEY_PATH": "/k.pem",
                "MESH_DIAGNOSIS_DB_PASSWORD": "p",
                "MESH_AUTH_ISSUER": "https://auth.mesh.jasato.com/realms/mesh",
                "MESH_AUTH_JWKS_URL": "http://keycloak:8080/realms/mesh/protocol/openid-connect/certs",
                "MESH_TEMPORAL_CODEC_KEY": "a" * 64,
                "MESH_A2A_CONFORMANCE_SCENARIOS": "true",
            }
        )

    dummy_backends = Backends(
        temporal_address="localhost:7233",
        temporal_namespace="default",
        db_url="sqlite+aiosqlite:///:memory:",
        db_password="p",
    )
    with pytest.raises(ProductionGuardError, match="MESH_A2A_CONFORMANCE_SCENARIOS"):
        ServerSettings(
            "http://diagnosis:8080", Path("/k.pem"), 8080, dummy_backends, conformance=True
        )
    with pytest.raises(ProductionGuardError, match="MESH_AUTH_DISABLED"):
        ServerSettings(
            "http://diagnosis:8080", Path("/k.pem"), 8080, dummy_backends, auth_disabled=True
        )

    store, starter, key = InMemoryTaskStore(), ReviewingStarter(), TestKey()
    card = key.sign(agent_card(BASE), jku=f"{BASE}/.well-known/jwks.json")
    app = build_app(card, {"keys": [key.jwk]}, starter, store, conformance=True)
    async with _client(app) as http:
        for mid, expected_state in (
            ("tck-complete-task-1", "TASK_STATE_COMPLETED"),
            ("tck-artifact-text-1", "TASK_STATE_COMPLETED"),
            ("tck-artifact-file-url-1", "TASK_STATE_COMPLETED"),
            ("tck-artifact-file-1", "TASK_STATE_COMPLETED"),
            ("tck-artifact-data-1", "TASK_STATE_COMPLETED"),
        ):
            res = (await http.post("/", json=_send({"unused": 1}, mid))).json()
            assert res["result"]["task"]["status"]["state"] == expected_state

        msg_res = (await http.post("/", json=_send({"unused": 1}, "tck-message-response-1"))).json()
        assert msg_res["result"]["message"]["parts"][0]["text"] == "Direct message response"

        rej_res = (await http.post("/", json=_send({"unused": 1}, "tck-reject-task-1"))).json()
        assert "error" in rej_res

        # Multi-turn TCK input-required -> follow-up completes, and CancelTask cancels a TCK task.
        inp_res = (await http.post("/", json=_send({"unused": 1}, "tck-input-required-1"))).json()
        t_id = inp_res["result"]["task"]["id"]
        ctx_id = inp_res["result"]["task"]["contextId"]
        assert inp_res["result"]["task"]["status"]["state"] == "TASK_STATE_INPUT_REQUIRED"

        follow = _send({"follow": "up"}, "follow-up-1")
        follow["params"]["message"] |= {"taskId": t_id, "contextId": ctx_id}
        done = (await http.post("/", json=follow)).json()
        assert done["result"]["task"]["status"]["state"] == "TASK_STATE_COMPLETED"

        inp2 = (await http.post("/", json=_send({"unused": 1}, "tck-input-required-2"))).json()
        t2_id = inp2["result"]["task"]["id"]
        canceled = (
            await http.post(
                "/",
                json={
                    "jsonrpc": "2.0",
                    "id": "c-tck",
                    "method": "CancelTask",
                    "params": {"id": t2_id},
                },
            )
        ).json()
        assert canceled["result"]["status"]["state"] == "TASK_STATE_CANCELED"

        # Non-tck message still delegates to DiagnosisExecutor and starts a real incident.
        real = (await http.post("/", json=_send(_request(), "real-incident-1"))).json()
        real_id = real["result"]["task"]["id"]
        real_ctx = real["result"]["task"]["contextId"]
        assert real["result"]["task"]["status"]["state"] == "TASK_STATE_WORKING"
        assert len(starter.started) == 1

        # CancelTask on a real workflow task is still refused even when conformance=True.
        cancel_real = (
            await http.post(
                "/",
                json={
                    "jsonrpc": "2.0",
                    "id": "c-real",
                    "method": "CancelTask",
                    "params": {"id": real_id},
                },
            )
        ).json()
        assert "error" in cancel_real

        # A tck-* review follow-up targeting a real workflow task routes to review, not TCK.
        hijack = _send({"review_id": "rev-1", "decisions": []}, "tck-complete-task-hijack")
        hijack["params"]["message"] |= {"taskId": real_id, "contextId": real_ctx}
        await http.post("/", json=hijack)
        assert len(starter.reviews) == 1
        assert starter.reviews[0][1] == {"review_id": "rev-1", "decisions": []}
        stored_real = await store.get(real_id, ServerCallContext())
        assert stored_real is not None
        assert stored_real.status.state == TaskState.TASK_STATE_WORKING

        # A non-review tck-* follow-up on a real workflow task also cannot complete via Conformance.
        non_rev = _send({"unused": 1}, "tck-complete-task-hijack-2")
        non_rev["params"]["message"] |= {"taskId": real_id, "contextId": real_ctx}
        await http.post("/", json=non_rev)
        stored_real_after = await store.get(real_id, ServerCallContext())
        assert stored_real_after is not None
        assert stored_real_after.status.state != TaskState.TASK_STATE_COMPLETED
