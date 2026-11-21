"""``IncidentResponseWorkflow``: the incident graph as a durable Temporal workflow (ADR-0005).

The workflow walks the same topology as ``build_graph`` (gather_context -> diagnose -> plan_actions
-> [delegate_drafts] -> report) with each LLM or tool node as an activity, the same pure routing
function (``route_after_plan``) and the same delegation loop (``delegate_all``), whose one
``draft_notice`` call per action is the delegation activity. Completed activities are never run
again: a worker that dies mid-incident is replaced and the workflow resumes from its history, so
tokens are not paid twice. The state, and with it the token ledger, lives in the workflow.

Human review (PR 7, ADR-0007), the path of every run started since (``workflow.patched``, so
the histories of PR 6 still replay): ops-agent proposes the tickets next to the drafts, then the
run publishes its tasks as ``TASK_STATE_INPUT_REQUIRED`` with a ``review-request.v1`` artifact and
waits for the ``review`` Update, whose validator rejects (before anything enters the history) any
submission ``a2a_mesh.diagnosis.review.check_submission`` refuses: stale review, unknown or
repeated action, an approval that does not verify against the approver keys pinned when the review
opened or does not bind the exact payload. Accepted approvals and edits run their side effect
(``publish_notice`` on comms, ``open_ticket`` on ops) through a resumable delegation; rejections
are recorded. Durable timers remind at ``remind_after``, escalate at ``escalate_after`` and at
``expire_after`` cancel every undecided action: nothing is ever approved automatically. The report
is then ``incident-report.v2``.

Every state change is published to the A2A tasks following the incident (an idempotent activity
with a monotonic sequence). The workflow id is derived from the incident id, so a repeated
incident attaches to the running workflow (``attach`` signal) instead of starting a second one.
The code here is deterministic: no clock (``workflow.now()``), randomness or I/O.
"""

import asyncio
import hashlib
import operator
from datetime import datetime, timedelta
from typing import Annotated, Any, Final, get_args, get_origin, get_type_hints

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError, is_cancelled_exception

with workflow.unsafe.imports_passed_through():
    from a2a_mesh.diagnosis.graph import IncidentState, delegate_all, route_after_plan
    from a2a_mesh.diagnosis.review import ReviewRejected, check_submission, review_id
    from a2a_mesh.diagnosis.task_state import TaskRef
    from a2a_mesh.security.approvals import parse_jwks
    from a2a_mesh.telemetry.metrics import ESCALATIONS, INCIDENTS_COMPLETED, INCIDENTS_STARTED

