"""Property tests of the review (PR 7): random submissions against the workflow on the test server.

Each example runs one incident to its review and plays a random sequence of submissions, valid or
not (tampered payload, another action's token, expired, wrong audience, a jti replayed for another
action, edits signed over the edited or the original payload, redeliveries, stale reviews), then
lets the rest be rejected or expire. The fake agents record every side-effect call, and whatever
happened the invariants hold: every side-effect call carries a valid approval for exactly the
payload delivered, each approved action runs once, and rejected or expired actions never run.
``uv run --frozen pytest tests/workflow/test_review_properties.py --hypothesis-show-statistics``
prints how often each move was accepted or refused.
"""

import asyncio
import uuid
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

import jwt
import pytest
from a2a.server.context import ServerCallContext
from hypothesis import HealthCheck, event, given, settings
from hypothesis import strategies as st
from temporalio.testing import WorkflowEnvironment

from a2a_mesh.adapters.a2a_client import from_struct
from a2a_mesh.contracts import canonical_sha256
from a2a_mesh.diagnosis.task_state import TaskStateStore
from a2a_mesh.diagnosis.temporal_runner import ReviewRefused, TemporalRunner
from a2a_mesh.security.approvals import Binding, parse_jwks, verify_approval
from tests.support.fake_comms import FakeComms
from tests.support.fake_ops import FakeOps
from tests.support.graph import make_deps
from tests.support.temporal import (
    APPROVER,
    decide_all,
    env_now,
    fresh_incident,
    request_for,
    review_of,
    running_worker,
    task_ref,
)

MOVES = (
    "approve",
    "reject",
    "edit",
    "edit_signed_as_proposed",
    "tampered",
    "other_action",
    "expired",
    "wrong_audience",
    "replayed_jti",
    "redelivery",
    "stale",
)
PAYLOAD_KEYS = {"publish_notice": "notice", "open_ticket": "proposal"}


@dataclass
class Model:
    """What the review must have accepted so far: action id -> (decision, payload, jti)."""

    review: dict[str, Any]
    decided: dict[str, tuple[str, Any, str | None]] = field(default_factory=dict)
    last_accepted: dict[str, Any] | None = None


def _edited(action: dict[str, Any]) -> dict[str, Any]:
    payload = dict(action["payload"])
    payload["title"] = payload["title"][:100] + " (revisat)"
    return payload


def _submission(model: Model, move: str, index: int, now: float) -> tuple[Any, str | None, Any]:
    """(submission, the refusal code expected or None, what accepting it decides)."""
    actions = model.review["actions"]
    action = actions[index % len(actions)]
    other = actions[(index + 1) % len(actions)]
    rid = model.review["review_id"]
    decided = action["action_id"] in model.decided
    if move == "stale":
        item: dict[str, Any] = {"review": {"action_id": action["action_id"], "decision": "reject"}}
        return {"review_id": "rev-0000000000000000-1", "decisions": [item]}, "review_stale", None
    if move == "redelivery":
        if model.last_accepted is None:
            return {"review_id": rid, "decisions": []}, "submission_malformed", None
        return model.last_accepted, None, None
    review_item: dict[str, Any] = {"action_id": action["action_id"], "decision": "approve"}
    payload = action["payload"]
    jti = str(uuid.uuid4())
    claims: dict[str, Any] = {"jti": jti}
    refusal: str | None = None
    if move == "reject":
        item = {"review": {**review_item, "decision": "reject"}}
        # Rejecting again repeats the decision exactly (no token): a redelivery, not a change.
        again = decided and model.decided[action["action_id"]][0] == "reject"
        return (
            {"review_id": rid, "decisions": [item]},
            "action_decided" if decided and not again else None,
            (
                action["action_id"],
                ("reject", payload, None),
            ),
        )
    if move in {"edit", "edit_signed_as_proposed"}:
        payload = _edited(action)
        review_item |= {"decision": "edit", "edited_payload": payload}
        signed = action["payload"] if move == "edit_signed_as_proposed" else payload
        refusal = "approval_payload" if move == "edit_signed_as_proposed" else None
    else:
        signed = payload
    if move == "tampered":
        signed, refusal = {**payload, "title": "Cap incidència"}, "approval_payload"
    elif move == "other_action":
        claims["act"], refusal = {"action_id": other["action_id"]}, "approval_action"
    elif move == "expired":
        now, refusal = now - 3600, "approval_expired"
    elif move == "wrong_audience":
        claims["aud"], refusal = ["diagnosis-agent"], "approval_audience"
    elif move == "replayed_jti":
        replayable = [j for a, (_, _, j) in model.decided.items() if j and a != action["action_id"]]
        if replayable:
            claims["jti"], refusal = replayable[0], "approval_jti_reused"
    token = APPROVER.approve(model.review, action, signed, now=now, **claims)
    item = {"review": review_item, "approval": token}
    if decided:
        refusal = "action_decided"  # checked before the approval
    decision = (action["action_id"], (review_item["decision"], payload, claims["jti"]))
    return {"review_id": rid, "decisions": [item]}, refusal, decision


