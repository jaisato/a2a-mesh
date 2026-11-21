"""The task store never moves a task backwards, keeps its history and publishes final artifacts."""

import asyncio
from pathlib import Path
from typing import Any

import pytest
from a2a.helpers.proto_helpers import new_task
from a2a.server.context import ServerCallContext
from a2a.types import Message, Part, Role, TaskState
from google.protobuf import json_format

from a2a_mesh.adapters.a2a_client import from_struct
from a2a_mesh.diagnosis.runner import InProcessRunner
from a2a_mesh.diagnosis.settings import Backends
from a2a_mesh.diagnosis.task_state import (
    TaskRef,
    TaskStateStore,
    database_engine,
    publish_update,
)
from tests.support.fake_comms import FakeComms
from tests.support.graph import make_deps
from tests.support.temporal import fresh_incident, request_for, sqlite_store, task_ref

CONTEXT = ServerCallContext()
AT = "2026-11-21T10:00:00+00:00"


def _message() -> Message:
    return Message(message_id="m-1", role=Role.ROLE_USER, parts=[Part(text="incident")])


def _update(ref: TaskRef, seq: int, state: str = "working", **extra: Any) -> dict[str, Any]:
    return {
        "tasks": [ref],
        "seq": seq,
        "state": state,
        "text": f"step {seq}",
        "at": AT,
        "workflow_id": "incident-0123456789abcdef",
        **extra,
    }


async def _text(store: TaskStateStore, task_id: str) -> str:
    task = await store.get(task_id, CONTEXT)
    assert task is not None
    return task.status.message.parts[0].text


@pytest.mark.anyio
async def test_a_late_sdk_save_never_overwrites_a_published_state(tmp_path: Path) -> None:
    store = await sqlite_store(tmp_path)
    ref: TaskRef = {**task_ref("t-1"), "message": json_format.MessageToDict(_message())}
    await publish_update(store, _update(ref, 2))
    sdk_task = new_task("t-1", ref["context_id"], TaskState.TASK_STATE_WORKING, history=[])
    sdk_task.metadata.update({"mesh.seq": 0})
    await store.save(sdk_task, CONTEXT)

    task = await store.get("t-1", CONTEXT)
    assert task is not None
    assert await _text(store, "t-1") == "step 2"
    assert from_struct(task.metadata)["mesh.seq"] == 2
    assert [m.message_id for m in task.history] == ["m-1"]  # the request survives as history


@pytest.mark.anyio
async def test_retries_rewrite_and_older_publishes_are_dropped(tmp_path: Path) -> None:
    store = await sqlite_store(tmp_path)
    ref = task_ref("t-2")
    await store.save(new_task("t-2", ref["context_id"], TaskState.TASK_STATE_WORKING), CONTEXT)
    await publish_update(store, _update(ref, 3))
    await publish_update(store, _update(ref, 3))  # a retry of the same activity
    await publish_update(store, _update(ref, 1))  # a stale replayed write

    assert await _text(store, "t-2") == "step 3"


@pytest.mark.anyio
async def test_the_final_state_carries_one_artifact_per_contract_and_the_usage(
    tmp_path: Path,
) -> None:
    store = await sqlite_store(tmp_path)
    state, _ = await InProcessRunner(make_deps(FakeComms())).run(
        request_for(fresh_incident("renfe-r1-infrastructure"))
    )
    ref = task_ref("t-3")
    await publish_update(store, _update(ref, 6, "completed", text=None, final=state))

    task = await store.get("t-3", CONTEXT)
    assert task is not None
    assert task.status.state == TaskState.TASK_STATE_COMPLETED
    assert not task.status.message.parts
    assert [(a.name, from_struct(a.metadata)["mesh.contract"]) for a in task.artifacts] == [
        ("diagnosis", "diagnosis.v1"),
        ("action-plan", "action-plan.v1"),
        ("notice-draft-ca", "notice-draft.v1"),
        ("notice-draft-es", "notice-draft.v1"),
        ("incident-report", "incident-report.v1"),
    ]
    metadata = from_struct(task.metadata)
    assert metadata["mesh.usage"]["input_tokens"] == 1850 + 2600 + 3100 + 2400
    assert metadata["mesh.workflow_id"] == "incident-0123456789abcdef"


@pytest.mark.anyio
async def test_concurrent_first_writes_of_one_task_both_land_in_order(tmp_path: Path) -> None:
    store = await sqlite_store(tmp_path)
    ref = task_ref("t-4")
    await asyncio.gather(*(publish_update(store, _update(ref, seq)) for seq in (1, 2, 3, 4)))
    assert await _text(store, "t-4") == "step 4"


def test_the_backends_need_a_database_password() -> None:
    with pytest.raises(ValueError, match="MESH_DIAGNOSIS_DB_PASSWORD"):
        Backends.from_env({})
    backends = Backends.from_env({"MESH_DIAGNOSIS_DB_PASSWORD": "pw"})
    assert (backends.temporal_address, backends.temporal_namespace) == ("temporal:7233", "default")
    assert backends.db_url == "postgresql+asyncpg://mesh_diagnosis@postgres:5432/mesh_diagnosis"


def test_the_password_never_appears_in_the_engine_url() -> None:
    engine = database_engine("postgresql+asyncpg://u@db:5432/mesh", "s3cret-value")
    assert "s3cret-value" not in str(engine.url)
    assert engine.url.password == "s3cret-value"