__all__ = [
    "ATTACH_SIGNAL",
    "DELEGATE",
    "DELEGATE_TICKET",
    "DELEGATION_ATTEMPTS",
    "HITL_PATCH",
    "LLM_NODES",
    "OPEN_REVIEW",
    "PUBLISH",
    "REPORT",
    "REPORT_REVIEWED",
    "REVIEW_UPDATE",
    "SIDE_EFFECT",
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
# The human-review path (PR 7).
HITL_PATCH: Final = "hitl-review"
REVIEW_UPDATE: Final = "review"
DELEGATE_TICKET: Final = "delegate_ticket"
OPEN_REVIEW: Final = "open_review"
SIDE_EFFECT: Final = "side_effect"
REPORT_REVIEWED: Final = "report_reviewed"
AWAITING: Final = "awaiting human review"
_STAGES: Final = (("reminded", "review reminder"), ("escalated", "review escalated"))
# 6 attempts with 2s/4s/8s/16s/30s exponential backoff (~60s total): survives a cold JVM restart of
# comms-agent (~15s) during delegation without silently degrading to outcome="partial".
DELEGATION_ATTEMPTS: Final = 6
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
        # The review (PR 7): None until it opens and again once it closes.
        self._review: dict[str, Any] | None = None
        self._actions: dict[str, dict[str, Any]] = {}
        self._keys: dict[str, Any] = {}
        self._min_remaining: float = 0
        self._decided: dict[str, dict[str, Any]] = {}
        self._results: dict[str, dict[str, Any]] = {}
        self._queue: list[str] = []  # accepted decisions whose side effect has not run yet
        self._fresh = False  # a task attached while the run waits for its review

    @workflow.signal(name=ATTACH_SIGNAL)
    def attach(self, task: TaskRef) -> None:
        """Another A2A task for the same incident follows this run (deduplication)."""
        if all(known["task_id"] != task["task_id"] for known in self._tasks):
            self._tasks.append(task)
            self._fresh = self._review is not None  # it must see the review, not wait for it

    @workflow.update(name=REVIEW_UPDATE)
    def review(self, submission: dict[str, Any]) -> dict[str, Any]:
        """Record the decisions of a ``review-submission.v1`` the validator accepted."""
        for record in self._check(submission):
            self._decided[record["action_id"]] = record
            self._queue.append(record["action_id"])
        return {
            "review_id": submission["review_id"],
            "decided": sorted(self._decided),
            "undecided": self._undecided(),
        }

    @review.validator
    def _validate_review(self, submission: dict[str, Any]) -> None:
        self._check(submission)

    def _check(self, submission: dict[str, Any]) -> list[dict[str, Any]]:
        try:
            return check_submission(
                submission,
                review=self._review,
                actions=self._actions,
                decided=self._decided,
                keys=self._keys,
                now=workflow.now().timestamp(),
                min_remaining=self._min_remaining,
            )
        except ReviewRejected as rejection:
            # The code only: the client sees why, and the submission is never echoed.
            raise ApplicationError(
                rejection.code, type="ReviewRejected", non_retryable=True
            ) from None

    def _undecided(self) -> list[str]:
        return [action_id for action_id in self._actions if action_id not in self._decided]

    @workflow.run
    async def run(self, start: dict[str, Any]) -> dict[str, Any]:
        """``start``: the initial ``IncidentState`` and the A2A task that started the incident."""
        self.attach(start["task"])
        if not workflow.unsafe.is_replaying():
            INCIDENTS_STARTED.add(1)
        state: IncidentState = start["state"]
        try:
            for node in LLM_NODES:
                state = merge(state, await self._node(node, state))
                await self._publish("working", f"{node} finished")
            if workflow.patched(HITL_PATCH):
                state = await self._reviewed(state)
            else:  # runs started before PR 7: no review, incident-report.v1
                if route_after_plan(state) == "delegate_drafts":
                    state = merge(state, await delegate_all(state, self._delegator(state)))
                    await self._publish("working", "delegate_drafts finished")
                state = merge(state, await self._node(REPORT, state))
        except (ActivityError, asyncio.CancelledError) as error:
            if is_cancelled_exception(error):
                # A cancelled run still tells its followers; a terminated one cannot (the
                # reconciler of PR 14 closes those tasks).
                if not workflow.unsafe.is_replaying():
                    INCIDENTS_COMPLETED.add(1, {"mesh.outcome": "canceled"})
                await self._publish_terminal("canceled", "incident run canceled")
                raise
            if not workflow.unsafe.is_replaying():
                INCIDENTS_COMPLETED.add(1, {"mesh.outcome": "failed"})
            await self._publish_terminal("failed", "incident run failed")
            raise ApplicationError("incident run failed", non_retryable=True) from error
        await self._publish_terminal("completed", None, state)
        return {"seq": self._seq, "state": state}

    async def _reviewed(self, state: IncidentState) -> IncidentState:
        if route_after_plan(state) == "delegate_drafts":
            update = await delegate_all(
                state, self._delegator(state), self._delegator(state, DELEGATE_TICKET)
            )
            state = merge(state, update)
            await self._publish("working", "delegate_drafts finished")
        if state.get("drafts") or state.get("proposals"):
            state = merge(state, await self._await_review(state))
        return merge(state, await self._node(REPORT_REVIEWED, state))

    async def _await_review(self, state: IncidentState) -> IncidentState:
        """Open the review, wait for decisions or timers, run what is approved; never approve."""
        opened_at = workflow.now()
        opened: dict[str, Any] = await workflow.execute_activity(  # type: ignore[call-overload]
            OPEN_REVIEW,
            {
                "review_id": review_id(workflow.info().workflow_id, workflow.info().run_id),
                "opened_at": opened_at.isoformat(),
                "incident": state["request"]["incident"],
                "drafts": state.get("drafts", []),
                "proposals": state.get("proposals", []),
            },
            **_NODE,
        )
        request: dict[str, Any] = opened["request"]
        self._keys = parse_jwks(opened["jwks"])
        self._min_remaining = opened.get("min_approval_seconds", 0)  # absent before PR 7a review
        self._actions = {action["action_id"]: action for action in request["actions"]}
        marks = [opened_at + timedelta(seconds=seconds) for seconds in opened["timers"]]
        deadline = marks[-1]
        self._review = {
            "review_id": request["review_id"],
            "incident_id": request["incident_id"],
            "expires_at": deadline.timestamp(),
        }
        stage, reached = "pending", 0  # reached: how many of remind, escalate, expire passed
        await self._publish_review(state, request, stage, AWAITING)
        while self._undecided() or self._queue:
            if self._queue:
                await self._apply()
                if self._undecided() and workflow.now() < deadline:
                    await self._publish_review(state, request, stage, AWAITING)
                continue
            if workflow.now() >= deadline:
                break
            if self._fresh:
                self._fresh = False
                await self._publish_review(state, request, stage, AWAITING)
                continue
            if await self._woken(marks[reached]) or self._queue:
                continue  # a decision accepted before the deadline is applied first
            if reached == len(_STAGES) or workflow.now() >= deadline:
                break  # expire_after: cancel what nobody decided
            stage, text = _STAGES[reached]
            reached += 1
            if not workflow.unsafe.is_replaying():
                ESCALATIONS.add(1, {"mesh.stage": stage})
            await self._publish_review(state, request, stage, text)
        if self._undecided() and not workflow.unsafe.is_replaying():
            ESCALATIONS.add(1, {"mesh.stage": "expired"})
        self._review = None  # closed: every later submission is stale
        return self._closing(request, opened_at, reached)

    async def _woken(self, until: datetime) -> bool:
        """Wait for a decision or a new follower until ``until``; False when the time came."""
        remaining = (until - workflow.now()).total_seconds()
        if remaining <= 0:
            return False
        try:
            await workflow.wait_condition(
                lambda: bool(self._queue) or self._fresh, timeout=timedelta(seconds=remaining)
            )
        except TimeoutError:
            return False
        return True

    async def _apply(self) -> None:
        await self._publish("working", "applying review decisions")
        while self._queue:
            action_id = self._queue.pop(0)
            record = self._decided[action_id]
            if record["decision"] == "reject":
                self._results[action_id] = {"status": "rejected"}
                continue
            outcome: dict[str, Any] = await workflow.execute_activity(  # type: ignore[call-overload]
                SIDE_EFFECT, {"record": record}, **_DELEGATION
            )
            if outcome.get("reason") == "approval_expired":
                # Expired before the agent took it, so nothing happened: a human may decide again.
                del self._decided[action_id]
                continue
            self._results[action_id] = outcome

    def _closing(self, request: dict[str, Any], opened_at: datetime, reached: int) -> IncidentState:
        decisions: list[dict[str, Any]] = []
        for action in request["actions"]:
            entry = {key: action[key] for key in ("action_id", "skill", "agent", "payload_sha256")}
            record = self._decided.get(action["action_id"])
            if record is None:
                decisions.append({**entry, "decision": "none", "status": "expired"})
                continue
            result = self._results[action["action_id"]]
            entry |= {"decision": record["decision"], "payload_sha256": record["payload_sha256"]}
            if record["decision"] != "reject":
                entry |= {
                    "approver": record["approver"],
                    "approval_jti_sha256": record["approval_jti_sha256"],
                }
            for key in ("status", "notice_id", "ticket_id", "error"):
                if key in result:
                    entry[key] = result[key]
            decisions.append(entry)
        outputs = [
            result["output"]
            for action_id in self._actions
            if "output" in (result := self._results.get(action_id, {}))
        ]
        return {
            "review": {
                "review_id": request["review_id"],
                "opened_at": opened_at.isoformat(),
                "closed_at": workflow.now().isoformat(),
                "reminded": reached >= 1,
                "escalated": reached >= 2,  # remind, then escalate
                "decisions": decisions,
            },
            "published": [o for o in outputs if "notice_id" in o],
            "tickets": [o for o in outputs if "ticket_id" in o],
            "steps": ["review"],
        }

    async def _publish_review(
        self, state: IncidentState, request: dict[str, Any], stage: str, text: str
    ) -> None:
        """``input-required`` with what the reviewer needs: the review and what it is about."""
        undecided = set(self._undecided())
        self._seq += 1
        review = {
            **request,
            "stage": stage,
            "actions": [a for a in request["actions"] if a["action_id"] in undecided],
        }
        await self._send(
            list(self._tasks),
            "input-required",
            text,
            None,
            {
                "diagnosis": state["diagnosis"],
                "plan": state["plan"],
                "drafts": state.get("drafts", []),
                "proposals": state.get("proposals", []),
                "request": review,
            },
        )

    async def _node(self, name: str, state: IncidentState) -> IncidentState:
        update: IncidentState = await workflow.execute_activity(name, state, **_NODE)  # type: ignore[call-overload]
        return update

    def _delegator(self, state: IncidentState, activity: str = DELEGATE) -> Any:
        async def one(action: dict[str, Any], usage: list[dict[str, Any]]) -> dict[str, Any]:
            request = {"state": state, "action": action, "usage": usage}
            outcome: dict[str, Any] = await workflow.execute_activity(  # type: ignore[call-overload]
                activity, request, **_DELEGATION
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
        self,
        tasks: list[TaskRef],
        state: str,
        text: str | None,
        final: IncidentState | None,
        review: dict[str, Any] | None = None,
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
        if review is not None:  # absent otherwise: the histories of PR 6 keep their inputs
            update["review"] = review
        await workflow.execute_activity(PUBLISH, update, **_PUBLISH)  # type: ignore[call-overload]
