"""IncidentResponseWorkflow on the test server: trajectories, dedupe, budget, faults, resume.

Every run here closes its human review by rejecting everything (``finish_review``); the review
itself is tested in test_review.py and test_review_properties.py.
"""

import asyncio
import json
import time
import uuid
from dataclasses import replace
from typing import Any

import pytest
from a2a.server.context import ServerCallContext
from a2a.types import TaskState
from temporalio.api.enums.v1 import EventType
from temporalio.client import WorkflowFailureError
from temporalio.exceptions import CancelledError
from temporalio.testing import WorkflowEnvironment

from a2a_mesh.adapters.a2a_client import from_struct
from a2a_mesh.contracts import validate
from a2a_mesh.diagnosis.graph import IncidentState
from a2a_mesh.diagnosis.runner import IncidentResult, InProcessRunner
from a2a_mesh.diagnosis.task_state import TaskStateStore
from a2a_mesh.diagnosis.temporal_runner import TemporalRunner
from a2a_mesh.diagnosis.workflow import workflow_id
from a2a_mesh.policies import load_policy
from tests.support.fake_comms import FakeComms
from tests.support.fake_ops import FakeOps
from tests.support.graph import make_deps
from tests.support.temporal import (
    counting_model,
    finish_review,
    fresh_incident,
    request_for,
    running_worker,
    task_ref,
    wait_for,
)

NAMES = (
    "injection-r2n-airport",
    "renfe-network-rain",
    "renfe-r1-infrastructure",
    "renfe-r3-road-service",
    "renfe-r7-low-information",
)
CONTEXT = ServerCallContext()


def _queue() -> str:
    return f"diagnosis-{uuid.uuid4().hex[:8]}"


def _json(state: IncidentState) -> Any:
    return json.loads(json.dumps(state))


# What the in-process graph (the reference executor, without review) and the workflow share.
SHARED = (
    "request",
    "budget_limit",
    "input_flags",
    "tool_results",
    "diagnosis",
    "diagnosis_source",
    "plan",
    "plan_source",
    "policy_drops",
    "drafts",
    "usage",
    "llm_calls",
)


def _shared(state: Any) -> dict[str, Any]:
    return {key: state[key] for key in SHARED if key in state}


def _deps(comms: FakeComms | None = None, **kwargs: Any) -> Any:
    """The doubles with both agents, as compose runs them."""
    return make_deps(comms or FakeComms(), ops=FakeOps(), **kwargs)


async def _completed(store: TaskStateStore, task_id: str) -> dict[str, Any]:
    task = await store.get(task_id, CONTEXT)
    assert task is not None
    assert task.status.state == TaskState.TASK_STATE_COMPLETED
    artifacts = {a.name: from_struct(a.parts[0].data) for a in task.artifacts}
    for artifact in task.artifacts:
        validate(from_struct(artifact.metadata)["mesh.contract"], artifacts[artifact.name])
    return artifacts


async def _attempts(env: WorkflowEnvironment, wid: str) -> list[tuple[str, int]]:
    """(activity, attempt that ran to the end) for every scheduled activity, from the history."""
    history = await env.client.get_workflow_handle(wid).fetch_history()
    names = {
        event.event_id: event.activity_task_scheduled_event_attributes.activity_type.name
        for event in history.events
        if event.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED
    }
    return [
        (names[started.scheduled_event_id], started.attempt)
        for event in history.events
        if event.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_STARTED
        for started in [event.activity_task_started_event_attributes]
    ]


def _llm_attempts(attempts: list[tuple[str, int]]) -> list[tuple[str, int]]:
    return [(name, attempt) for name, attempt in attempts if name != "publish_task_state"]


@pytest.mark.anyio
@pytest.mark.parametrize("name", NAMES)
async def test_every_scenario_follows_the_in_process_trajectory(
    env: WorkflowEnvironment, store: TaskStateStore, name: str
) -> None:
    """Same state, ledger and order of steps as the LangGraph executor up to the review."""
    request = request_for(fresh_incident(name))
    expected, finished = await InProcessRunner(make_deps(FakeComms())).run(request)
    model, queue, ref = counting_model(), _queue(), task_ref()
    deps = _deps(model=model)
    async with running_worker(env.client, deps, store, task_queue=queue):
        runner = TemporalRunner(env.client, store, deps.policy, task_queue=queue)
        wid = await runner.start(request, ref)
        outcome = await finish_review(env, runner, store, wid, ref["task_id"])

    state = outcome["state"]
    assert _shared(state) == _shared(_json(expected))
    assert [step for step in state["steps"] if step != "review"] == finished
    assert len(model.calls) == expected["llm_calls"]
    artifacts = await _completed(store, ref["task_id"])
    assert list(artifacts) == [n for n, _, _ in IncidentResult.from_state(state).artifacts()]
    task = await store.get(ref["task_id"], CONTEXT)
    assert task is not None
    assert from_struct(task.metadata)["mesh.usage"] == IncidentResult.from_state(expected).usage


