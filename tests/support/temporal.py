"""Run ``IncidentResponseWorkflow`` against Temporal's test server with in-process doubles.

The time-skipping test server is downloaded once by the SDK into ``MESH_TEMPORAL_TEST_DIR``
(default ``.local/temporal``, gitignored; CI caches it). Workers run the real activities over the
scripted LLM, the recorded mesh-tools world and the a2a-sdk fake comms, and publish to a SQLite
task store, so a test sees exactly what the A2A server would serve from Postgres.
"""

import asyncio
import os
import uuid
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from a2a.server.context import ServerCallContext
from a2a.types import TaskState
from langchain_core.callbacks import CallbackManagerForLLMRun
from langchain_core.messages import BaseMessage
from langchain_core.outputs import ChatResult
from pydantic import Field
from sqlalchemy import event
from sqlalchemy.ext.asyncio import create_async_engine
from temporalio.client import Client
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from a2a_mesh.adapters.a2a_client import from_struct
from a2a_mesh.adapters.llm import ScriptedChatModel, load_scripts
from a2a_mesh.diagnosis.graph import GraphDeps
from a2a_mesh.diagnosis.task_state import TaskRef, TaskStateStore
from a2a_mesh.diagnosis.worker import build_worker
from a2a_mesh.diagnosis.workflow import TASK_QUEUE
from tests.support.approvals import TestApprover
from tests.support.graph import ROOT, SCRIPTS, scenario

TEST_SERVER_DIR = Path(os.environ.get("MESH_TEMPORAL_TEST_DIR", ROOT / ".local" / "temporal"))
APPROVER = TestApprover()  # the key every test worker pins for reviews


class CountingModel(ScriptedChatModel):
    """The scripted model, recording the node of every call it answers (or fails)."""

    calls: list[str] = Field(default_factory=list)

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        metadata = run_manager.metadata if run_manager is not None else {}
        self.calls.append(str(metadata.get("mesh_node", "")))
        return super()._generate(messages, stop, run_manager, **kwargs)


def counting_model() -> CountingModel:
    return CountingModel(scripts=load_scripts(SCRIPTS))


async def start_environment() -> WorkflowEnvironment:
    TEST_SERVER_DIR.mkdir(parents=True, exist_ok=True)  # noqa: ASYNC240 - once, before the server
    return await WorkflowEnvironment.start_time_skipping(download_dest_dir=str(TEST_SERVER_DIR))


async def sqlite_store(directory: Path) -> TaskStateStore:
    """A store on SQLite whose transactions take the write lock at BEGIN (``BEGIN IMMEDIATE``).

    SQLite ignores ``FOR UPDATE`` and pysqlite only starts a transaction at the first write, so
    without this two writers could both read a task before either wrote it.
    """
    engine = create_async_engine(f"sqlite+aiosqlite:///{directory}/tasks.db")

    @event.listens_for(engine.sync_engine, "connect")
    def _no_implicit_begin(connection: Any, _record: Any) -> None:
        connection.isolation_level = None

    @event.listens_for(engine.sync_engine, "begin")
    def _begin_immediate(connection: Any) -> None:
        connection.exec_driver_sql("BEGIN IMMEDIATE")

    store = TaskStateStore(engine)
    await store.initialize()
    return store


def task_ref(task_id: str | None = None) -> TaskRef:
    task_id = task_id or f"task-{uuid.uuid4()}"
    return {"task_id": task_id, "context_id": f"ctx-{task_id}", "owner": ""}


@asynccontextmanager
async def running_worker(
    client: Client,
    deps: GraphDeps,
    store: TaskStateStore,
    *,
    fault: str | None = None,
    task_queue: str = TASK_QUEUE,
    approver: TestApprover = APPROVER,
    review_timers: tuple[int, int, int] | None = None,
) -> AsyncIterator[Worker]:
    """A worker with no workflow cache, so a replacement worker replays the history at once."""
    worker = build_worker(
        client,
        deps,
        store,
        fault,
        task_queue=task_queue,
        max_cached_workflows=0,
        approver_jwks=approver.jwks,
        review_timers=review_timers,
    )
    async with worker:
        yield worker


async def wait_for(store: TaskStateStore, task_id: str, text: str) -> None:
    """Until the stored task's status message is ``text`` (what the workflow publishes)."""
    async with asyncio.timeout(30):
        while True:
            task = await store.get(task_id, ServerCallContext())
            if task is not None and any(p.text == text for p in task.status.message.parts):
                return
            await asyncio.sleep(0.05)


async def review_of(
    store: TaskStateStore, task_id: str, text: str = "awaiting human review"
) -> Any:
    """The ``review-request.v1`` of a task once it is ``input-required`` with status ``text``."""
    async with asyncio.timeout(30):
        while True:
            task = await store.get(task_id, ServerCallContext())
            if (
                task is not None
                and task.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
                and any(p.text == text for p in task.status.message.parts)
            ):
                (review,) = [a for a in task.artifacts if a.name == "review-request"]
                return from_struct(review.parts[0].data)
            await asyncio.sleep(0.05)


def decide_all(
    review: Mapping[str, Any], decision: str = "reject", *, now: float | None = None
) -> dict[str, Any]:
    """A submission deciding every pending action the same way (approvals by ``APPROVER``).

    ``now``: the test server's clock (``env_now``) once a test has skipped time.
    """
    decisions = []
    for action in review["actions"]:
        item: dict[str, Any] = {"review": {"action_id": action["action_id"], "decision": decision}}
        if decision != "reject":
            item["approval"] = APPROVER.approve(review, action, now=now)
        decisions.append(item)
    return {"review_id": review["review_id"], "decisions": decisions}


async def env_now(env: WorkflowEnvironment) -> float:
    """The workflow clock of the shared test server, which time skipping moves ahead."""
    return (await env.get_current_time()).timestamp()


async def finish_review(
    env: WorkflowEnvironment,
    runner: Any,
    store: TaskStateStore,
    wid: str,
    task_id: str,
    decision: str = "reject",
) -> Any:
    """Decide every action of the run's review (reject by default) and return the run's result."""
    review = await review_of(store, task_id)
    await runner.review(wid, decide_all(review, decision, now=await env_now(env)))
    return await env.client.get_workflow_handle(wid).result()


def request_for(incident: Mapping[str, Any], **extra: Any) -> dict[str, Any]:
    return {"incident": dict(incident), "requested_by": "tests", **extra}


def fresh_incident(name: str) -> dict[str, Any]:
    """A scenario's incident under a new id that still plays its LLM script (``<id>:<run>``)."""
    incident = dict(scenario(name)["incident"])
    incident["incident_id"] = f"{incident['incident_id']}:{uuid.uuid4().hex[:12]}"
    return incident
