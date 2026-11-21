"""The human review of IncidentResponseWorkflow (PR 7, ADR-0007) on the time-skipping server."""

import asyncio
import uuid
from datetime import timedelta
from typing import Any

import jwt
import pytest
from a2a.server.context import ServerCallContext
from a2a.types import TaskState
from temporalio.testing import WorkflowEnvironment

from a2a_mesh.adapters.a2a_client import from_struct
from a2a_mesh.contracts import canonical_sha256, validate
from a2a_mesh.diagnosis.task_state import TaskStateStore
from a2a_mesh.diagnosis.temporal_runner import ReviewRefused, TemporalRunner
from a2a_mesh.security.approvals import Binding, parse_jwks, verify_approval
from tests.support.approvals import TestApprover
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

CONTEXT = ServerCallContext()
R1 = "renfe-r1-infrastructure"


def _queue() -> str:
    return f"review-{uuid.uuid4().hex[:8]}"


async def _report(store: TaskStateStore, task_id: str) -> dict[str, Any]:
    task = await store.get(task_id, CONTEXT)
    assert task is not None
    assert task.status.state == TaskState.TASK_STATE_COMPLETED
    artifacts = {a.name: from_struct(a.parts[0].data) for a in task.artifacts}
    for artifact in task.artifacts:
        validate(from_struct(artifact.metadata)["mesh.contract"], artifacts[artifact.name])
    report: dict[str, Any] = artifacts["incident-report"]
    validate("incident-report.v2", report)
    return report


def _verified(call: dict[str, Any], payload_key: str, skill: str, agent: str) -> None:
    """The invariant: a side effect carries a valid approval for exactly the payload delivered."""
    payload = call[payload_key]
    binding = Binding(skill, call["action_id"], payload["incident_id"], canonical_sha256(payload))
    keys = parse_jwks(APPROVER.jwks)
    verify_approval(call["approval"], binding, keys=keys, audience=agent, now=call_time(call))


def call_time(call: dict[str, Any]) -> float:
    """When the call happened, near enough: the token's own iat (the fakes keep no clock)."""
    claims = jwt.decode(call["approval"], options={"verify_signature": False})
    return float(claims["iat"]) + 5


@pytest.mark.anyio
async def test_approving_everything_publishes_each_notice_and_opens_the_ticket(
    env: WorkflowEnvironment, store: TaskStateStore
) -> None:
    comms, ops, queue, ref = FakeComms(), FakeOps(), _queue(), task_ref()
    deps = make_deps(comms, ops=ops)
    runner = TemporalRunner(env.client, store, deps.policy, task_queue=queue)
    async with running_worker(env.client, deps, store, task_queue=queue):
        wid = await runner.start(request_for(fresh_incident(R1)), ref)
        review = await review_of(store, ref["task_id"])
        assert comms.publish_calls == ops.open_calls == []  # nothing before the approval
        validate("review-request.v1", review)
        assert [a["skill"] for a in review["actions"]] == [
            "publish_notice",
            "publish_notice",
            "open_ticket",
        ]
        result = await runner.review(wid, decide_all(review, "approve", now=await env_now(env)))
        await env.client.get_workflow_handle(wid).result()
    assert result["undecided"] == []
    report = await _report(store, ref["task_id"])
    assert report["outcome"] == "completed"
    statuses = [d["status"] for d in report["review"]["decisions"]]
    assert statuses == ["published", "published", "opened"]
    assert len(comms.publish_calls) == 2
    assert len(ops.open_calls) == 1
    for call in comms.publish_calls:
        _verified(call, "notice", "publish_notice", "comms-agent")
    _verified(ops.open_calls[0], "proposal", "open_ticket", "ops-agent")
    with pytest.raises(ReviewRefused) as refused:
        await runner.review(wid, decide_all(review, "approve", now=await env_now(env)))
    assert refused.value.code == "review_closed"


async def _open(
    env: WorkflowEnvironment,
    store: TaskStateStore,
    comms: FakeComms,
    ops: FakeOps,
    queue: str,
    name: str = R1,
) -> tuple[TemporalRunner, str, dict[str, Any], dict[str, Any]]:
    """Start an incident and wait for its review: (runner, workflow id, task ref, review)."""
    deps = make_deps(comms, ops=ops)
    runner = TemporalRunner(env.client, store, deps.policy, task_queue=queue)
    ref = task_ref()
    wid = await runner.start(request_for(fresh_incident(name)), ref)
    return runner, wid, dict(ref), await review_of(store, ref["task_id"])