@pytest.mark.anyio
async def test_a_repeated_incident_runs_once(
    env: WorkflowEnvironment, store: TaskStateStore
) -> None:
    request = request_for(fresh_incident("renfe-r1-infrastructure"))
    model, queue = counting_model(), _queue()
    deps = _deps(model=model)
    runner = TemporalRunner(env.client, store, deps.policy, task_queue=queue)
    first, second, late = task_ref(), task_ref(), task_ref()
    wid = await runner.start(request, first)  # no worker yet: the run waits for one
    assert await runner.start(request, second) == wid  # attaches to the running workflow
    async with running_worker(env.client, deps, store, task_queue=queue):
        await finish_review(env, runner, store, wid, second["task_id"])
    assert await runner.start(request, late) == wid  # closed: completed from its result

    assert wid == workflow_id(request["incident"]["incident_id"])
    assert len(model.calls) == 4  # one run: two gather rounds, one diagnosis, one plan
    drafts = [await _completed(store, ref["task_id"]) for ref in (first, second, late)]
    assert drafts[0] == drafts[1] == drafts[2]
    assert [name for name, _ in await _attempts(env, wid)].count("diagnose") == 1


@pytest.mark.anyio
async def test_below_the_budget_floor_every_llm_step_falls_back(
    env: WorkflowEnvironment, store: TaskStateStore
) -> None:
    request = request_for(fresh_incident("renfe-r1-infrastructure"))
    request["budget"] = {"remaining_tokens": load_policy().llm_call_floor_tokens - 1}
    model, queue, ref = counting_model(), _queue(), task_ref()
    deps = _deps(model=model)
    async with running_worker(env.client, deps, store, task_queue=queue):
        runner = TemporalRunner(env.client, store, deps.policy, task_queue=queue)
        wid = await runner.start(request, ref)
        state = (await finish_review(env, runner, store, wid, ref["task_id"]))["state"]

    assert model.calls == []
    assert (state["diagnosis_source"], state["plan_source"], state["llm_calls"]) == (
        "fallback",
        "fallback",
        0,
    )
    assert state["report"]["budget"]["limit_tokens"] == request["budget"]["remaining_tokens"]


@pytest.mark.anyio
async def test_a_killed_worker_is_replaced_without_repeating_completed_nodes(
    env: WorkflowEnvironment, store: TaskStateStore
) -> None:
    request = request_for(fresh_incident("renfe-r1-infrastructure"))
    expected, _ = await InProcessRunner(make_deps(FakeComms())).run(request)
    first, second, queue, ref = counting_model(), counting_model(), _queue(), task_ref()
    deps = _deps(model=first)
    runner = TemporalRunner(env.client, store, deps.policy, task_queue=queue)
    async with running_worker(
        env.client, deps, store, fault="worker.after:diagnose", task_queue=queue
    ):
        wid = await runner.start(request, ref)
        await wait_for(store, ref["task_id"], "diagnose finished")
    # The first worker is gone with plan_actions stuck in it; a new one takes over.
    async with running_worker(env.client, replace(deps, model=second), store, task_queue=queue):
        outcome = await finish_review(env, runner, store, wid, ref["task_id"])
    assert _shared(outcome["state"]) == _shared(_json(expected))
    assert first.calls == ["gather_context", "gather_context", "diagnose"]
    assert second.calls == ["plan_actions"]  # nothing completed was paid again
    attempts = _llm_attempts(await _attempts(env, wid))
    assert [name for name, _ in attempts] == [
        "gather_context",
        "diagnose",
        "plan_actions",
        "delegate_notice",
        "delegate_ticket",
        "open_review",
        "report_reviewed",
    ]
    assert attempts[:2] == [("gather_context", 1), ("diagnose", 1)]
    await _completed(store, ref["task_id"])


@pytest.mark.anyio
async def test_a_retried_delegation_follows_the_sent_task_instead_of_sending_again(
    env: WorkflowEnvironment, store: TaskStateStore
) -> None:
    request = request_for(fresh_incident("renfe-r1-infrastructure"))
    comms, queue, ref = FakeComms(), _queue(), task_ref()
    deps = _deps(comms, model=counting_model())
    runner = TemporalRunner(env.client, store, deps.policy, task_queue=queue)
    async with running_worker(
        env.client, deps, store, fault="delegation.after_send", task_queue=queue
    ):
        wid = await runner.start(request, ref)
        async with asyncio.timeout(30):
            while not comms.requests:  # noqa: ASYNC110 - the fake comms has no event to wait on
                await asyncio.sleep(0.05)
        await asyncio.sleep(0.2)  # let the worker heartbeat the remote task id
    replacement = replace(deps, model=counting_model())
    async with running_worker(env.client, replacement, store, task_queue=queue):
        state = (await finish_review(env, runner, store, wid, ref["task_id"]))["state"]
    assert len(comms.requests) == 1  # the retry found the task with GetTask
    assert [a["status"] for a in state["actions"]] == ["drafted", "proposed"]
    assert ("delegate_notice", 2) in await _attempts(env, wid)
    artifacts = await _completed(store, ref["task_id"])
    assert {"notice-draft-ca", "notice-draft-es"} <= set(artifacts)


