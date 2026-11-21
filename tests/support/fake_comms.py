"""An in-process A2A v1.0 comms agent built with ``a2a-sdk``: signed card, JWKS, draft_notice.

It answers ``draft_notice`` with one schema-valid ``notice-draft.v1`` per requested language and
reports its usage in ``mesh.usage``, so the graph and the A2A client meet a real SDK server
without Docker or Java. ``publish_notice`` records every call (approval included) and publishes
once per ``notice_id``; it trusts the caller, so tests check the approvals it received.
Behaviour switches let tests make it fail in specific ways.
"""

import asyncio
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

BASE = "http://comms-agent:8080"
TITLES = {"ca": "Avís de servei", "es": "Aviso de servicio", "en": "Service notice"}
DISCLOSURE = {
    "ca": "Avís redactat amb IA i revisat per una persona abans de publicar-lo.",
    "es": "Aviso redactado con IA y revisado por una persona antes de publicarlo.",
    "en": "Notice drafted with AI and reviewed by a person before publication.",
}


@dataclass
class FakeComms:
    """Records what it received; ``mode`` picks the behaviour of the next calls."""

    key: TestKey = field(default_factory=TestKey)
    mode: str = "ok"  # ok fail invalid no-artifacts bad-usage non-data one-language other-action
    publish_mode: str = "ok"  # ok reject reject-once fail
    publish_reason: str = "approval_payload"  # the mesh.reason of a rejected publish
    requests: list[dict[str, Any]] = field(default_factory=list)
    publish_calls: list[dict[str, Any]] = field(default_factory=list)
    board: dict[str, dict[str, Any]] = field(default_factory=dict)
    headers: list[dict[str, str]] = field(default_factory=list)
    skills: list[str] = field(default_factory=lambda: ["draft_notice", "publish_notice"])
    publish_started: asyncio.Event | None = None
    publish_gate: asyncio.Event | None = None

    def app(self) -> Starlette:
        card = self.key.sign(build_card("comms-agent", f"{BASE}/", self.skills))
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


def _drafts(request: dict[str, Any], mode: str) -> list[dict[str, Any]]:
    incident = request["incident"]
    drafts = []
    languages = request["languages"][:1] if mode == "one-language" else request["languages"]
    action_id = "act-someone-else" if mode == "other-action" else request["action_id"]
    for language in languages:
        drafts.append(
            {
                "notice_id": f"ntc-{request['action_id'].removeprefix('act-')}-{language}",
                "incident_id": incident["incident_id"],
                "action_id": action_id,
                "language": language,
                "title": TITLES[language] if mode != "invalid" else "",
                "body": f"{TITLES[language]}: {', '.join(incident['lines'])}.",
                "lines": incident["lines"],
                "channels": request["channels"],
                "ai_disclosure": {"generated": True, "text": DISCLOSURE[language]},
                "generated_by": {"agent": "comms-agent", "model": "fake-comms"},
            }
        )
    return drafts


PUBLISHED_AT = "2026-11-20T08:00:00Z"


async def _publish(
    agent: FakeComms, request: dict[str, Any], context: RequestContext, event_queue: EventQueue
) -> None:
    assert context.task_id is not None
    assert context.context_id is not None
    agent.publish_calls.append(request)
    if agent.publish_started is not None:
        agent.publish_started.set()
    if agent.publish_gate is not None:
        await agent.publish_gate.wait()
    if context.current_task is None:
        await event_queue.enqueue_event(
            new_task(context.task_id, context.context_id, TaskState.TASK_STATE_SUBMITTED)
        )
    updater = TaskUpdater(event_queue, context.task_id, context.context_id)
    if agent.publish_mode != "ok":
        state = (
            TaskState.TASK_STATE_FAILED
            if agent.publish_mode == "fail"
            else TaskState.TASK_STATE_REJECTED
        )
        if agent.publish_mode == "reject-once":
            agent.publish_mode = "ok"
        await updater.update_status(state, metadata={"mesh.reason": agent.publish_reason})
        return
    notice = request["notice"]
    published = agent.board.setdefault(
        notice["notice_id"],
        {
            "notice_id": notice["notice_id"],
            "incident_id": notice["incident_id"],
            "language": notice["language"],
            "published_at": PUBLISHED_AT,
            "channels": notice["channels"],
        },
    )
    await updater.add_artifact(
        [Part(data=to_value(published), media_type="application/json")], name="published-notice"
    )
    await updater.update_status(TaskState.TASK_STATE_COMPLETED)


class _Executor(AgentExecutor):
    def __init__(self, agent: FakeComms) -> None:
        self._agent = agent

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        assert context.message is not None
        assert context.task_id is not None
        assert context.context_id is not None
        self._agent.headers.append(dict(context.call_context.state.get("headers", {})))
        request = from_struct(context.message.parts[0].data)
        skill = from_struct(context.message.metadata).get("mesh.skill")
        if skill == "publish_notice":
            await _publish(self._agent, request, context, event_queue)
            return
        self._agent.requests.append(request)
        if context.current_task is None:
            await event_queue.enqueue_event(
                new_task(
                    context.task_id,
                    context.context_id,
                    TaskState.TASK_STATE_SUBMITTED,
                    history=[context.message],
                )
            )
        updater = TaskUpdater(event_queue, context.task_id, context.context_id)
        await updater.start_work()
        mode = self._agent.mode
        if mode == "fail":
            await updater.failed()
            return
        if mode == "non-data":
            await updater.add_artifact([Part(text="plain text")], name="draft")
        elif mode != "no-artifacts":
            for draft in _drafts(request, mode):
                await updater.add_artifact(
                    [Part(data=to_value(draft), media_type="application/json")],
                    name=f"notice-draft-{draft['language']}",
                )
        usage: Any = {
            "model": "fake-comms",
            "input_tokens": 300,
            "output_tokens": 120 * len(request["languages"]),
            "cost_usd": 0.0,
        }
        if mode == "bad-usage":
            usage = {"model": "fake-comms", "input_tokens": -1}
        await updater.update_status(TaskState.TASK_STATE_COMPLETED, metadata={"mesh.usage": usage})

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        raise NotImplementedError