def _item(
    review: dict[str, Any], action: dict[str, Any], decision: str, now: float, **kw: Any
) -> Any:
    item: dict[str, Any] = {"review": {"action_id": action["action_id"], "decision": decision}}
    if decision == "edit":
        item["review"]["edited_payload"] = kw.pop("edited")
    if decision != "reject":
        payload = item["review"].get("edited_payload")
        item["approval"] = kw.pop("approval", None) or APPROVER.approve(
            review, action, payload, now=now
        )
    return item


@pytest.mark.anyio
async def test_an_edited_notice_is_published_as_edited_and_a_rejected_ticket_never_opens(
    env: WorkflowEnvironment, store: TaskStateStore
) -> None:
    comms, ops, queue = FakeComms(), FakeOps(), _queue()
    deps = make_deps(comms, ops=ops)
    async with running_worker(env.client, deps, store, task_queue=queue):
        runner, wid, ref, review = await _open(env, store, comms, ops, queue)
        ca, es, ticket = review["actions"]
        now = await env_now(env)
        edited = {**ca["payload"], "title": "R1: retards per una avaria"}
        submission = {
            "review_id": review["review_id"],
            "decisions": [
                _item(review, ca, "edit", now, edited=edited),
                _item(review, es, "approve", now),
                _item(review, ticket, "reject", now),
            ],
        }
        await runner.review(wid, submission)
        await env.client.get_workflow_handle(wid).result()
    report = await _report(store, ref["task_id"])
    decisions = {d["action_id"]: d for d in report["review"]["decisions"]}
    assert decisions[ca["action_id"]]["decision"] == "edit"
    assert decisions[ca["action_id"]]["payload_sha256"] == canonical_sha256(edited)
    assert decisions[ticket["action_id"]]["status"] == "rejected"
    assert "approver" not in decisions[ticket["action_id"]]
    assert [call["notice"] for call in comms.publish_calls] == [edited, es["payload"]]
    assert ops.open_calls == []
    assert report["outcome"] == "completed"


@pytest.mark.anyio
async def test_decisions_may_come_in_parts_and_the_rest_waits(
    env: WorkflowEnvironment, store: TaskStateStore
) -> None:
    comms, ops, queue = FakeComms(), FakeOps(), _queue()
    deps = make_deps(comms, ops=ops)
    async with running_worker(env.client, deps, store, task_queue=queue):
        runner, wid, ref, review = await _open(env, store, comms, ops, queue)
        ticket, now = review["actions"][2], await env_now(env)
        first = {
            "review_id": review["review_id"],
            "decisions": [_item(review, ticket, "approve", now)],
        }
        assert (await runner.review(wid, first))["undecided"] == [
            a["action_id"] for a in review["actions"][:2]
        ]
        await runner.review(wid, first)  # a redelivery of the same decision adds nothing
        rest = await review_of(store, ref["task_id"])
        assert [a["action_id"] for a in rest["actions"]] == [
            a["action_id"] for a in review["actions"][:2]
        ]
        assert len(ops.open_calls) == 1  # the approved ticket did not wait for the notices
        await runner.review(wid, decide_all(rest, "reject", now=await env_now(env)))
        await env.client.get_workflow_handle(wid).result()
    report = await _report(store, ref["task_id"])
    assert [d["status"] for d in report["review"]["decisions"]] == [
        "rejected",
        "rejected",
        "opened",
    ]
    assert comms.publish_calls == []
    assert len(ops.open_calls) == 1


