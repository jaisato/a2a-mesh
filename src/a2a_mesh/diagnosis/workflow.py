"""``IncidentResponseWorkflow``: the incident graph as a durable Temporal workflow (ADR-0005).

The workflow walks the same topology as ``build_graph`` (gather_context -> diagnose -> plan_actions
-> [delegate_drafts] -> report) with each LLM or tool node as an activity, the same pure routing
function (``route_after_plan``) and the same delegation loop (``delegate_all``), whose one
``draft_notice`` call per action is the delegation activity. Completed activities are never run
again: a worker that dies mid-incident is replaced and the workflow resumes from its history, so
tokens are not paid twice. The state, and with it the token ledger, lives in the workflow.

Every state change is published to the A2A tasks following the incident (an idempotent activity
with a monotonic sequence). The workflow id is derived from the incident id, so a repeated
incident attaches to the running workflow (``attach`` signal) instead of starting a second one.
The code here is deterministic: no clock (``workflow.now()``), randomness or I/O.
"""

import asyncio
import hashlib
import operator
from datetime import timedelta
from typing import Annotated, Any, Final, get_args, get_origin, get_type_hints

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError, is_cancelled_exception

with workflow.unsafe.imports_passed_through():
    from a2a_mesh.diagnosis.graph import IncidentState, delegate_all, route_after_plan
    from a2a_mesh.diagnosis.task_state import TaskRef

__all__ = [
    "ATTACH_SIGNAL",
    "DELEGATE",
    "DELEGATION_ATTEMPTS",
    "LLM_NODES",
    "PUBLISH",
    "REPORT",
    "TASK_QUEUE",
    "WORKFLOW",
    "IncidentResponseWorkflow",
    "merge",
    "workflow_id",
]

WORKFLOW: Final = "IncidentResponseWorkflow"
TASK_QUEUE: Final = "diagnosis"
ATTACH_SIGNAL: Final = "attach"
LLM_NODES: Final = ("gather_context", "diagnose", "plan_actions")
REPORT: Final = "report"
DELEGATE: Final = "delegate_notice"
PUBLISH: Final = "publish_task_state"
DELEGATION_ATTEMPTS: Final = 4
_ID_HASH_CHARS: Final = 16

# LLM and tool nodes: LLM failures already degrade to the deterministic fallback inside the node;
# what escapes (a worker or infrastructure fault) is retried with backoff, and contract errors are
# raised as non-retryable by the activity. The heartbeat timeout detects a dead worker quickly.
_NODE = {
    "start_to_close_timeout": timedelta(minutes=5),
    "heartbeat_timeout": timedelta(seconds=20),
    "retry_policy": RetryPolicy(
        initial_interval=timedelta(seconds=1),
        backoff_coefficient=2.0,
        maximum_interval=timedelta(seconds=30),
        maximum_attempts=5,
    ),
}
# Delegation: an unreachable agent is retried; the last attempt reports the action as failed.
_DELEGATION = {
    "start_to_close_timeout": timedelta(minutes=3),
    "heartbeat_timeout": timedelta(seconds=20),
    "retry_policy": RetryPolicy(
        initial_interval=timedelta(seconds=2),
        backoff_coefficient=2.0,
        maximum_interval=timedelta(seconds=30),
        maximum_attempts=DELEGATION_ATTEMPTS,
    ),
}
# Publishing to Postgres: idempotent, so it may retry for as long as the database needs.
_PUBLISH = {
    "start_to_close_timeout": timedelta(seconds=30),
    "retry_policy": RetryPolicy(
        initial_interval=timedelta(seconds=1),
        backoff_coefficient=2.0,
        maximum_interval=timedelta(seconds=30),
        maximum_attempts=30,
    ),
}


def workflow_id(incident_id: str) -> str:
    """``incident-<sha256(incident_id)[:16]>``: one workflow per incident, whatever its spelling."""
    return f"incident-{hashlib.sha256(incident_id.encode('utf-8')).hexdigest()[:_ID_HASH_CHARS]}"


