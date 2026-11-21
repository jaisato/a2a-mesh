"""End-to-end Temporal + HITL observability and privacy tests.

Runs a complete incident trajectory through the traced A2A server, Temporal's
``MeshTracingInterceptor``, ``IncidentResponseWorkflow``, ``mesh-tools``, ``FakeComms``,
``FakeOps`` and human review (approve + edit + reject + refused submission + expiry) against an
in-memory exporter, asserting:
- one continuous W3C trace across every hop matching ``incident-report.v2.trace_id``;
- every exported span/event/link/resource attribute is in the strict allowlist;
- no prompt, completion, incident text, NIF/NIE/IBAN, approval token or edited notice leaks;
- every required OTel metric is recorded with fixed low-cardinality labels.
"""

import uuid
from datetime import timedelta
from typing import Any

import httpx
import pytest
from a2a.server.context import ServerCallContext
from a2a.types import TaskState
from opentelemetry import trace
from temporalio.client import Client
from temporalio.testing import WorkflowEnvironment

from a2a_mesh.adapters.a2a_client import from_struct
from a2a_mesh.contracts import validate
from a2a_mesh.diagnosis.server import SKILL, agent_card, build_app
from a2a_mesh.diagnosis.task_state import TaskStateStore
from a2a_mesh.diagnosis.temporal_runner import TemporalRunner
from a2a_mesh.telemetry.redaction import EVENT_KEYS, RESOURCE_KEYS, SPAN_KEYS
from a2a_mesh.telemetry.temporal import MeshTracingInterceptor
from tests.support.cards import TestKey
from tests.support.fake_comms import FakeComms
from tests.support.fake_ops import FakeOps
from tests.support.graph import make_deps, scenario
from tests.support.telemetry import Telemetry, dump, keys
from tests.support.temporal import (
    APPROVER,
    env_now,
    fresh_incident,
    request_for,
    review_of,
    running_worker,
    task_ref,
)

BASE = "http://diagnosis-agent:8080"
CONTEXT = ServerCallContext()


async def _traced_client(env: WorkflowEnvironment) -> Client:
    return await Client.connect(
        env.client.service_client.config.target_host,
        namespace=env.client.namespace,
        interceptors=[MeshTracingInterceptor()],
    )