@pytest.mark.anyio
async def test_nobody_deciding_reminds_escalates_and_cancels_everything(
    env: WorkflowEnvironment, store: TaskStateStore
) -> None:
    """renfe-r1-infrastructure is WARNING: remind at 15 min, escalate at 45, cancel at 180."""
    comms, ops, queue = FakeComms(), FakeOps(), _queue()
    deps = make_deps(comms, ops=ops)
    async with running_worker(env.client, deps, store, task_queue=queue):
        runner, wid, ref, review = await _open(env, store, comms, ops, queue)
        assert review["stage"] == "pending"
        await env.sleep(timedelta(minutes=16))
        assert (await review_of(store, ref["task_id"], "review reminder"))["stage"] == "reminded"
        await env.sleep(timedelta(minutes=30))
        assert (await review_of(store, ref["task_id"], "review escalated"))["stage"] == "escalated"
        await env.sleep(timedelta(hours=3))  # to the deadline
        await env.client.get_workflow_handle(wid).result()
        with pytest.raises(ReviewRefused) as refused:
            await runner.review(wid, decide_all(review, "approve", now=await env_now(env)))
    assert refused.value.code == "review_closed"
    report = await _report(store, ref["task_id"])
    assert report["outcome"] == "expired"
    assert report["review"]["reminded"]
    assert report["review"]["escalated"]
    assert {(d["decision"], d["status"]) for d in report["review"]["decisions"]} == {
        ("none", "expired")
    }
    assert comms.publish_calls == ops.open_calls == []  # never approved automatically


@pytest.mark.anyio
async def test_a_refused_side_effect_is_recorded_and_the_report_is_partial(
    env: WorkflowEnvironment, store: TaskStateStore
) -> None:
    comms, ops, queue = FakeComms(), FakeOps(open_mode="reject"), _queue()
    deps = make_deps(comms, ops=ops)
    async with running_worker(env.client, deps, store, task_queue=queue):
        runner, wid, ref, review = await _open(env, store, comms, ops, queue)
        await runner.review(wid, decide_all(review, "approve", now=await env_now(env)))
        await env.client.get_workflow_handle(wid).result()
    report = await _report(store, ref["task_id"])
    ticket = report["review"]["decisions"][2]
    assert ticket["status"] == "failed"
    assert ticket["error"].endswith("TASK_STATE_REJECTED: approval_payload")
    assert report["outcome"] == "partial"


