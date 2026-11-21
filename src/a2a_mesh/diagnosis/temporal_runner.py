"""How the A2A server runs an incident: start or attach to its ``IncidentResponseWorkflow``.

``start`` returns as soon as Temporal has the workflow; the workflow then publishes the task's
states to the task store. The workflow id comes from the incident id and a running workflow is
attached to (``USE_EXISTING``), so a repeated incident never runs twice: the new A2A task is added
to the run's followers with the ``attach`` signal. When the incident already finished (the id is
closed, or the run closed between start and signal) the task is completed from the run's result.
A failed run may be started again (``ALLOW_DUPLICATE_FAILED_ONLY``).
"""

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from temporalio.client import Client, WorkflowFailureError
from temporalio.common import WorkflowIDConflictPolicy, WorkflowIDReusePolicy
from temporalio.exceptions import WorkflowAlreadyStartedError
from temporalio.service import RPCError, RPCStatusCode

from a2a_mesh.diagnosis.graph import initial_state
from a2a_mesh.diagnosis.task_state import TaskRef, TaskStateStore, publish_update
from a2a_mesh.diagnosis.workflow import ATTACH_SIGNAL, TASK_QUEUE, WORKFLOW, workflow_id
from a2a_mesh.policies import PolicyEngine

__all__ = ["TemporalRunner"]


class TemporalRunner:
    def __init__(
        self,
        client: Client,
        store: TaskStateStore,
        policy: PolicyEngine,
        *,
        task_queue: str = TASK_QUEUE,
    ) -> None:
        self._client = client
        self._store = store
        self._policy = policy
        self._task_queue = task_queue

    async def start(self, request: Mapping[str, Any], task: TaskRef) -> str:
        """Start or attach to the incident's workflow for ``task``; returns the workflow id."""
        wid = workflow_id(request["incident"]["incident_id"])
        start = {"state": initial_state(request, self._policy), "task": task}
        try:
            handle = await self._client.start_workflow(
                WORKFLOW,
                start,
                id=wid,
                task_queue=self._task_queue,
                id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
                id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE_FAILED_ONLY,
            )
            await handle.signal(ATTACH_SIGNAL, task)  # a no-op for the run this task started
        except WorkflowAlreadyStartedError:
            await self._from_closed_run(wid, task)
        except RPCError as error:
            if error.status != RPCStatusCode.NOT_FOUND:  # NOT_FOUND: closed before the signal
                raise
            await self._from_closed_run(wid, task)
        return wid

    async def _from_closed_run(self, wid: str, task: TaskRef) -> None:
        update: dict[str, Any] = {
            "tasks": [task],
            "at": datetime.now(UTC).isoformat(),
            "workflow_id": wid,
            "text": None,
        }
        try:
            outcome = await self._client.get_workflow_handle(wid).result()
        except WorkflowFailureError:
            update |= {"seq": 1, "state": "failed", "text": "incident run failed", "final": None}
        else:
            update |= {"seq": outcome["seq"], "state": "completed", "final": outcome["state"]}
        await publish_update(self._store, update)
