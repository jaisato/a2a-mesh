"""Wiring and privacy tests for A2A, MCP, side effects and sibling trace propagation."""

from dataclasses import replace
from typing import Any

import httpx
import pytest
from opentelemetry import trace
from opentelemetry.trace import SpanKind, StatusCode

from a2a_mesh.adapters.a2a_client import A2AClient, AgentUnavailable
from a2a_mesh.adapters.mcp_client import McpToolbox
from a2a_mesh.adapters.pregunta_dades import PreguntaDades
from a2a_mesh.diagnosis.graph import build_graph, initial_state
from a2a_mesh.diagnosis.review import execute_side_effect, proposed_actions, review_id
from a2a_mesh.diagnosis.server import SKILL, agent_card, build_app
from a2a_mesh.telemetry.redaction import EVENT_KEYS, RESOURCE_KEYS, SPAN_KEYS
from a2a_mesh.telemetry.spans import span
from a2a_mesh.tools.server import build_server
from a2a_mesh.tools.world import RecordedWorld
from tests.support.agents import mesh_transport
from tests.support.approvals import TestApprover
from tests.support.cards import TestKey
from tests.support.fake_comms import FakeComms
from tests.support.fake_ops import FakeOps, proposal_for
from tests.support.graph import ROOT, make_deps, scenario
from tests.support.siblings import TENANT, TOKEN, p4
from tests.support.telemetry import Telemetry, dump, keys, named

BASE = "http://diagnosis-agent:8080"


class _StaticToken:
    async def token(self) -> str:
        return TOKEN


@pytest.mark.anyio
async def test_traced_request_handler_links_parent_trace_and_counts_errors(
    telemetry: Telemetry,
) -> None:
    from a2a.server.tasks import InMemoryTaskStore

    class StubStarter:
        async def start(self, request: Any, task: Any) -> str:  # noqa: ARG002
            return "incident-1"

        async def review(self, wid: str, submission: Any) -> dict[str, Any]:  # noqa: ARG002
            return {}

    key = TestKey()
    card = key.sign(agent_card(BASE), jku=f"{BASE}/.well-known/jwks.json")
    app = build_app(card, {"keys": [key.jwk]}, StubStarter(), InMemoryTaskStore())
    parent_trace_id = "4bf92f3577b34da6a3ce929d0e0e4736"
    parent_span_id = "00f067aa0ba902b7"
    traceparent = f"00-{parent_trace_id}-{parent_span_id}-01"
    request = {"incident": scenario("renfe-r1-infrastructure")["incident"], "requested_by": "tests"}
    send_body = {
        "jsonrpc": "2.0",
        "id": "1",
        "method": "SendMessage",
        "params": {
            "message": {
                "messageId": "m-trace-1",
                "role": "ROLE_USER",
                "parts": [{"data": request, "mediaType": "application/json"}],
                "metadata": {"mesh.skill": SKILL},
            }
        },
    }
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=BASE,
        headers={"A2A-Version": "1.0", "traceparent": traceparent},
    ) as http:
        res = (await http.post("/", json=send_body)).json()
        task_id = res["result"]["task"]["id"]
        get_body = {"jsonrpc": "2.0", "id": "2", "method": "GetTask", "params": {"id": task_id}}
        await http.post("/", json=get_body)
        # Missing A2A-Version header counts in mesh.a2a.errors.
        await http.post("/", json=send_body, headers={"A2A-Version": ""})

    exported = telemetry.exported.get_finished_spans()
    send_spans = named(exported, "SendMessage")
    get_spans = named(exported, "GetTask")
    agent_spans = named(exported, "invoke_agent diagnosis-agent")
    assert len(send_spans) == 1
    assert len(get_spans) == 1
    assert len(agent_spans) == 1
    assert trace.format_trace_id(send_spans[0].context.trace_id) == parent_trace_id
    assert send_spans[0].parent is not None
    assert trace.format_span_id(send_spans[0].parent.span_id) == parent_span_id
    assert send_spans[0].kind is SpanKind.SERVER
    assert dict(send_spans[0].attributes or {})["a2a.task.id"] == task_id
    assert agent_spans[0].parent is not None
    assert agent_spans[0].parent.span_id == send_spans[0].context.span_id
    assert trace.format_trace_id(get_spans[0].context.trace_id) == parent_trace_id
    assert telemetry.points()["mesh.a2a.errors"] == [
        ({"a2a.method.name": "unknown", "error.type": "VersionNotSupportedError"}, 1)
    ]


@pytest.mark.anyio
async def test_mcp_tool_spans_propagate_trace_and_sanitise_unknown_tool_names(
    telemetry: Telemetry,
) -> None:
    server = build_server(RecordedWorld(ROOT / "data" / "world"))
    async with McpToolbox(server).session() as session:
        with span("caller") as root:
            ok = await session.call("get_line_status", {"line_ids": ["R1"]})
            bad = await session.call("bad<script>tool", {"line_ids": ["R1"]})
    assert ok.ok
    assert not bad.ok
    exported = telemetry.exported.get_finished_spans()
    tool_spans = named(exported, "execute_tool get_line_status")
    assert len(tool_spans) == 2  # client and server
    root_tid = root.get_span_context().trace_id
    assert all(s.context.trace_id == root_tid for s in tool_spans)
    unknown = named(exported, "execute_tool unknown")
    assert len(unknown) == 1
    assert "<script>" not in dump(exported)


