"""The review module outside the workflow: the side-effect call, proposals and submission edges."""

import json
import time
from dataclasses import replace
from typing import Any

import httpx
import pytest

from a2a_mesh.adapters.a2a_client import A2AClient, AgentUnavailable, Delegation
from a2a_mesh.contracts import canonical_sha256
from a2a_mesh.diagnosis.graph import IncidentState, delegate_proposal, initial_state
from a2a_mesh.diagnosis.review import (
    ReviewRejected,
    check_submission,
    execute_side_effect,
    proposed_actions,
    review_id,
)
from a2a_mesh.security.approvals import parse_jwks
from tests.support.agents import mesh_transport
from tests.support.approvals import TestApprover
from tests.support.fake_comms import FakeComms
from tests.support.fake_ops import FakeOps, proposal_for
from tests.support.graph import ROOT, make_deps, scenario

APPROVER = TestApprover()
INCIDENT = scenario("renfe-r1-infrastructure")["incident"]
NOTICE = {
    "notice_id": "ntc-r1-ca",
    "incident_id": INCIDENT["incident_id"],
    "action_id": "act-r1-notice-1",
    "language": "ca",
    "title": "R1: retards",
    "body": "Retards a la R1.",
    "lines": INCIDENT["lines"],
    "channels": ["web"],
    "ai_disclosure": {"generated": True, "text": "Avís redactat amb IA."},
    "generated_by": {"agent": "comms-agent", "model": "fake-comms"},
}
PROPOSAL = proposal_for({"action_id": "act-r1-ticket-2", "incident": INCIDENT})
ACTIONS = proposed_actions(
    [NOTICE], [PROPOSAL], {"publish_notice": "comms-agent", "open_ticket": "ops-agent"}
)
REVIEW = {
    "review_id": review_id("incident-0123456789abcdef", "run-1"),
    "incident_id": INCIDENT["incident_id"],
}


DIAGNOSIS_FIXTURE = "delay-written-as-float.json"
DIAGNOSIS = json.loads(
    (ROOT / "contracts/fixtures/diagnosis.v1/valid" / DIAGNOSIS_FIXTURE).read_text(encoding="utf-8")
)


def _state(deps: Any) -> IncidentState:
    request = {"incident": INCIDENT, "requested_by": "tests"}
    return {**initial_state(request, deps.policy), "diagnosis": DIAGNOSIS}


def _record(action: dict[str, Any], **changes: Any) -> dict[str, Any]:
    return {
        "action_id": action["action_id"],
        "skill": action["skill"],
        "agent": action["agent"],
        "decision": "approve",
        "payload": action["payload"],
        "payload_sha256": action["payload_sha256"],
        "approval": APPROVER.approve(REVIEW, action),
        **changes,
    }


def test_each_language_and_proposal_is_its_own_action() -> None:
    assert REVIEW["review_id"].startswith("rev-0123456789abcdef-")
    assert [(a["action_id"], a["skill"], a["agent"]) for a in ACTIONS] == [
        ("act-r1-notice-1-ca", "publish_notice", "comms-agent"),
        ("act-r1-ticket-2", "open_ticket", "ops-agent"),
    ]
    assert ACTIONS[0]["payload_sha256"] == canonical_sha256(NOTICE)


def _check(submission: Any, **kwargs: Any) -> list[dict[str, Any]]:
    arguments: dict[str, Any] = {
        "review": REVIEW,
        "actions": {a["action_id"]: a for a in ACTIONS},
        "decided": {},
        "keys": parse_jwks(APPROVER.jwks),
        "now": time.time(),
        **kwargs,
    }
    return check_submission(submission, **arguments)


