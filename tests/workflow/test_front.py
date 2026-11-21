"""The A2A front on Temporal: SendMessage answers working at once, GetTask reads durable state, and
a SendMessage to a task waiting for its review hands a review-submission.v1 to the run's Update."""

import asyncio
from pathlib import Path
from typing import Any

import httpx
import pytest
from starlette.applications import Starlette
from temporalio.testing import WorkflowEnvironment

from a2a_mesh.contracts import validate
from a2a_mesh.diagnosis.server import SKILL, agent_card, build_app
from a2a_mesh.diagnosis.task_state import TaskStateStore
from a2a_mesh.diagnosis.temporal_runner import TemporalRunner
from tests.support.cards import TestKey
from tests.support.fake_comms import FakeComms
from tests.support.fake_ops import FakeOps
from tests.support.graph import make_deps
from tests.support.temporal import (
    counting_model,
    decide_all,
    env_now,
    fresh_incident,
    request_for,
    running_worker,
    sqlite_store,
)

BASE = "http://diagnosis-agent:8080"
QUEUE = "front"


def _app(env: WorkflowEnvironment, store: TaskStateStore) -> Starlette:
    key = TestKey()
    card = key.sign(agent_card(BASE), jku=f"{BASE}/.well-known/jwks.json")
    runner = TemporalRunner(env.client, store, make_deps(FakeComms()).policy, task_queue=QUEUE)
    return build_app(card, {"keys": [key.jwk]}, runner, store)


def _http(app: Starlette) -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=app)
    return httpx.AsyncClient(transport=transport, base_url=BASE, headers={"A2A-Version": "1.0"})


async def _call(http: httpx.AsyncClient, method: str, params: dict[str, Any]) -> dict[str, Any]:
    body = {"jsonrpc": "2.0", "id": "1", "method": method, "params": params}
    response: dict[str, Any] = (await http.post("/", json=body)).json()
    return response


async def _rpc(http: httpx.AsyncClient, method: str, params: dict[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = (await _call(http, method, params))["result"]
    return result


def _reply(task: dict[str, Any], data: Any, message_id: str) -> dict[str, Any]:
    """A SendMessage that continues ``task`` with one data part."""
    message = {
        "messageId": message_id,
        "taskId": task["id"],
        "contextId": task["contextId"],
        "role": "ROLE_USER",
        "parts": [{"data": data, "mediaType": "application/json"}],
        "metadata": {"mesh.skill": SKILL},
    }
    return {"message": message}


def _review(task: dict[str, Any]) -> dict[str, Any]:
    """The review-request.v1 artifact of ``task`` (input-required)."""
    assert task["status"]["state"] == "TASK_STATE_INPUT_REQUIRED"
    (artifact,) = [a for a in task["artifacts"] if a["name"] == "review-request"]
    review: dict[str, Any] = _integral(artifact["parts"][0]["data"])
    return review


async def _send(http: httpx.AsyncClient, request: dict[str, Any], message_id: str) -> Any:
    message = {
        "messageId": message_id,
        "role": "ROLE_USER",
        "parts": [{"data": request, "mediaType": "application/json"}],
        "metadata": {"mesh.skill": SKILL},
    }
    return (await _rpc(http, "SendMessage", {"message": message}))["task"]


async def _until_terminal(
    http: httpx.AsyncClient, task_id: str, *, done: bool = False
) -> dict[str, Any]:
    """Until the task stops working (and, with ``done``, stops waiting for its review)."""
    waiting = {"TASK_STATE_WORKING", *(("TASK_STATE_INPUT_REQUIRED",) if done else ())}
    async with asyncio.timeout(60):
        while True:
            task = await _rpc(http, "GetTask", {"id": task_id})
            if task["status"]["state"] not in waiting:
                return task
            await asyncio.sleep(0.05)


@pytest.mark.anyio
async def test_incidents_run_on_temporal_and_survive_a_server_restart(
    env: WorkflowEnvironment, tmp_path: Path
) -> None:
    request = request_for(fresh_incident("renfe-r1-infrastructure"))
    model = counting_model()
    store = await sqlite_store(tmp_path)
    deps = make_deps(FakeComms(), ops=FakeOps(), model=model)
    async with (
        running_worker(env.client, deps, store, task_queue=QUEUE),
        _http(_app(env, store)) as http,
    ):
        first = await _send(http, request, "m-1")
        second = await _send(http, request, "m-2")  # the same incident again
        waiting = await _until_terminal(http, first["id"])
        review = _review(waiting)
        refused = await _call(http, "SendMessage", _reply(waiting, {"review_id": "x"}, "m-3"))
        assert refused["error"]["code"] == -32602  # InvalidParams
        assert refused["error"]["message"] == "submission_malformed"
        submission = decide_all(review, now=await env_now(env))
        await _rpc(http, "SendMessage", _reply(waiting, submission, "m-4"))
        done = [await _until_terminal(http, task["id"], done=True) for task in (first, second)]

    assert first["status"]["state"] == second["status"]["state"] == "TASK_STATE_WORKING"
    assert first["metadata"]["mesh.workflow_id"] == second["metadata"]["mesh.workflow_id"]
    assert [task["status"]["state"] for task in done] == ["TASK_STATE_COMPLETED"] * 2
    assert done[0]["artifacts"] == done[1]["artifacts"]
    for artifact in done[0]["artifacts"]:
        validate(artifact["metadata"]["mesh.contract"], _integral(artifact["parts"][0]["data"]))
    assert len(model.calls) == 4  # one run for both tasks
    assert [m["messageId"] for m in done[0]["history"]][:1] == ["m-1"]

    # A new server process (a new store on the same database) still serves both tasks.
    restarted = await sqlite_store(tmp_path)
    async with _http(_app(env, restarted)) as http:
        again = await _rpc(http, "GetTask", {"id": first["id"]})
    assert again["status"] == done[0]["status"]
    assert again["artifacts"] == done[0]["artifacts"]


def _integral(value: Any) -> Any:
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, dict):
        return {key: _integral(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_integral(item) for item in value]
    return value