@pytest.mark.anyio
async def test_full_incident_and_review_trajectory_is_one_trace_and_leaks_nothing(
    env: WorkflowEnvironment, store: TaskStateStore, telemetry: Telemetry
) -> None:
    canary_alert = "CANARY_INCIDENT_DESCRIPTION_XYZ987"
    canary_edit = "CANARY_EDITED_NOTICE_TITLE_ABC321"
    nif = "12345678Z"
    nie = "X1234567L"
    iban = "ES9121000418450200051332"

    incident = dict(scenario("renfe-r1-infrastructure")["incident"])
    incident["incident_id"] = f"{incident['incident_id']}:otel-{uuid.uuid4().hex[:8]}"
    incident["description"] = {
        "ca": f"{incident['description']['ca']} {canary_alert} {nif} {nie} {iban}"
    }

    comms, ops = FakeComms(), FakeOps()
    deps = make_deps(comms, ops=ops)
    queue = f"otel-{uuid.uuid4().hex[:8]}"
    client = await _traced_client(env)
    runner = TemporalRunner(client, store, deps.policy, task_queue=queue)
    key = TestKey()
    card = key.sign(agent_card(BASE), jku=f"{BASE}/.well-known/jwks.json")
    app = build_app(card, {"keys": [key.jwk]}, runner, store)

    parent_trace_id = "4bf92f3577b34da6a3ce929d0e0e4736"
    parent_span_id = "00f067aa0ba902b7"
    traceparent = f"00-{parent_trace_id}-{parent_span_id}-01"

    send_body = {
        "jsonrpc": "2.0",
        "id": "1",
        "method": "SendMessage",
        "params": {
            "message": {
                "messageId": f"m-{uuid.uuid4().hex[:8]}",
                "role": "ROLE_USER",
                "parts": [
                    {
                        "data": {"incident": incident, "requested_by": "privacy-e2e"},
                        "mediaType": "application/json",
                    }
                ],
                "metadata": {"mesh.skill": SKILL},
            }
        },
    }

    tokens_used: list[str] = []
    async with (
        running_worker(client, deps, store, task_queue=queue),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=BASE,
            headers={"A2A-Version": "1.0", "traceparent": traceparent},
        ) as http,
    ):
        response = (await http.post("/", json=send_body)).json()
        task = response["result"]["task"]
        task_id = task["id"]
        wid = task["metadata"]["mesh.workflow_id"]
        review = await review_of(store, task_id)

        # Send a bad review submission first to verify A2A error metric + no leak.
        bad_submission = {"review_id": "rev-wrong", "decisions": []}
        bad_res = (
            await http.post(
                "/",
                json={
                    "jsonrpc": "2.0",
                    "id": "2",
                    "method": "SendMessage",
                    "params": {
                        "message": {
                            "messageId": f"m-bad-{uuid.uuid4().hex[:8]}",
                            "taskId": task_id,
                            "contextId": task["contextId"],
                            "role": "ROLE_USER",
                            "parts": [{"data": bad_submission, "mediaType": "application/json"}],
                            "metadata": {"mesh.skill": SKILL},
                        }
                    },
                },
            )
        ).json()
        assert "error" in bad_res

        # Now submit valid decisions: edit ca, approve es, approve ticket.
        ca, es, ticket = review["actions"]
        now = await env_now(env)
        edited = {**ca["payload"], "title": f"R1: {canary_edit}"}
        tok_ca = APPROVER.approve(review, ca, edited, now=now)
        tok_es = APPROVER.approve(review, es, now=now)
        tok_tkt = APPROVER.approve(review, ticket, now=now)
        tokens_used.extend([tok_ca, tok_es, tok_tkt])
        submission: dict[str, Any] = {
            "review_id": review["review_id"],
            "decisions": [
                {
                    "review": {
                        "action_id": ca["action_id"],
                        "decision": "edit",
                        "edited_payload": edited,
                    },
                    "approval": tok_ca,
                },
                {
                    "review": {"action_id": es["action_id"], "decision": "approve"},
                    "approval": tok_es,
                },
                {
                    "review": {"action_id": ticket["action_id"], "decision": "approve"},
                    "approval": tok_tkt,
                },
            ],
        }
        good_res = (
            await http.post(
                "/",
                json={
                    "jsonrpc": "2.0",
                    "id": "3",
                    "method": "SendMessage",
                    "params": {
                        "message": {
                            "messageId": f"m-ok-{uuid.uuid4().hex[:8]}",
                            "taskId": task_id,
                            "contextId": task["contextId"],
                            "role": "ROLE_USER",
                            "parts": [{"data": submission, "mediaType": "application/json"}],
                            "metadata": {"mesh.skill": SKILL},
                        }
                    },
                },
            )
        ).json()
        assert "error" not in good_res
        await client.get_workflow_handle(wid).result()

    finished_task = await store.get(task_id, CONTEXT)
    assert finished_task is not None
    assert finished_task.status.state == TaskState.TASK_STATE_COMPLETED
    artifacts = {a.name: from_struct(a.parts[0].data) for a in finished_task.artifacts}
    report = artifacts["incident-report"]
    validate("incident-report.v2", report)
    assert report["trace_id"] == parent_trace_id

    exported = telemetry.exported.get_finished_spans()
    # Every span in the incident trajectory shares the incoming W3C trace id.
    trace_ids = {trace.format_trace_id(s.context.trace_id) for s in exported}
    assert trace_ids == {parent_trace_id}
    names = {s.name for s in exported}
    for required in (
        "SendMessage",
        "invoke_agent diagnosis-agent",
        "invoke_workflow IncidentResponseWorkflow",
        "execute_tool get_line_status",
        "chat fake-scripted",
        "open_review",
        "publish_notice",
        "open_ticket",
    ):
        assert required in names, f"missing span {required!r} in {sorted(names)}"

    # W3C traceparent reached comms-agent on every call (draft + publish).
    assert comms.headers
    assert all(h.get("traceparent", "").split("-")[1] == parent_trace_id for h in comms.headers)

    # Strict allowlist check across every exported span, event, link and resource.
    assert keys(exported) <= SPAN_KEYS | EVENT_KEYS
    for s in exported:
        assert set(s.resource.attributes) <= RESOURCE_KEYS

    # Zero canary/secret/PII/token leakage anywhere in exported spans.
    serialized = dump(exported)
    forbidden_values = [canary_alert, canary_edit, nif, nie, iban, "privacy-e2e"]
    for tok in tokens_used:
        forbidden_values.append(tok)
        forbidden_values.append(tok.split(".")[2])
    for secret in forbidden_values:
        assert secret not in serialized

    # Verify metrics recorded across the run.
    points = telemetry.points()
    assert points["mesh.incidents.started"] == [({}, 1)]
    assert points["mesh.incidents.completed"] == [({"mesh.outcome": "completed"}, 1)]
    assert len(points["mesh.review.wait"]) == 1
    assert points["mesh.review.wait"][0][0] == {"mesh.outcome": "completed"}
    assert "gen_ai.client.token.usage" in points
    assert "mesh.llm.cost" in points
    side_effects = {
        (attrs["mesh.skill"], attrs["mesh.result"]): val
        for attrs, val in points["mesh.side_effects"]
    }
    assert side_effects == {("publish_notice", "published"): 2, ("open_ticket", "opened"): 1}
    assert any(
        attrs == {"a2a.method.name": "SendMessage", "error.type": "InvalidParamsError"}
        for attrs, _ in points["mesh.a2a.errors"]
    )


@pytest.mark.anyio
async def test_expiry_records_escalation_stages_and_expired_outcome_metric(
    env: WorkflowEnvironment, store: TaskStateStore, telemetry: Telemetry
) -> None:
    comms, ops = FakeComms(), FakeOps()
    deps = make_deps(comms, ops=ops)
    queue = f"otel-exp-{uuid.uuid4().hex[:8]}"
    client = await _traced_client(env)
    runner = TemporalRunner(client, store, deps.policy, task_queue=queue)
    ref = task_ref()
    async with running_worker(client, deps, store, task_queue=queue):
        wid = await runner.start(request_for(fresh_incident("renfe-r1-infrastructure")), ref)
        await review_of(store, ref["task_id"])
        await env.sleep(timedelta(minutes=16))
        await review_of(store, ref["task_id"], "review reminder")
        await env.sleep(timedelta(minutes=30))
        await review_of(store, ref["task_id"], "review escalated")
        await env.sleep(timedelta(hours=3))
        await client.get_workflow_handle(wid).result()

    points = telemetry.points()
    escalations = {attrs["mesh.stage"]: val for attrs, val in points["mesh.escalations"]}
    assert escalations == {"reminded": 1, "escalated": 1, "expired": 1}
    assert points["mesh.incidents.completed"] == [({"mesh.outcome": "expired"}, 1)]
    assert len(points["mesh.review.wait"]) == 1
    assert points["mesh.review.wait"][0][0] == {"mesh.outcome": "expired"}
    assert points["mesh.review.wait"][0][1] >= 180 * 60
