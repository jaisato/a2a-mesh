"""An in-process A2A v1.0 ops agent built with ``a2a-sdk``: signed card, JWKS, two skills.

``propose_ticket`` answers with one schema-valid ``ticket-proposal.v1`` for the action;
``open_ticket`` records every call (approval included) and opens one ticket per ``dedupe_key``,
returning the same ``ticket-ref.v1`` to a redelivery. Like ``FakeComms.publish_notice`` it trusts
its caller: the tests check the approvals it received.
"""

import hashlib
from dataclasses import dataclass, field
from typing import Any

import httpx
from a2a.helpers.proto_helpers import new_task
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import create_agent_card_routes, create_jsonrpc_routes
from a2a.server.tasks import InMemoryTaskStore, TaskUpdater
from a2a.types import Part, TaskState
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from a2a_mesh.adapters.a2a_client import from_struct, to_value
from tests.support.cards import TestKey, build_card

BASE = "http://ops-agent:8080"
OPENED_AT = "2026-11-20T08:00:00Z"


@dataclass
class FakeOps:
    """Records what it received; ``mode`` (ok, fail) and ``open_mode`` (ok, reject, fail)."""

    key: TestKey = field(default_factory=TestKey)
    mode: str = "ok"
    open_mode: str = "ok"
    proposals: list[dict[str, Any]] = field(default_factory=list)
    open_calls: list[dict[str, Any]] = field(default_factory=list)
    tickets: dict[str, dict[str, Any]] = field(default_factory=dict)

    def app(self) -> Starlette:
        card = self.key.sign(build_card("ops-agent", f"{BASE}/", ["propose_ticket", "open_ticket"]))
        handler = DefaultRequestHandler(
            agent_executor=_Executor(self), task_store=InMemoryTaskStore(), agent_card=card
        )
        jwks = {"keys": [self.key.jwk]}

        async def serve_jwks(_request: Request) -> JSONResponse:
            return JSONResponse(jwks)

        return Starlette(
            routes=[
                *create_agent_card_routes(card),
                Route("/.well-known/jwks.json", serve_jwks),
                *create_jsonrpc_routes(handler, rpc_url="/"),
            ]
        )

    def transport(self) -> httpx.ASGITransport:
        return httpx.ASGITransport(app=self.app())


def proposal_for(request: dict[str, Any]) -> dict[str, Any]:
    incident = request["incident"]
    digest = hashlib.sha256(f"{incident['incident_id']}|infrastructure".encode()).hexdigest()
    return {
        "proposal_id": f"tkp-{request['action_id'].removeprefix('act-')}",
        "incident_id": incident["incident_id"],
        "action_id": request["action_id"],
        "dedupe_key": digest,
        "category": "infrastructure",
        "priority": "P2",
        "title": f"Incidencia en {', '.join(incident['lines'])}",
        "description": "Revisar la infraestructura afectada.",
        "affected_lines": incident["lines"],
    }


class _Executor(AgentExecutor):
    def __init__(self, agent: FakeOps) -> None:
        self._agent = agent

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        assert context.message is not None
        assert context.task_id is not None
        assert context.context_id is not None
        request = from_struct(context.message.parts[0].data)
        skill = from_struct(context.message.metadata).get("mesh.skill")
        if context.current_task is None:
            await event_queue.enqueue_event(
                new_task(context.task_id, context.context_id, TaskState.TASK_STATE_SUBMITTED)
            )
        updater = TaskUpdater(event_queue, context.task_id, context.context_id)
        if skill == "propose_ticket":
            self._agent.proposals.append(request)
            if self._agent.mode == "fail":
                await updater.failed()
                return
            value = proposal_for(request)
        else:
            self._agent.open_calls.append(request)
            if self._agent.open_mode != "ok":
                state = (
                    TaskState.TASK_STATE_REJECTED
                    if self._agent.open_mode == "reject"
                    else TaskState.TASK_STATE_FAILED
                )
                await updater.update_status(state, metadata={"mesh.reason": "approval_payload"})
                return
            proposal = request["proposal"]
            value = self._agent.tickets.setdefault(
                proposal["dedupe_key"],
                {
                    "ticket_id": f"TKT-{len(self._agent.tickets) + 1:06d}",
                    "external_ref": proposal["dedupe_key"],
                    "port": "internal",
                    "status": "open",
                    "opened_at": OPENED_AT,
                },
            )
        name = "ticket-proposal" if skill == "propose_ticket" else "ticket-ref"
        await updater.add_artifact(
            [Part(data=to_value(value), media_type="application/json")], name=name
        )
        await updater.update_status(TaskState.TASK_STATE_COMPLETED)

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        raise NotImplementedError
