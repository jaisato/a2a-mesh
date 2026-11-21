"""The task store never moves a task backwards, keeps its history and publishes final artifacts."""

import asyncio
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from a2a.helpers.proto_helpers import new_task
from a2a.server.context import ServerCallContext
from a2a.types import Message, Part, Role, TaskState
from sqlalchemy.ext.asyncio import create_async_engine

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
from tests.support.postgres import postgres_url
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
    await _late_sdk_save(store)


async def _late_sdk_save(store: TaskStateStore) -> None:
    ref = task_ref("t-1")
    await publish_update(store, _update(ref, 2))
    sdk_task = new_task(
        "t-1", ref["context_id"], TaskState.TASK_STATE_WORKING, history=[_message()]
    )
    sdk_task.metadata.update({"mesh.seq": 0})
    await store.save(sdk_task, CONTEXT)
    await store.save(sdk_task, CONTEXT)  # once the history is there, a stale save changes nothing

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


async def _concurrent_writes(store: TaskStateStore, rounds: int) -> None:
    """Writers racing on new tasks: the SDK's first save and four publishes, in any order."""
    for round_ in range(rounds):
        ref = task_ref(f"race-{round_}")
        sdk = new_task(ref["task_id"], ref["context_id"], TaskState.TASK_STATE_WORKING)
        sdk.metadata.update({"mesh.seq": 0})
        writes = [
            store.save(sdk, CONTEXT),
            *(publish_update(store, _update(ref, n)) for n in (4, 1, 3, 2)),
        ]
        await asyncio.gather(*writes)
        assert await _text(store, ref["task_id"]) == "step 4", round_


@pytest.mark.anyio
async def test_concurrent_writes_on_sqlite_keep_the_highest_sequence(tmp_path: Path) -> None:
    store = await sqlite_store(tmp_path)
    await _concurrent_writes(store, rounds=20)
    await store.engine.dispose()


@pytest.fixture(scope="module")
def postgres() -> Iterator[str]:
    with postgres_url() as url:
        yield url


@pytest.mark.anyio
async def test_concurrent_writes_on_postgres_keep_the_highest_sequence(postgres: str) -> None:
    from a2a.types import ListTasksRequest

    store = TaskStateStore(create_async_engine(postgres))
    try:
        await store.initialize()
        await _concurrent_writes(store, rounds=60)
        await _late_sdk_save(store)
        await publish_update(store, _update(task_ref("list-pg"), 1, state="input-required"))
        page = await store.list(
            ListTasksRequest(status=TaskState.TASK_STATE_INPUT_REQUIRED, page_size=10), CONTEXT
        )
        assert [t.id for t in page.tasks] == ["list-pg"]
        assert page.total_size == 1
    finally:
        await store.engine.dispose()


def test_the_backends_need_a_database_password() -> None:
    with pytest.raises(ValueError, match="MESH_DIAGNOSIS_DB_PASSWORD"):
        Backends.from_env({})
    with pytest.raises(ValueError, match="MESH_TEMPORAL_CODEC_KEY"):
        Backends.from_env({"MESH_DIAGNOSIS_DB_PASSWORD": "pw"})
    backends = Backends.from_env(
        {"MESH_DIAGNOSIS_DB_PASSWORD": "pw", "MESH_TEMPORAL_CODEC_KEY": "b" * 64}
    )
    assert (backends.temporal_address, backends.temporal_namespace) == ("temporal:7233", "default")
    assert backends.db_url == "postgresql+asyncpg://mesh_diagnosis@postgres:5432/mesh_diagnosis"
    assert backends.payload_codec is not None
    assert backends.data_converter().payload_codec is backends.payload_codec
    test_backends = Backends.from_env({"MESH_ENV": "test", "MESH_DIAGNOSIS_DB_PASSWORD": "pw"})
    assert test_backends.payload_codec is None


@pytest.mark.anyio
async def test_updating_an_existing_task_preserves_its_original_owner(tmp_path: Path) -> None:
    from a2a.auth.user import User

    class _User(User):
        def __init__(self, name: str) -> None:
            self._name = name

        @property
        def is_authenticated(self) -> bool:
            return True

        @property
        def user_name(self) -> str:
            return self._name

    store = await sqlite_store(tmp_path)
    try:
        owner_ctx = ServerCallContext(user=_User("intake-svc"))
        reviewer_ctx = ServerCallContext(user=_User("console-svc"), state={"can_review": True})
        task = new_task("t-own", "ctx-own", TaskState.TASK_STATE_WORKING)
        task.metadata.update({"mesh.seq": 0})
        await store.save(task, owner_ctx)

        # A subsequent save from another context must never overwrite the original owner column.
        updated = new_task("t-own", "ctx-own", TaskState.TASK_STATE_INPUT_REQUIRED)
        updated.metadata.update({"mesh.seq": 1})
        await store.save(updated, reviewer_ctx)

        assert await store.get("t-own", owner_ctx) is not None
        assert await store.get("t-own", ServerCallContext(user=_User("console-svc"))) is None
    finally:
        await store.engine.dispose()


def test_the_password_never_appears_in_the_engine_url() -> None:
    engine = database_engine("postgresql+asyncpg://u@db:5432/mesh", "s3cret-value")
    assert "s3cret-value" not in str(engine.url)
    assert engine.url.password == "s3cret-value"