def _check_call(call: dict[str, Any], skill: str, agent: str) -> None:
    payload = call[PAYLOAD_KEYS[skill]]
    binding = Binding(skill, call["action_id"], payload["incident_id"], canonical_sha256(payload))
    issued = jwt.decode(call["approval"], options={"verify_signature": False})["iat"]
    keys = parse_jwks(APPROVER.jwks)
    verify_approval(call["approval"], binding, keys=keys, audience=agent, now=issued + 5)


@pytest.mark.anyio
@settings(
    max_examples=20,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)
@given(
    moves=st.lists(
        st.tuples(st.sampled_from(MOVES), st.integers(min_value=0, max_value=2)),
        min_size=1,
        max_size=8,
    ),
    expire=st.booleans(),
)
async def test_every_side_effect_carries_a_valid_approval_for_exactly_its_payload(
    env: WorkflowEnvironment, store: TaskStateStore, moves: list[tuple[str, int]], expire: bool
) -> None:
    comms, ops = FakeComms(), FakeOps()
    queue, ref = f"properties-{uuid.uuid4().hex[:8]}", task_ref()
    deps = make_deps(comms, ops=ops)
    runner = TemporalRunner(env.client, store, deps.policy, task_queue=queue)
    async with running_worker(env.client, deps, store, task_queue=queue):
        wid = await runner.start(request_for(fresh_incident("renfe-r1-infrastructure")), ref)
        model = Model(await review_of(store, ref["task_id"]))
        for move, index in moves:
            submission, refusal, decision = _submission(model, move, index, await env_now(env))
            try:
                await runner.review(wid, submission)
                outcome = "accepted"
            except ReviewRefused as refused:
                outcome = refused.code
            event(f"{move}: {outcome}")
            allowed = {refusal or "accepted"}
            if len(model.decided) == len(model.review["actions"]):
                # Everything decided: the run may have closed the review, or even finished.
                allowed |= {"review_stale", "review_closed"}
            assert outcome in allowed, move
            if outcome != "accepted":
                continue
            if decision is not None:
                model.decided[decision[0]] = decision[1]
            model.last_accepted = submission
        undecided = [a for a in model.review["actions"] if a["action_id"] not in model.decided]
        if undecided and expire:
            # Skip time only once the accepted side effects ran and the run waits for the rest:
            # skipping hours over an activity in flight times it out, which real time never does.
            async with asyncio.timeout(30):
                while len((await review_of(store, ref["task_id"]))["actions"]) != len(undecided):  # noqa: ASYNC110 - polls the task store
                    await asyncio.sleep(0.05)
            await env.sleep(timedelta(hours=4))
        elif undecided:
            rest = {**model.review, "actions": undecided}
            await runner.review(wid, decide_all(rest, now=await env_now(env)))
            for action in undecided:
                model.decided[action["action_id"]] = ("reject", action["payload"], None)
        await env.client.get_workflow_handle(wid).result()
    calls = [("publish_notice", "comms-agent", c) for c in comms.publish_calls]
    calls += [("open_ticket", "ops-agent", c) for c in ops.open_calls]
    for skill, agent, call in calls:
        _check_call(call, skill, agent)  # valid, and for exactly the payload delivered
    ran = sorted(call["action_id"] for _, _, call in calls)
    approved = {
        action_id: payload
        for action_id, (decision, payload, _) in model.decided.items()
        if decision in {"approve", "edit"}
    }
    assert ran == sorted(approved)  # each approved action once; nothing rejected or expired
    for skill, _, call in calls:
        assert call[PAYLOAD_KEYS[skill]] == approved[call["action_id"]]
    task = await store.get(ref["task_id"], ServerCallContext())
    assert task is not None
    report = next(
        from_struct(a.parts[0].data) for a in task.artifacts if a.name == "incident-report"
    )
    for entry in report["review"]["decisions"]:
        decision = model.decided.get(entry["action_id"], ("none", None, None))[0]
        assert entry["decision"] == decision
        allowed = {"reject": {"rejected"}, "none": {"expired"}}.get(
            decision, {"published", "opened"}
        )
        assert entry["status"] in allowed
    event(f"side effects: {len(calls)}; expired: {expire and bool(undecided)}")