@pytest.mark.anyio
async def test_the_validator_refuses_every_bad_submission_before_it_enters_the_history(
    env: WorkflowEnvironment, store: TaskStateStore
) -> None:
    comms, ops, queue = FakeComms(), FakeOps(), _queue()
    deps = make_deps(comms, ops=ops)
    stranger = TestApprover()
    async with running_worker(env.client, deps, store, task_queue=queue):
        runner, wid, _ref, review = await _open(env, store, comms, ops, queue)
        ca, es, ticket = review["actions"]
        now = await env_now(env)
        rid = review["review_id"]

        def one(item: Any) -> dict[str, Any]:
            return {"review_id": rid, "decisions": [item]}

        def approve(action: dict[str, Any], **changes: Any) -> Any:
            token = APPROVER.approve(review, action, now=now, **changes)
            return {
                "review": {"action_id": action["action_id"], "decision": "approve"},
                "approval": token,
            }

        def edit(action: dict[str, Any], edited: Any, signed: Any = None) -> Any:
            token = APPROVER.approve(review, action, edited if signed is None else signed, now=now)
            review_item = {
                "action_id": action["action_id"],
                "decision": "edit",
                "edited_payload": edited,
            }
            return {"review": review_item, "approval": token}

        shared_jti = str(uuid.uuid4())
        tampered = {**ca["payload"], "body": "Tot funciona amb normalitat."}
        cases = {
            "submission_malformed": {"review_id": rid, "decisions": []},
            "review_stale": {**one(approve(ca)), "review_id": "rev-0000000000000000-1"},
            "action_unknown": one(
                {**approve(ca), "review": {"action_id": "act-unknown-1", "decision": "approve"}}
            ),
            "action_duplicate": {"review_id": rid, "decisions": [approve(ca), approve(ca)]},
            "approval_payload": one(
                approve(ca, act={"payload_sha256": canonical_sha256(tampered)})
            ),
            "approval_audience": one(approve(ca, aud=["ops-agent"])),
            "approval_skill": one(approve(ca, act={"skill": "open_ticket"})),
            "approval_action": one(
                {**approve(es), "review": {"action_id": ca["action_id"], "decision": "approve"}}
            ),
            "approval_incident": one(approve(ca, act={"incident_id": "rp-20261120-0800-r1"})),
            "approval_role": one(approve(ca, roles=["incident-viewer"])),
            "approval_expired": one(
                {**approve(ca), "approval": APPROVER.approve(review, ca, now=now - 3600)}
            ),
            "approval_unknown_key": one(
                {**approve(ca), "approval": stranger.approve(review, ca, now=now)}
            ),
            "edit_off_contract": one(edit(ca, {**ca["payload"], "title": ""})),
            "edit_identity": one(edit(ca, {**ca["payload"], "notice_id": "ntc-someone-else"})),
            "edit_drops_the_label": one(
                edit(ca, {**ca["payload"], "ai_disclosure": {"generated": True, "text": "Avís."}})
            ),
            "approval_expiring": one(
                {**approve(ca), "approval": APPROVER.approve(review, ca, now=now - 500)}
            ),
            "edit_payload_signed_as_proposed": one(edit(ca, tampered, signed=ca["payload"])),
            "edit_ticket_as_notice": one(edit(ticket, ca["payload"])),
            "approval_jti_reused": {
                "review_id": rid,
                "decisions": [approve(ca, jti=shared_jti), approve(es, jti=shared_jti)],
            },
        }
        expected = {
            **{code: code for code in cases},
            "edit_off_contract": "submission_malformed",  # the submission schema sees it
            "edit_payload_signed_as_proposed": "approval_payload",
            "edit_ticket_as_notice": "edit_invalid",
            "edit_drops_the_label": "edit_identity",  # AI Act art. 50: an edit keeps it as drafted
        }
        for name, submission in cases.items():
            with pytest.raises(ReviewRefused) as refused:
                await runner.review(wid, submission)
            assert refused.value.code == expected[name], name
        history = await env.client.get_workflow_handle(wid).fetch_history()
        accepted = [
            e
            for e in history.events
            if e.HasField("workflow_execution_update_accepted_event_attributes")
        ]
        assert accepted == []  # nothing a validator refused entered the history
        assert comms.publish_calls == ops.open_calls == []
        await runner.review(wid, one(approve(ticket)))
        with pytest.raises(ReviewRefused) as refused:
            await runner.review(
                wid, one({"review": {"action_id": ticket["action_id"], "decision": "reject"}})
            )
        assert refused.value.code == "action_decided"
        await runner.review(wid, decide_all({**review, "actions": [ca, es]}, now=now))
        await env.client.get_workflow_handle(wid).result()
    assert len(ops.open_calls) == 1
    assert comms.publish_calls == []


@pytest.mark.anyio
async def test_a_worker_lost_during_the_review_and_mid_side_effect_changes_nothing(
    env: WorkflowEnvironment, store: TaskStateStore
) -> None:
    """Killed while waiting, then right after sending a side effect: one notice, one ticket."""
    comms, ops, queue = FakeComms(), FakeOps(), _queue()
    deps = make_deps(comms, ops=ops)
    async with running_worker(env.client, deps, store, task_queue=queue):
        runner, wid, ref, review = await _open(env, store, comms, ops, queue)
    # No worker while the review waits; the next one stops right after its first side effect.
    async with running_worker(
        env.client, deps, store, fault="side_effect.after_send", task_queue=queue
    ):
        await runner.review(wid, decide_all(review, "approve", now=await env_now(env)))
        async with asyncio.timeout(30):
            while not comms.publish_calls:  # noqa: ASYNC110 - the fake has no event to wait on
                await asyncio.sleep(0.05)
        await asyncio.sleep(0.3)  # let the worker heartbeat the remote task id
    async with running_worker(env.client, deps, store, task_queue=queue):
        await env.client.get_workflow_handle(wid).result()
    report = await _report(store, ref["task_id"])
    assert [d["status"] for d in report["review"]["decisions"]] == ["published"] * 2 + ["opened"]
    assert [c["action_id"] for c in comms.publish_calls] == [
        a["action_id"] for a in review["actions"][:2]
    ]
    assert len(ops.open_calls) == 1