@pytest.mark.anyio
async def test_pregunta_dades_propagates_w3c_traceparent() -> None:
    calls: list[dict[str, Any]] = []
    seen: list[dict[str, str]] = []
    async with p4(calls, seen) as transport:
        client = PreguntaDades(
            "http://p4.test:8080/mcp",
            TENANT,
            _StaticToken(),
            transport=transport,
        )
        with span("mesh-tools-p4") as current:
            result = await client.list_metrics(domain=None, search=None)
    assert result["count"] >= 1
    expected_tid = trace.format_trace_id(current.get_span_context().trace_id)
    traceparents = [h["traceparent"] for h in seen if "traceparent" in h]
    assert traceparents
    assert all(tp.split("-")[1] == expected_tid for tp in traceparents)


@pytest.mark.anyio
async def test_side_effect_spans_and_metrics_record_fixed_result_codes(
    telemetry: Telemetry,
) -> None:
    approver = TestApprover()
    incident = scenario("renfe-r1-infrastructure")["incident"]
    notice = {
        "notice_id": "ntc-r1-ca",
        "incident_id": incident["incident_id"],
        "action_id": "act-r1-notice-1",
        "language": "ca",
        "title": "R1: retards",
        "body": "Retards a la R1.",
        "lines": incident["lines"],
        "channels": ["web"],
        "ai_disclosure": {"generated": True, "text": "Avís redactat amb IA."},
        "generated_by": {"agent": "comms-agent", "model": "fake-comms"},
    }
    proposal = proposal_for({"action_id": "act-r1-ticket-2", "incident": incident})
    actions = proposed_actions(
        [notice], [proposal], {"publish_notice": "comms-agent", "open_ticket": "ops-agent"}
    )
    review = {
        "review_id": review_id("incident-0123456789abcdef", "run-1"),
        "incident_id": incident["incident_id"],
    }

    def rec(action: dict[str, Any], **overrides: Any) -> dict[str, Any]:
        return {
            "action_id": action["action_id"],
            "skill": action["skill"],
            "agent": action["agent"],
            "decision": "approve",
            "payload": action["payload"],
            "payload_sha256": action["payload_sha256"],
            "approval": approver.approve(review, action),
            **overrides,
        }

    comms, ops = FakeComms(), FakeOps(open_mode="reject")
    deps = make_deps(comms, ops=ops)
    published = await execute_side_effect(deps, rec(actions[0]), message_id="m-pub")
    rejected = await execute_side_effect(deps, rec(actions[1]), message_id="m-rej")
    unapproved = await execute_side_effect(
        deps, rec(actions[0], approval=None), message_id="m-noapp"
    )
    untrusted = await execute_side_effect(
        deps, rec(actions[0], agent="ops-agent"), message_id="m-wrong"
    )
    assert published["status"] == "published"
    assert rejected["status"] == "failed"
    assert unapproved["status"] == "failed"
    assert untrusted["status"] == "failed"

    # Unavailable path (re-raising for Temporal retry).
    class _FailPost(httpx.AsyncBaseTransport):
        def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
            self._inner = inner

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            if request.method == "POST":
                raise httpx.ConnectError("down")
            return await self._inner.handle_async_request(request)

    down = replace(
        deps, a2a=A2AClient(transport=_FailPost(mesh_transport(comms, ops)), poll_seconds=0)
    )
    with pytest.raises(AgentUnavailable):
        await execute_side_effect(
            down, rec(actions[0]), message_id="m-down", raise_unavailable=True
        )

    exported = telemetry.exported.get_finished_spans()
    pub_spans = named(exported, "publish_notice")
    open_spans = named(exported, "open_ticket")
    assert len(pub_spans) == 4
    assert len(open_spans) == 1
    assert dict(pub_spans[0].attributes or {}) == {
        "mesh.skill": "publish_notice",
        "mesh.result": "published",
    }
    assert open_spans[0].status.status_code is StatusCode.ERROR
    assert dict(open_spans[0].attributes or {})["mesh.result"] == "approval_payload"
    counts = {
        (attrs["mesh.skill"], attrs["mesh.result"]): val
        for attrs, val in telemetry.points()["mesh.side_effects"]
    }
    assert counts == {
        ("publish_notice", "published"): 1,
        ("publish_notice", "approval_required"): 1,
        ("publish_notice", "untrusted_agent"): 1,
        ("publish_notice", "unavailable"): 1,
        ("open_ticket", "approval_payload"): 1,
    }


@pytest.mark.anyio
async def test_in_process_graph_run_obeys_allowlist_and_leaks_no_secrets(
    telemetry: Telemetry,
) -> None:
    incident = dict(scenario("renfe-r1-infrastructure")["incident"])
    canary = "CANARY_SECRET_ALERT_TEXT_999"
    nif = "12345678Z"
    iban = "ES9121000418450200051332"
    incident["description"] = {"ca": f"{incident['description']['ca']} {canary} {nif} {iban}"}
    comms = FakeComms()
    deps = make_deps(comms)
    graph = build_graph(deps)
    with span("in-process-run") as root:
        result = await graph.ainvoke(
            initial_state({"incident": incident, "requested_by": "privacy-test"}, deps.policy)
        )
    expected_tid = trace.format_trace_id(root.get_span_context().trace_id)
    assert result["report"]["trace_id"] == expected_tid
    exported = telemetry.exported.get_finished_spans()
    assert keys(exported) <= SPAN_KEYS | EVENT_KEYS
    for s in exported:
        assert set(s.resource.attributes) <= RESOURCE_KEYS
    text = dump(exported)
    for forbidden in (canary, nif, iban, "privacy-test"):
        assert forbidden not in text
    assert telemetry.points()["mesh.incidents.completed"] == [({"mesh.outcome": "completed"}, 1)]