def test_a_closed_review_takes_nothing_and_a_redelivered_edit_adds_nothing() -> None:
    action = ACTIONS[0]
    edited = {**NOTICE, "title": "R1: retards per avaria"}
    item: dict[str, Any] = {
        "review": {"action_id": action["action_id"], "decision": "edit", "edited_payload": edited},
        "approval": APPROVER.approve(REVIEW, action, edited),
    }
    submission = {"review_id": REVIEW["review_id"], "decisions": [item]}
    with pytest.raises(ReviewRejected, match="review_stale"):
        _check(submission, review=None)
    (record,) = _check(submission)
    assert record["payload_sha256"] == canonical_sha256(edited)
    assert _check(submission, decided={action["action_id"]: record}) == []
    other: dict[str, Any] = {
        **item,
        "review": {**item["review"], "edited_payload": {**edited, "title": "R1"}},
    }
    with pytest.raises(ReviewRejected, match="action_decided"):
        _check({**submission, "decisions": [other]}, decided={action["action_id"]: record})


@pytest.mark.anyio
async def test_an_approved_side_effect_reaches_the_approved_agent_only() -> None:
    comms, ops = FakeComms(), FakeOps()
    deps = make_deps(comms, ops=ops)
    published = await execute_side_effect(deps, _record(ACTIONS[0]), message_id="m-1")
    opened = await execute_side_effect(deps, _record(ACTIONS[1]), message_id="m-2")
    assert (published["status"], published["notice_id"]) == ("published", NOTICE["notice_id"])
    assert (opened["status"], opened["output"]["external_ref"]) == (
        "opened",
        PROPOSAL["dedupe_key"],
    )
    elsewhere = await execute_side_effect(
        deps, _record(ACTIONS[0], agent="ops-agent"), message_id="m-3"
    )
    unapproved = await execute_side_effect(
        deps, _record(ACTIONS[1], approval=None), message_id="m-4"
    )
    assert elsewhere["error"].startswith("UntrustedAgentError")
    assert unapproved["error"].startswith("ApprovalRequired")  # the policy gate, in code
    assert len(comms.publish_calls) == len(ops.open_calls) == 1


@pytest.mark.anyio
async def test_a_side_effect_answering_for_another_payload_fails() -> None:
    comms, ops = FakeComms(), FakeOps()
    comms.board[NOTICE["notice_id"]] = {
        "notice_id": "ntc-someone-else",
        "incident_id": NOTICE["incident_id"],
        "language": "ca",
        "published_at": "2026-11-20T08:00:00Z",
        "channels": ["web"],
    }
    ops.tickets[PROPOSAL["dedupe_key"]] = {
        "ticket_id": "TKT-9",
        "external_ref": "0" * 64,
        "port": "internal",
        "status": "open",
        "opened_at": "2026-11-20T08:00:00Z",
    }
    deps = make_deps(comms, ops=ops)
    for action in ACTIONS:
        outcome = await execute_side_effect(
            deps, _record(action), message_id=f"m-{action['skill']}"
        )
        assert outcome["status"] == "failed"
        assert outcome["error"].startswith("InvalidAgentOutput")


class _Down(httpx.AsyncBaseTransport):
    """Serves cards through ``inner`` and refuses every JSON-RPC call."""

    def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
        self._inner = inner

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            raise httpx.ConnectError("agent down")
        return await self._inner.handle_async_request(request)


@pytest.mark.anyio
async def test_an_unreachable_agent_is_retried_by_temporal_until_the_last_attempt() -> None:
    comms, ops = FakeComms(), FakeOps()
    deps = make_deps(comms, ops=ops)
    down = replace(deps, a2a=A2AClient(transport=_Down(mesh_transport(comms, ops)), poll_seconds=0))
    with pytest.raises(AgentUnavailable):
        await execute_side_effect(
            down, _record(ACTIONS[0]), message_id="m-1", raise_unavailable=True
        )
    last = await execute_side_effect(down, _record(ACTIONS[0]), message_id="m-2")
    assert last["error"].startswith("AgentUnavailable")
    action = {
        "action_id": "act-r1-ticket-2",
        "skill": "propose_ticket",
        "params": {},
        "rationale": "r",
    }
    with pytest.raises(AgentUnavailable):
        await delegate_proposal(
            down, _state(deps), action, [], message_id="m-3", raise_unavailable=True
        )


