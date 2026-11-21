"""Durable A2A task state for the diagnosis agent: the SDK's database task store, made monotonic.

The A2A server and the Temporal worker share one Postgres database (``mesh_diagnosis``) through
``a2a-sdk``'s ``DatabaseTaskStore`` (SQLAlchemy async, asyncpg). Two writers touch a task: the SDK,
which saves the ``working`` task ``SendMessage`` returns, and the workflow, which publishes every
later state through an activity that Temporal may retry or replay. Every write carries a sequence
number in the task metadata (``mesh.seq``: 0 for the SDK, 1.. for the workflow) and a write whose
sequence is lower than the stored one is dropped, so no retry, replay or late SDK save can move a
task backwards; an equal sequence rewrites the same state, which keeps retries idempotent.
"""

from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from typing import Any, Final, TypedDict

from a2a.server.context import ServerCallContext
from a2a.server.tasks.database_task_store import DatabaseTaskStore
from a2a.types import Artifact, Message, Part, Role, Task, TaskState, TaskStatus
from google.protobuf import json_format, struct_pb2
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from a2a_mesh.adapters.a2a_client import USAGE_METADATA_KEY, to_value
from a2a_mesh.diagnosis.runner import IncidentResult, work_artifacts

__all__ = [
    "CONTRACT_METADATA_KEY",
    "SEQ_METADATA_KEY",
    "WORKFLOW_METADATA_KEY",
    "TaskRef",
    "TaskStateStore",
    "database_engine",
    "publish_update",
]

SEQ_METADATA_KEY: Final = "mesh.seq"
WORKFLOW_METADATA_KEY: Final = "mesh.workflow_id"
CONTRACT_METADATA_KEY: Final = "mesh.contract"
_JSON: Final = "application/json"
_STATES: Final = {
    "working": TaskState.TASK_STATE_WORKING,
    "input-required": TaskState.TASK_STATE_INPUT_REQUIRED,
    "completed": TaskState.TASK_STATE_COMPLETED,
    "failed": TaskState.TASK_STATE_FAILED,
    "canceled": TaskState.TASK_STATE_CANCELED,
}


class TaskRef(TypedDict):
    """One A2A task following a workflow: ids only, so workflow payloads stay small."""

    task_id: str
    context_id: str
    owner: str  # the SDK's owner scope of the request that created the task


def database_engine(url: str, password: str) -> AsyncEngine:
    """An async engine for ``url`` (no password in it); ``password`` joins a URL with a user."""
    parsed = make_url(url)
    if parsed.username:
        parsed = parsed.set(password=password)
    return create_async_engine(parsed, pool_pre_ping=True)


def _seq(metadata: Mapping[str, Any] | None) -> int:
    return int((metadata or {}).get(SEQ_METADATA_KEY, 0))


def _task_seq(task: Task) -> int:
    return _seq(json_format.MessageToDict(task.metadata))


class TaskStateStore(DatabaseTaskStore):
    """``DatabaseTaskStore`` whose writes never lower a task's ``mesh.seq``."""

    async def save(self, task: Task, context: ServerCallContext) -> None:
        sequence = _task_seq(task)

        def build(stored: Task | None) -> Task | None:
            if stored is None or _task_seq(stored) <= sequence:
                return task
            if stored.history or not task.history:
                return None  # stale: the workflow already published a later state
            stored.history.extend(task.history)  # a late SDK save still brings the request
            return stored

        await self._write(task.id, self.owner_resolver(context), build)

    async def publish(
        self,
        ref: TaskRef,
        *,
        seq: int,
        status: TaskStatus,
        artifacts: Sequence[Artifact] | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> bool:
        """Write ``status`` and ``artifacts`` at ``seq`` over the stored task; keep its history."""

        def build(stored: Task | None) -> Task | None:
            if stored is not None and _task_seq(stored) > seq:
                return None
            task = stored or Task(id=ref["task_id"], context_id=ref["context_id"])
            task.status.CopyFrom(status)
            if artifacts is not None:
                del task.artifacts[:]
                task.artifacts.extend(artifacts)
            task.metadata.update({**(metadata or {}), SEQ_METADATA_KEY: seq})
            return task

        return await self._write(ref["task_id"], ref["owner"], build)

    async def _write(
        self, task_id: str, owner: str, build: Callable[[Task | None], Task | None]
    ) -> bool:
        """``build`` the new task from the stored one (None: drop the write), row locked."""
        await self._ensure_initialized()
        for attempt in range(2):  # a concurrent first insert of the same task loses once
            try:
                async with self.async_session_maker.begin() as session:
                    row = await session.get(self.task_model, task_id, with_for_update=True)
                    task = build(self._from_orm(row) if row is not None else None)
                    if task is None:
                        return False
                    if row is None:
                        # A plain INSERT: merge() would look again, find a row another writer
                        # committed meanwhile and update it unlocked; this conflicts instead.
                        session.add(self._to_orm(task, owner))
                    else:
                        await session.merge(self._to_orm(task, owner))
                    return True
            except IntegrityError:
                if attempt:
                    raise
        return False  # pragma: no cover - the loop always returns or raises


def _status(ref: TaskRef, seq: int, state: str, text: str | None, at: str) -> TaskStatus:
    status = TaskStatus(state=_STATES[state])
    status.timestamp.FromDatetime(datetime.fromisoformat(at))
    if text is not None:
        status.message.CopyFrom(
            Message(
                message_id=f"{ref['task_id']}-status-{seq}",
                task_id=ref["task_id"],
                context_id=ref["context_id"],
                role=Role.ROLE_AGENT,
                parts=[Part(text=text)],
            )
        )
    return status


def _artifact(name: str, contract: str, value: Mapping[str, Any]) -> Artifact:
    metadata = struct_pb2.Struct()
    metadata.update({CONTRACT_METADATA_KEY: contract})
    return Artifact(
        artifact_id=name,
        name=name,
        parts=[Part(data=to_value(value), media_type=_JSON)],
        metadata=metadata,
    )


async def publish_update(store: TaskStateStore, update: Mapping[str, Any]) -> None:
    """Publish one workflow state change to every task following the workflow.

    ``update``: ``tasks`` (``TaskRef`` list), ``seq``, ``state`` (working, input-required,
    completed, failed, canceled), ``text`` (status message or None), ``at`` (ISO timestamp from
    ``workflow.now()``), ``workflow_id``; when completed, ``final`` (the final ``IncidentState``)
    and, while the run waits for its human review, ``review``: the diagnosis, plan, drafts and
    proposals under review and the ``review-request.v1`` itself.
    """
    artifacts = None
    metadata: dict[str, Any] = {WORKFLOW_METADATA_KEY: update["workflow_id"]}
    if (review := update.get("review")) is not None:
        listed = work_artifacts(
            review["diagnosis"], review["plan"], review["drafts"], review["proposals"]
        )
        listed.append(("review-request", "review-request.v1", review["request"]))
        artifacts = [_artifact(*artifact) for artifact in listed]
    if update.get("final") is not None:
        result = IncidentResult.from_state(update["final"])
        artifacts = [_artifact(*artifact) for artifact in result.artifacts()]
        if result.usage is not None:
            metadata[USAGE_METADATA_KEY] = result.usage
    for ref in update["tasks"]:
        status = _status(ref, update["seq"], update["state"], update.get("text"), update["at"])
        await store.publish(
            ref, seq=update["seq"], status=status, artifacts=artifacts, metadata=metadata
        )