def _appending() -> frozenset[str]:
    """The ``IncidentState`` keys LangGraph merges with ``operator.add`` (the same reducers)."""
    hints = get_type_hints(IncidentState, include_extras=True)
    return frozenset(
        key
        for key, hint in hints.items()
        if get_origin(hint) is Annotated and operator.add in get_args(hint)[1:]
    )


_APPEND: Final = _appending()


def merge(state: IncidentState, update: IncidentState) -> IncidentState:
    """Apply a node's update as LangGraph does: add the append-only keys, replace the rest."""
    merged: dict[str, Any] = {**state, **update}
    for key in _APPEND & update.keys():
        merged[key] = state.get(key, type(update[key])()) + update[key]  # type: ignore[literal-required]
    return merged  # type: ignore[return-value]


@workflow.defn(name=WORKFLOW)
class IncidentResponseWorkflow:
    def __init__(self) -> None:
        self._tasks: list[TaskRef] = []
        self._seq = 0

    @workflow.signal(name=ATTACH_SIGNAL)
    def attach(self, task: TaskRef) -> None:
        """Another A2A task for the same incident follows this run (deduplication)."""
        if all(known["task_id"] != task["task_id"] for known in self._tasks):
            self._tasks.append(task)

    @workflow.run
    async def run(self, start: dict[str, Any]) -> dict[str, Any]:
        """``start``: the initial ``IncidentState`` and the A2A task that started the incident."""
        self.attach(start["task"])
        state: IncidentState = start["state"]
        try:
            for node in LLM_NODES:
                state = merge(state, await self._node(node, state))
                await self._publish("working", f"{node} finished")
            if route_after_plan(state) == "delegate_drafts":
                state = merge(state, await delegate_all(state, self._delegator(state)))
                await self._publish("working", "delegate_drafts finished")
            state = merge(state, await self._node(REPORT, state))
        except (ActivityError, asyncio.CancelledError) as error:
            if is_cancelled_exception(error):
                # A cancelled run still tells its followers; a terminated one cannot (the
                # reconciler of PR 14 closes those tasks).
                await self._publish_terminal("canceled", "incident run canceled")
                raise
            await self._publish_terminal("failed", "incident run failed")
            raise ApplicationError("incident run failed", non_retryable=True) from error
        await self._publish_terminal("completed", None, state)
        return {"seq": self._seq, "state": state}

    async def _node(self, name: str, state: IncidentState) -> IncidentState:
        update: IncidentState = await workflow.execute_activity(name, state, **_NODE)  # type: ignore[call-overload]
        return update

    def _delegator(self, state: IncidentState) -> Any:
        async def one(action: dict[str, Any], usage: list[dict[str, Any]]) -> dict[str, Any]:
            request = {"state": state, "action": action, "usage": usage}
            outcome: dict[str, Any] = await workflow.execute_activity(  # type: ignore[call-overload]
                DELEGATE, request, **_DELEGATION
            )
            return outcome

        return one

    async def _publish(self, state: str, text: str) -> None:
        self._seq += 1
        await self._send(list(self._tasks), state, text, None)

    async def _publish_terminal(
        self, state: str, text: str | None, final: IncidentState | None = None
    ) -> None:
        """The last state, also to tasks that attached while it was being written."""
        self._seq += 1
        done: set[str] = set()
        while pending := [task for task in self._tasks if task["task_id"] not in done]:
            await self._send(pending, state, text, final)
            done.update(task["task_id"] for task in pending)

    async def _send(
        self, tasks: list[TaskRef], state: str, text: str | None, final: IncidentState | None
    ) -> None:
        update = {
            "tasks": tasks,
            "seq": self._seq,
            "state": state,
            "text": text,
            "at": workflow.now().isoformat(),
            "workflow_id": workflow.info().workflow_id,
            "final": final,
        }
        await workflow.execute_activity(PUBLISH, update, **_PUBLISH)  # type: ignore[call-overload]
