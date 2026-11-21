"""The activities of ``IncidentResponseWorkflow``: the graph's nodes, the delegation and publishing.

Node activities run the very node functions of ``a2a_mesh.diagnosis.graph`` and heartbeat while
they work, so a dead worker is noticed within the heartbeat timeout. Contract errors that escape a
node are bugs, not outages: they are raised as non-retryable. The delegation sends one A2A
``draft_notice`` with a message id fixed by (workflow id, action id) and heartbeats the remote task
id; a retry first looks that task up with ``GetTask`` and only sends again if comms does not know
it. ``propose_ticket`` (to ops) and every approved side effect (``publish_notice`` to comms,
``open_ticket`` to ops) are delegated the same way. ``open_review`` builds the review of PR 7 from
the policy (timers by severity) and the approver JWKS the worker pinned at startup.
``MESH_FAULT_POINT`` (tests and ``make resume-check`` only, see ``fault_point``) makes the worker
stop at a named point as if the process had died there.
"""

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime, timedelta
from typing import Any, Final

from temporalio import activity
from temporalio.exceptions import ApplicationError

from a2a_mesh.contracts import CanonicalizationError, ContractError, validate
from a2a_mesh.diagnosis.graph import (
    GraphDeps,
    IncidentState,
    delegate_notice,
    delegate_proposal,
    nodes,
)
from a2a_mesh.diagnosis.review import execute_side_effect, proposed_actions, reviewed_report
from a2a_mesh.diagnosis.task_state import TaskStateStore, publish_update
from a2a_mesh.diagnosis.workflow import (
    DELEGATE,
    DELEGATE_TICKET,
    DELEGATION_ATTEMPTS,
    OPEN_REVIEW,
    PUBLISH,
    REPORT,
    REPORT_REVIEWED,
    SIDE_EFFECT,
)
from a2a_mesh.security import require_test_env
from a2a_mesh.telemetry.spans import span

__all__ = ["FAULT_POINTS", "FAULT_POINT_ENV", "IncidentActivities", "fault_point"]

FAULT_POINT_ENV: Final = "MESH_FAULT_POINT"
FAULT_POINTS: Final = frozenset(
    {
        *(f"worker.after:{node}" for node in ("gather_context", "diagnose", "plan_actions")),
        "worker.after:delegate_drafts",
        "delegation.after_send",
        "side_effect.after_send",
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
    """One worker's activities.

    ``fault``: a ``FAULT_POINTS`` value or None. ``approver_jwks``: the public JWKS approvals must
    verify against (pinned into each review when it opens). ``review_timers``: seconds to remind,
    escalate and expire for every severity, overriding the policy (local and test only).
    """

    def __init__(
        self,
        deps: GraphDeps,
        store: TaskStateStore,
        fault: str | None = None,
        *,
        approver_jwks: Mapping[str, Any] | None = None,
        review_timers: tuple[int, int, int] | None = None,
    ) -> None:
        self._deps = deps
        self._store = store
        self._fault = fault
        self._approver_jwks = dict(approver_jwks) if approver_jwks is not None else None
        self._review_timers = review_timers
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
            self.delegate_ticket,
            self.open_review,
            self.side_effect,
            self.report_reviewed,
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
        outcome = await self._resumable(
            "delegation.after_send",
            request["action"]["action_id"],
            lambda **resume: delegate_notice(
                self._deps, request["state"], request["action"], request["usage"], **resume
            ),
        )
        self._reached("delegate_drafts")
        return outcome

    @activity.defn(name=DELEGATE_TICKET)
    async def delegate_ticket(self, request: dict[str, Any]) -> dict[str, Any]:
        return await self._resumable(
            None,
            request["action"]["action_id"],
            lambda **resume: delegate_proposal(
                self._deps, request["state"], request["action"], request["usage"], **resume
            ),
        )

    @activity.defn(name=SIDE_EFFECT)
    async def side_effect(self, request: dict[str, Any]) -> dict[str, Any]:
        record = request["record"]
        # open_ticket shares its action id with propose_ticket, and a re-approved action after
        # approval_expired gets a new approval jti: skill + action + jti prefix keep every id apart.
        jti = str(record.get("approval_jti_sha256", ""))[:12]
        key = f"{record['skill']}-{record['action_id']}" + (f"-{jti}" if jti else "")
        return await self._resumable(
            "side_effect.after_send",
            key,
            lambda **resume: execute_side_effect(self._deps, record, **resume),
        )

    @activity.defn(name=OPEN_REVIEW)
    async def open_review(self, request: dict[str, Any]) -> dict[str, Any]:
        """The ``review-request.v1`` to publish, its timers and the approver keys to pin."""
        await self._gate()
        with span("open_review", attributes={"mesh.stage": "pending"}):
            if self._approver_jwks is None:
                raise ApplicationError("no approver JWKS is pinned", non_retryable=True)
            incident = request["incident"]
            agents = {
                skill: self._deps.registry.agent_for(skill)
                for skill, wanted in (("publish_notice", "drafts"), ("open_ticket", "proposals"))
                if request[wanted]
            }
            timers = self._review_timers or self._deps.policy.review_timers(incident["severity"])
            opened = datetime.fromisoformat(request["opened_at"])
            at = [(opened + timedelta(seconds=s)).isoformat() for s in timers]
            document = {
                "review_id": request["review_id"],
                "incident_id": incident["incident_id"],
                "stage": "pending",
                "opened_at": request["opened_at"],
                "remind_at": at[0],
                "escalate_at": at[1],
                "deadline": at[2],
                "actions": proposed_actions(request["drafts"], request["proposals"], agents),
            }
            validate("review-request.v1", document)
            return {
                "request": document,
                "timers": list(timers),
                "jwks": self._approver_jwks,
                "min_approval_seconds": self._deps.policy.min_approval_seconds,
            }

    @activity.defn(name=REPORT_REVIEWED)
    async def report_reviewed(self, state: IncidentState) -> IncidentState:
        await self._gate()
        return reviewed_report(state)

    async def _resumable(
        self,
        fault: str | None,
        key: str,
        delegate: Callable[..., Awaitable[dict[str, Any]]],
    ) -> dict[str, Any]:
        """One delegation with a message id fixed by (workflow, ``key``), resumed by task id."""
        await self._gate()
        info = activity.info()
        recorded: str | None = info.heartbeat_details[0] if info.heartbeat_details else None
        remote = {"task_id": recorded}

        async def on_task(task_id: str) -> None:
            remote["task_id"] = task_id
            activity.heartbeat(task_id)
            if fault is not None and self._fault == fault and recorded is None:
                await self._stop()

        return await self._heartbeating(
            delegate(
                message_id=f"msg-{info.workflow_id}-{key}",
                task_id=recorded,
                on_task=on_task,
                raise_unavailable=info.attempt < DELEGATION_ATTEMPTS,
            ),
            lambda: () if remote["task_id"] is None else (remote["task_id"],),
        )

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