@pytest.mark.anyio
async def test_the_remote_task_id_reaches_the_server_within_a_second(
    env: WorkflowEnvironment, store: TaskStateStore
) -> None:
    """A worker killed right after the send must leave the task id for the retry to find."""
    request = request_for(fresh_incident("renfe-r1-infrastructure"))
    comms, queue = FakeComms(), _queue()
    deps = make_deps(comms, model=counting_model())
    runner = TemporalRunner(env.client, store, deps.policy, task_queue=queue)
    details: list[Any] = []
    async with running_worker(
        env.client, deps, store, fault="delegation.after_send", task_queue=queue
    ):
        handle = env.client.get_workflow_handle(await runner.start(request, task_ref()))
        async with asyncio.timeout(30):
            while not comms.requests:  # noqa: ASYNC110 - the fake comms has no event to wait on
                await asyncio.sleep(0.02)
        sent = time.monotonic()
        async with asyncio.timeout(5):
            while not details:
                pending = (await handle.describe()).raw_description.pending_activities
                if pending and pending[0].heartbeat_details.payloads:
                    payloads = pending[0].heartbeat_details.payloads
                    details = await env.client.data_converter.decode(payloads)
                await asyncio.sleep(0.05)
        elapsed = time.monotonic() - sent
    await handle.terminate()

    assert isinstance(details[0], str)
    assert details[0]
    assert elapsed < 1.5


@pytest.mark.anyio
async def test_a_contract_error_fails_the_incident_without_retrying(
    env: WorkflowEnvironment, store: TaskStateStore
) -> None:
    request = request_for(fresh_incident("renfe-r1-infrastructure"))
    policy, calls = load_policy(), []

    def broken(actions: Any) -> Any:
        calls.append(actions)
        validate("action-plan.v1", {})  # raises ContractError, as a bug in the node would

    policy.filter_actions = broken  # type: ignore[method-assign]
    queue, ref = _queue(), task_ref()
    deps = make_deps(FakeComms(), model=counting_model(), policy=policy)
    async with running_worker(env.client, deps, store, task_queue=queue):
        wid = await TemporalRunner(env.client, store, policy, task_queue=queue).start(request, ref)
        with pytest.raises(WorkflowFailureError):
            await env.client.get_workflow_handle(wid).result()

    assert len(calls) == 1
    task = await store.get(ref["task_id"], CONTEXT)
    assert task is not None
    assert task.status.state == TaskState.TASK_STATE_FAILED
    assert task.status.message.parts[0].text == "incident run failed"


@pytest.mark.anyio
async def test_a_transient_failure_escaping_a_node_is_retried(
    env: WorkflowEnvironment, store: TaskStateStore
) -> None:
    request = request_for(fresh_incident("renfe-r1-infrastructure"))
    policy = load_policy()
    original, calls = policy.filter_actions, []

    def flaky(actions: Any) -> Any:
        calls.append(actions)
        if len(calls) == 1:
            raise ConnectionError("policy store unreachable")
        return original(actions)

    policy.filter_actions = flaky  # type: ignore[method-assign]
    queue, ref = _queue(), task_ref()
    deps = _deps(model=counting_model(), policy=policy)
    async with running_worker(env.client, deps, store, task_queue=queue):
        runner = TemporalRunner(env.client, store, policy, task_queue=queue)
        wid = await runner.start(request, ref)
        state = (await finish_review(env, runner, store, wid, ref["task_id"]))["state"]

    assert len(calls) == 2
    assert state["plan_source"] == "llm"


@pytest.mark.anyio
async def test_a_cancelled_incident_tells_its_followers(
    env: WorkflowEnvironment, store: TaskStateStore
) -> None:
    request = request_for(fresh_incident("renfe-r1-infrastructure"))
    queue, ref = _queue(), task_ref()
    deps = make_deps(FakeComms(), model=counting_model())
    runner = TemporalRunner(env.client, store, deps.policy, task_queue=queue)
    async with running_worker(
        env.client, deps, store, fault="worker.after:diagnose", task_queue=queue
    ):
        handle = env.client.get_workflow_handle(await runner.start(request, ref))
        await wait_for(store, ref["task_id"], "diagnose finished")
        await handle.cancel()
        with pytest.raises(WorkflowFailureError) as failure:
            await handle.result()

    assert isinstance(failure.value.cause, CancelledError)  # the run ends canceled, not failed

    task = await store.get(ref["task_id"], CONTEXT)
    assert task is not None
    assert task.status.state == TaskState.TASK_STATE_CANCELED
    assert task.status.message.parts[0].text == "incident run canceled"