@pytest.mark.anyio
async def test_an_unexpected_error_fails_the_side_effect_by_its_type_only() -> None:
    deps = make_deps(FakeComms(), ops=FakeOps())

    async def broken(skill: str) -> Any:  # noqa: ARG001
        raise RuntimeError("secret detail")

    deps.registry.resolve = broken  # type: ignore[method-assign]
    outcome = await execute_side_effect(deps, _record(ACTIONS[0]), message_id="m-1")
    assert outcome == {"status": "failed", "error": "RuntimeError"}


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["fail", "other-action", "two", "broken"])
async def test_a_proposal_that_does_not_answer_this_action_fails_it(mode: str) -> None:
    ops = FakeOps(mode="fail" if mode == "fail" else "ok")
    deps = make_deps(FakeComms(), ops=ops)
    state = _state(deps)
    action = {
        "action_id": "act-r1-ticket-2",
        "skill": "propose_ticket",
        "params": {},
        "rationale": "r",
    }
    if mode == "other-action":
        action = {**action, "action_id": "act-r1-ticket-9"}
        ops_answer = proposal_for({"action_id": "act-r1-ticket-2", "incident": INCIDENT})
        deps.a2a.call = _answering([ops_answer])  # type: ignore[method-assign]
    elif mode == "two":
        deps.a2a.call = _answering([PROPOSAL, PROPOSAL])  # type: ignore[method-assign]
    elif mode == "broken":

        async def broken(*_args: Any, **_kwargs: Any) -> Any:
            raise RuntimeError("secret detail")

        deps.a2a.call = broken  # type: ignore[method-assign]
    outcome = await delegate_proposal(deps, state, action, [], message_id="m-1")
    failed = outcome["action"]
    assert (failed["status"], failed["agent"], outcome["proposals"]) == ("failed", "ops-agent", [])
    assert "secret" not in failed["error"]


def _answering(outputs: list[dict[str, Any]]) -> Any:
    async def call(*_args: Any, **_kwargs: Any) -> Delegation:
        return Delegation("task-1", tuple(outputs), None)

    return call


def test_every_run_has_its_own_review() -> None:
    first = review_id("incident-0123456789abcdef", "run-1")
    assert first == review_id("incident-0123456789abcdef", "run-1")
    assert first != review_id("incident-0123456789abcdef", "run-2")
    assert first.startswith("rev-0123456789abcdef-")


def test_an_edit_keeps_the_ai_act_label_and_an_approval_keeps_some_life() -> None:
    action = ACTIONS[0]
    for changed in (
        {"ai_disclosure": {"generated": True, "text": "Revisat per una persona."}},
        {"generated_by": {"agent": "someone-else", "model": "fake-comms"}},
    ):
        edited = {**NOTICE, **changed}
        item = {
            "review": {
                "action_id": action["action_id"],
                "decision": "edit",
                "edited_payload": edited,
            },
            "approval": APPROVER.approve(REVIEW, action, edited),
        }
        with pytest.raises(ReviewRejected, match="edit_identity"):
            _check({"review_id": REVIEW["review_id"], "decisions": [item]})
    late = {
        "review": {"action_id": action["action_id"], "decision": "approve"},
        "approval": APPROVER.approve(REVIEW, action, now=time.time() - 500),  # 100 s left
    }
    submission = {"review_id": REVIEW["review_id"], "decisions": [late]}
    with pytest.raises(ReviewRejected, match="approval_expiring"):
        _check(submission, min_remaining=120)
    assert len(_check(submission, min_remaining=60)) == 1


def test_a_review_past_its_deadline_takes_no_more_decisions() -> None:
    action = ACTIONS[0]
    now = time.time()
    item = {
        "review": {"action_id": action["action_id"], "decision": "approve"},
        "approval": APPROVER.approve(REVIEW, action, now=now),
    }
    submission = {"review_id": REVIEW["review_id"], "decisions": [item]}
    with pytest.raises(ReviewRejected, match="review_stale"):
        _check(submission, review={**REVIEW, "expires_at": now}, now=now)
    with pytest.raises(ReviewRejected, match="review_stale"):
        _check(submission, review={**REVIEW, "expires_at": now - 1}, now=now)
    assert len(_check(submission, review={**REVIEW, "expires_at": now + 1}, now=now)) == 1
