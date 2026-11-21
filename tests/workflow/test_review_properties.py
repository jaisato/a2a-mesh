"""Property tests of the review (PR 7): random submissions against the workflow on the test server.

Each example runs one incident (two notices and a ticket proposal) to its review and plays a
random sequence of submissions of one to three decisions each, mixing valid ones (approve, edit,
reject) with invalid ones (a payload tampered after signing, another action's token, expired or
about to expire, another audience, a jti replayed for another action, an edit signed over the
original), plus stale reviews and exact redeliveries. A submission is taken or refused as a whole,
so the test replays the validator's rules on a model to know which. Then the rest is decided with
a random mix of approvals, edits and rejections, or left to expire. The fake agents record every
side-effect call and, after every step, every call so far carries a valid approval for exactly the
payload delivered; at the end each approved or edited action ran exactly once with its approved
payload, and nothing rejected or expired ran.

    uv run --frozen pytest tests/workflow/test_review_properties.py --hypothesis-show-statistics

prints how often each kind of submission was taken or refused and how many side effects ran.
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
    env_now,
    fresh_incident,
    request_for,
    review_of,
    running_worker,
    task_ref,
)

VALID = ("approve", "edit", "reject")
INVALID = (
    "edit_signed_as_proposed",
    "tampered",
    "other_action",
    "expired",
    "expiring",
    "wrong_audience",
    "replayed_jti",
)
REFUSAL = {
    "edit_signed_as_proposed": "approval_payload",
    "tampered": "approval_payload",
    "other_action": "approval_action",
    "expired": "approval_expired",
    "expiring": "approval_expiring",
    "wrong_audience": "approval_audience",
}
PAYLOAD_KEYS = {"publish_notice": "notice", "open_ticket": "proposal"}
ITEM = st.tuples(
    # Valid decisions three times as often as invalid ones, so side effects do happen.
    st.one_of(*[st.sampled_from(VALID)] * 3, st.sampled_from(INVALID)),
    st.integers(min_value=0, max_value=2),
)
SUBMISSION = st.one_of(
    *[st.lists(ITEM, min_size=1, max_size=3)] * 4,
    st.sampled_from([["stale"], ["redelivery"]]),
)


@dataclass
class Item:
    """One decision of a submission and what the validator must make of it on its own."""

    action_id: str
    decision: str
    payload: Any
    token: str | None
    jti: str | None
    refusal: str | None


@dataclass
class Model:
    """What the review accepted: action id -> (decision, payload, jti, token)."""

    review: dict[str, Any]
    decided: dict[str, tuple[str, Any, str | None, str | None]] = field(default_factory=dict)
    last_accepted: dict[str, Any] | None = None


def _edited(action: dict[str, Any]) -> dict[str, Any]:
    payload = dict(action["payload"])
    payload["title"] = payload["title"][:100] + " (revisat)"
    return payload


def _item(model: Model, kind: str, index: int, now: float, earlier: list[Item]) -> Item:
    actions = model.review["actions"]
    action, other = actions[index % len(actions)], actions[(index + 1) % len(actions)]
    aid = action["action_id"]
    if kind == "reject":
        return Item(aid, "reject", action["payload"], None, None, None)
    payload = _edited(action) if kind in {"edit", "edit_signed_as_proposed"} else action["payload"]
    decision = "edit" if kind in {"edit", "edit_signed_as_proposed"} else "approve"
    signed = action["payload"] if kind == "edit_signed_as_proposed" else payload
    claims: dict[str, Any] = {"jti": str(uuid.uuid4())}
    issued = now
    if kind == "tampered":
        signed = {**payload, "title": "Cap incidència"}
    elif kind == "other_action":
        claims["act"] = {"action_id": other["action_id"]}
    elif kind == "expired":
        issued = now - 3600
    elif kind == "expiring":
        issued = now - 500  # 100 s left: less than min_approval_seconds
    elif kind == "wrong_audience":
        claims["aud"] = ["diagnosis-agent"]
    elif kind == "replayed_jti":
        used = [j for a, (_, _, j, _) in model.decided.items() if j and a != aid]
        used += [i.jti for i in earlier if i.jti and i.action_id != aid]
        if used:
            claims["jti"] = used[0]
    token = APPROVER.approve(model.review, action, signed, now=issued, **claims)
    return Item(aid, decision, payload, token, claims["jti"], REFUSAL.get(kind))


def _payload_item(item: Item) -> dict[str, Any]:
    review: dict[str, Any] = {"action_id": item.action_id, "decision": item.decision}
    if item.decision == "edit":
        review["edited_payload"] = item.payload
    return {"review": review} if item.token is None else {"review": review, "approval": item.token}


def _expect(model: Model, items: list[Item]) -> tuple[str | None, list[Item]]:
    """The validator's verdict on a whole submission (check_submission's order of checks)."""
    seen: set[str] = set()
    jtis = {j: a for a, (_, _, j, _) in model.decided.items() if j}
    taken: list[Item] = []
    for item in items:
        if item.action_id in seen:
            return "action_duplicate", []
        seen.add(item.action_id)
        recorded = model.decided.get(item.action_id)
        if recorded is not None:
            same = recorded[0] == item.decision and recorded[3] == item.token
            if same and (item.decision != "edit" or recorded[1] == item.payload):
                continue  # a redelivery adds nothing
            return "action_decided", []
        if item.refusal is not None:
            return item.refusal, []
        if item.jti is not None:
            if jtis.get(item.jti, item.action_id) != item.action_id:
                return "approval_jti_reused", []
            jtis[item.jti] = item.action_id
        taken.append(item)
    return None, taken


def _check_call(call: dict[str, Any], skill: str, agent: str) -> None:
    payload = call[PAYLOAD_KEYS[skill]]
    binding = Binding(skill, call["action_id"], payload["incident_id"], canonical_sha256(payload))
    issued = jwt.decode(call["approval"], options={"verify_signature": False})["iat"]
    keys = parse_jwks(APPROVER.jwks)
    verify_approval(call["approval"], binding, keys=keys, audience=agent, now=issued + 5)


def _calls(comms: FakeComms, ops: FakeOps) -> list[tuple[str, dict[str, Any]]]:
    calls = [("publish_notice", c) for c in comms.publish_calls]
    calls += [("open_ticket", c) for c in ops.open_calls]
    for skill, call in calls:  # the invariant, after every step
        _check_call(call, skill, "comms-agent" if skill == "publish_notice" else "ops-agent")
    return calls


async def _submit(
    runner: TemporalRunner, wid: str, model: Model, shape: list[Any], now: float
) -> None:
    """Play one submission, check the verdict against the model and record what it took."""
    actions = model.review["actions"]
    taken: list[Item] = []
    if shape == ["stale"]:
        stale = _payload_item(_item(model, "reject", 0, now, []))
        submission: dict[str, Any] = {"review_id": "rev-0-0", "decisions": [stale]}
        refusal: str | None = "review_stale"
    elif shape == ["redelivery"]:
        if model.last_accepted is None:
            return
        submission, refusal = model.last_accepted, None
    else:
        items: list[Item] = []
        for kind, index in shape:
            items.append(_item(model, kind, index, now, items))
        submission = {
            "review_id": model.review["review_id"],
            "decisions": [_payload_item(i) for i in items],
        }
        refusal, taken = _expect(model, items)
    try:
        await runner.review(wid, submission)
        outcome = "accepted"
    except ReviewRefused as refused:
        outcome = refused.code
    allowed = {refusal or "accepted"}
    if len(model.decided) == len(actions):
        # Everything decided: the run may have closed the review, or even finished.
        allowed |= {"review_stale", "review_closed"}
    event(f"{len(submission['decisions'])} decision(s): {outcome}")
    assert outcome in allowed, (shape, outcome)
    if outcome == "accepted":
        for item in taken:
            model.decided[item.action_id] = (item.decision, item.payload, item.jti, item.token)
        model.last_accepted = submission


@pytest.mark.anyio
@settings(
    max_examples=25,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)
@given(
    moves=st.lists(SUBMISSION, min_size=1, max_size=6),
    finale=st.lists(st.sampled_from(VALID), min_size=3, max_size=3),
    expire=st.integers(min_value=0, max_value=3).map(lambda n: n == 3),  # one in four expires
)
async def test_every_side_effect_carries_a_valid_approval_for_exactly_its_payload(
    env: WorkflowEnvironment,
    store: TaskStateStore,
    moves: list[list[Any]],
    finale: list[str],
    expire: bool,
) -> None:
    comms, ops = FakeComms(), FakeOps()
    queue, ref = f"properties-{uuid.uuid4().hex[:8]}", task_ref()
    deps = make_deps(comms, ops=ops)
    runner = TemporalRunner(env.client, store, deps.policy, task_queue=queue)
    async with running_worker(env.client, deps, store, task_queue=queue):
        wid = await runner.start(request_for(fresh_incident("renfe-r1-infrastructure")), ref)
        model = Model(await review_of(store, ref["task_id"]))
        actions = model.review["actions"]
        for shape in moves:
            await _submit(runner, wid, model, shape, await env_now(env))
            _calls(comms, ops)
        undecided = [i for i, a in enumerate(actions) if a["action_id"] not in model.decided]
        if undecided and expire:
            # Skip time only once the accepted side effects ran and the run waits for the rest:
            # skipping hours over an activity in flight times it out, which real time never does.
            async with asyncio.timeout(30):
                while len((await review_of(store, ref["task_id"]))["actions"]) != len(undecided):  # noqa: ASYNC110 - polls the task store
                    await asyncio.sleep(0.05)
            await env.sleep(timedelta(hours=4))
        elif undecided:
            await _submit(
                runner, wid, model, [(finale[i], i) for i in undecided], await env_now(env)
            )
        await env.client.get_workflow_handle(wid).result()
    calls = _calls(comms, ops)
    approved = {
        action_id: payload
        for action_id, (decision, payload, _, _) in model.decided.items()
        if decision in {"approve", "edit"}
    }
    assert sorted(call["action_id"] for _, call in calls) == sorted(approved)  # once each
    for skill, call in calls:
        assert call[PAYLOAD_KEYS[skill]] == approved[call["action_id"]]  # exactly as approved
    task = await store.get(ref["task_id"], ServerCallContext())
    assert task is not None
    report = next(
        from_struct(a.parts[0].data) for a in task.artifacts if a.name == "incident-report"
    )
    for entry in report["review"]["decisions"]:
        decision = model.decided.get(entry["action_id"], ("none", None, None, None))[0]
        assert entry["decision"] == decision
        allowed = {"reject": {"rejected"}, "none": {"expired"}}.get(
            decision, {"published", "opened"}
        )
        assert entry["status"] in allowed
    event(f"side effects per example: {len(calls)}")
