"""The activities of ``IncidentResponseWorkflow``: the graph's nodes, the delegation and publishing.

Node activities run the very node functions of ``a2a_mesh.diagnosis.graph`` and heartbeat while
they work, so a dead worker is noticed within the heartbeat timeout. Contract errors that escape a
node are bugs, not outages: they are raised as non-retryable. The delegation sends one A2A
``draft_notice`` with a message id fixed by (workflow id, action id) and heartbeats the remote task
id; a retry first looks that task up with ``GetTask`` and only sends again if comms does not know
it. ``MESH_FAULT_POINT`` (tests and ``make resume-check`` only, see ``fault_point``) makes the
worker stop at a named point as if the process had died there.
"""

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, Final

from temporalio import activity
from temporalio.exceptions import ApplicationError

from a2a_mesh.contracts import CanonicalizationError, ContractError
from a2a_mesh.diagnosis.graph import GraphDeps, IncidentState, delegate_notice, nodes
from a2a_mesh.diagnosis.task_state import TaskStateStore, publish_update
from a2a_mesh.diagnosis.workflow import DELEGATE, DELEGATION_ATTEMPTS, PUBLISH, REPORT
from a2a_mesh.security import require_test_env

__all__ = ["FAULT_POINTS", "FAULT_POINT_ENV", "IncidentActivities", "fault_point"]

FAULT_POINT_ENV: Final = "MESH_FAULT_POINT"
FAULT_POINTS: Final = frozenset(
    {
        *(f"worker.after:{node}" for node in ("gather_context", "diagnose", "plan_actions")),
        "worker.after:delegate_drafts",
        "delegation.after_send",
    }
)
HEARTBEAT_SECONDS: Final = 2.0


def fault_point(env: Mapping[str, str]) -> str | None:
    """The configured fault point; refused outside ``MESH_ENV=local|test`` and if unknown."""
    point = env.get(FAULT_POINT_ENV) or None
    if point is None:
        return None
    require_test_env(f"{FAULT_POINT_ENV}={point}", env)
    if point not in FAULT_POINTS:
        raise ValueError(f"{FAULT_POINT_ENV} must be one of {sorted(FAULT_POINTS)}")
    return point


class IncidentActivities:
    """One worker's activities; ``fault`` is a ``FAULT_POINTS`` value or None."""

    def __init__(self, deps: GraphDeps, store: TaskStateStore, fault: str | None = None) -> None:
        self._deps = deps
        self._store = store
        self._fault = fault
        self._nodes = nodes(deps)
        self._stopped = False  # the fault point was reached: behave like a dead process

    def definitions(self) -> list[Callable[..., Awaitable[Any]]]:
        return [
            self.gather_context,
            self.diagnose,
            self.plan_actions,
            self.report,
            self.delegate_notice,
            self.publish_task_state,
        ]

    @activity.defn(name="gather_context")
    async def gather_context(self, state: IncidentState) -> IncidentState:
        return await self._node("gather_context", state)

    @activity.defn(name="diagnose")
    async def diagnose(self, state: IncidentState) -> IncidentState:
        return await self._node("diagnose", state)

    @activity.defn(name="plan_actions")
    async def plan_actions(self, state: IncidentState) -> IncidentState:
        return await self._node("plan_actions", state)

    @activity.defn(name=REPORT)
    async def report(self, state: IncidentState) -> IncidentState:
        return await self._node(REPORT, state)

    @activity.defn(name=DELEGATE)
    async def delegate_notice(self, request: dict[str, Any]) -> dict[str, Any]:
        await self._gate()
        info = activity.info()
        recorded: str | None = info.heartbeat_details[0] if info.heartbeat_details else None
        remote = {"task_id": recorded}

        async def on_task(task_id: str) -> None:
            remote["task_id"] = task_id
            activity.heartbeat(task_id)
            if self._fault == "delegation.after_send" and recorded is None:
                await self._stop()

        action = request["action"]
        outcome = await self._heartbeating(
            delegate_notice(
                self._deps,
                request["state"],
                action,
                request["usage"],
                message_id=f"msg-{info.workflow_id}-{action['action_id']}",
                task_id=recorded,
                on_task=on_task,
                raise_unavailable=info.attempt < DELEGATION_ATTEMPTS,
            ),
            lambda: () if remote["task_id"] is None else (remote["task_id"],),
        )
        self._reached("delegate_drafts")
        return outcome

    @activity.defn(name=PUBLISH)
    async def publish_task_state(self, update: dict[str, Any]) -> None:
        await publish_update(self._store, update)

    async def _node(self, name: str, state: IncidentState) -> IncidentState:
        await self._gate()
        try:
            update = await self._heartbeating(self._nodes[name](state), tuple)
        except (ContractError, CanonicalizationError) as error:
            # The type only: a contract message never carries values, but stay on the safe side.
            raise ApplicationError(
                f"{name} broke a contract", type=type(error).__name__, non_retryable=True
            ) from None
        self._reached(name)
        return update

    async def _heartbeating[T](
        self, work: Awaitable[T], details: Callable[[], tuple[Any, ...]]
    ) -> T:
        async def beat() -> None:
            # Sleep first: a delegation that learns its remote task id quickly heartbeats that id
            # before any empty heartbeat, which the SDK would otherwise send first and throttle on.
            while True:
                await asyncio.sleep(HEARTBEAT_SECONDS)
                if self._stopped:
                    return
                activity.heartbeat(*details())

        beater = asyncio.create_task(beat())
        try:
            return await work
        finally:
            beater.cancel()

    def _reached(self, step: str) -> None:
        if self._fault == f"worker.after:{step}":
            self._stopped = True

    async def _gate(self) -> None:
        if self._stopped:
            await self._stop()

    async def _stop(self) -> None:
        """Never return and never heartbeat again, until the worker is killed or shut down."""
        self._stopped = True
        await asyncio.Event().wait()