@pytest.mark.anyio
async def test_a_task_attached_during_the_review_sees_the_review(
    env: WorkflowEnvironment, store: TaskStateStore
) -> None:
    comms, ops, queue = FakeComms(), FakeOps(), _queue()
    deps = make_deps(comms, ops=ops)
    runner = TemporalRunner(env.client, store, deps.policy, task_queue=queue)
    request, first, late = request_for(fresh_incident(R1)), task_ref(), task_ref()
    async with running_worker(env.client, deps, store, task_queue=queue):
        wid = await runner.start(request, first)
        review = await review_of(store, first["task_id"])
        assert await runner.start(request, late) == wid  # the same incident, mid-review
        assert (await review_of(store, late["task_id"]))["review_id"] == review["review_id"]
        await runner.review(wid, decide_all(review, now=await env_now(env)))
        await env.client.get_workflow_handle(wid).result()
    assert await _report(store, late["task_id"]) == await _report(store, first["task_id"])


@pytest.mark.anyio
async def test_an_approval_that_expired_before_the_agent_took_it_may_be_given_again(
    env: WorkflowEnvironment, store: TaskStateStore
) -> None:
    comms = FakeComms(publish_mode="reject-once", publish_reason="approval_expired")
    ops, queue = FakeOps(), _queue()
    deps = make_deps(comms, ops=ops)
    async with running_worker(env.client, deps, store, task_queue=queue):
        runner, wid, ref, review = await _open(env, store, comms, ops, queue)
        ca = review["actions"][0]
        rest = {**review, "actions": review["actions"][1:]}
        await runner.review(wid, decide_all(rest, now=await env_now(env)))
        first = {"review_id": review["review_id"], "decisions": [_item(review, ca, "approve", 0)]}
        first["decisions"][0]["approval"] = APPROVER.approve(review, ca, now=await env_now(env))
        await runner.review(wid, first)
        again = await review_of(store, ref["task_id"])  # undecided again: nothing was published
        assert [a["action_id"] for a in again["actions"]] == [ca["action_id"]]
        await runner.review(wid, decide_all(again, "approve", now=await env_now(env)))
        await env.client.get_workflow_handle(wid).result()
    report = await _report(store, ref["task_id"])
    assert report["review"]["decisions"][0]["status"] == "published"
    assert len(comms.publish_calls) == 2  # the expired attempt and the fresh approval
    assert comms.publish_calls[0]["approval"] != comms.publish_calls[1]["approval"]


@pytest.mark.anyio
async def test_decisions_after_the_deadline_are_refused_while_pre_deadline_ones_finish(
    env: WorkflowEnvironment, store: TaskStateStore
) -> None:
    """When applying a pre-deadline decision spans the deadline, later ones are stale."""
    started, gate = asyncio.Event(), asyncio.Event()
    comms = FakeComms(publish_started=started, publish_gate=gate)
    ops, queue = FakeOps(), _queue()
    deps = make_deps(comms, ops=ops)
    async with running_worker(env.client, deps, store, task_queue=queue, review_timers=(1, 2, 10)):
        runner, wid, ref, review = await _open(env, store, comms, ops, queue)
        ca, es, ticket = review["actions"]
        await runner.review(
            wid,
            {
                "review_id": review["review_id"],
                "decisions": [_item(review, ca, "approve", await env_now(env))],
            },
        )
        async with asyncio.timeout(30):
            await started.wait()  # _apply is now running ca's side effect
        await env.sleep(timedelta(seconds=4))  # still before the 10 s deadline
        await runner.review(
            wid,
            {
                "review_id": review["review_id"],
                "decisions": [_item(review, es, "approve", await env_now(env))],
            },
        )
        await env.sleep(timedelta(seconds=7))  # past the 10 s deadline while _apply is still busy
        with pytest.raises(ReviewRefused) as refused:
            await runner.review(
                wid,
                {
                    "review_id": review["review_id"],
                    "decisions": [_item(review, ticket, "approve", await env_now(env))],
                },
            )
        assert refused.value.code == "review_stale"
        gate.set()
        await env.client.get_workflow_handle(wid).result()
    report = await _report(store, ref["task_id"])
    assert report["outcome"] == "expired"
    assert not report["review"]["reminded"]
    assert not report["review"]["escalated"]
    assert [(d["decision"], d["status"]) for d in report["review"]["decisions"]] == [
        ("approve", "published"),
        ("approve", "published"),
        ("none", "expired"),
    ]
    assert [call["action_id"] for call in comms.publish_calls] == [
        ca["action_id"],
        es["action_id"],
    ]
    assert ops.open_calls == []
