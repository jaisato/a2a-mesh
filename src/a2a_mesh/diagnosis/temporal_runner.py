"""How the A2A server runs an incident: start or attach to its ``IncidentResponseWorkflow``.

``start`` returns as soon as Temporal has the workflow; the workflow then publishes the task's
states to the task store. The workflow id comes from the incident id and a running workflow is
attached to (``USE_EXISTING``), so a repeated incident never runs twice: the new A2A task is added
to the run's followers with the ``attach`` signal. When the incident already finished (the id is
closed, or the run closed between start and signal) the task is completed from the run's result.
A failed run may be started again (``ALLOW_DUPLICATE_FAILED_ONLY``). ``review`` hands a human's
``review-submission.v1`` to the run's ``review`` Update; a refusal comes back as a fixed code.
"""

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from temporalio.client import Client, WorkflowFailureError, WorkflowUpdateFailedError
from temporalio.common import WorkflowIDConflictPolicy, WorkflowIDReusePolicy
from temporalio.exceptions import ApplicationError, WorkflowAlreadyStartedError
from temporalio.service import RPCError, RPCStatusCode

from a2a_mesh.diagnosis.graph import initial_state
from a2a_mesh.diagnosis.review import REVIEW_REASONS
from a2a_mesh.diagnosis.task_state import TaskRef, TaskStateStore, publish_update
from a2a_mesh.diagnosis.workflow import (
    ATTACH_SIGNAL,
    REVIEW_UPDATE,
    TASK_QUEUE,
    WORKFLOW,
    workflow_id,
)
from a2a_mesh.policies import PolicyEngine
from a2a_mesh.security.approvals import REASONS as APPROVAL_REASONS

__all__ = ["REFUSALS", "ReviewRefused", "TemporalRunner"]

# What a client may be told about a refused submission: fixed codes, nothing from the input.
REFUSALS = frozenset({*REVIEW_REASONS, *APPROVAL_REASONS, "review_closed", "review_failed"})


class ReviewRefused(Exception):  # noqa: N818 - the review's verdict, like ReviewRejected
    """The run refused (or could not take) a submission; ``code`` is one of ``REFUSALS``."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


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

    async def review(self, wid: str, submission: Mapping[str, Any]) -> dict[str, Any]:
        """Submit to the run's ``review`` Update; its validator refuses before anything is kept."""
        handle = self._client.get_workflow_handle(wid)
        try:
            result: dict[str, Any] = await handle.execute_update(REVIEW_UPDATE, dict(submission))
        except WorkflowUpdateFailedError as error:
            cause = error.cause
            code = cause.message if isinstance(cause, ApplicationError) else ""
            raise ReviewRefused(code if code in REFUSALS else "review_failed") from None
        except RPCError as error:
            if error.status in (RPCStatusCode.NOT_FOUND, RPCStatusCode.FAILED_PRECONDITION):
                raise ReviewRefused("review_closed") from None  # the run already finished
            raise
        return result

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
