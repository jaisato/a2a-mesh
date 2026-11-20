"""The diagnosis agent's A2A v1.0 server (``a2a-sdk``, JSON-RPC binding), port 8080 in-container.

The Agent Card ``diagnosis-agent`` offers one skill, ``diagnose_incident`` (input
``diagnose-incident-input.v1``), and is signed at startup with the ES256 key at
``MESH_AGENT_SIGNING_KEY_PATH`` (``kid`` = RFC 7638 thumbprint, ``jku`` = the JWKS served at
``/.well-known/jwks.json``). Requests without ``A2A-Version: 1.0`` are refused: the SDK's dispatcher
reads a missing header as 0.3 and the 0.3 compat mode stays off. The executor validates the input,
runs the incident behind ``IncidentRunner``, emits a status update per finished step and ends with
one artifact per contract (diagnosis, action plan, each notice draft, report). Tasks live in the
SDK's in-memory store until PR 6 moves their state to Postgres.
"""

import logging
import os
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

import httpx
import uvicorn
from a2a.helpers.proto_helpers import new_task
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import create_agent_card_routes, create_jsonrpc_routes
from a2a.server.tasks import InMemoryTaskStore, TaskUpdater
from a2a.types import AgentCapabilities, AgentCard, AgentInterface, AgentSkill, Part, TaskState
from a2a.utils.constants import PROTOCOL_VERSION_1_0, VERSION_HEADER
from a2a.utils.errors import (
    JSON_RPC_ERROR_CODE_MAP,
    UnsupportedOperationError,
    VersionNotSupportedError,
)
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from a2a_mesh import __version__
from a2a_mesh.adapters.a2a_client import USAGE_METADATA_KEY, A2AClient, from_struct, to_value
from a2a_mesh.adapters.llm import LlmSettings, build_chat_model
from a2a_mesh.adapters.mcp_client import McpToolbox
from a2a_mesh.contracts import ContractError, validate
from a2a_mesh.diagnosis.graph import AGENT_NAME, GraphDeps
from a2a_mesh.diagnosis.runner import IncidentRunner, InProcessRunner
from a2a_mesh.policies import load_policy
from a2a_mesh.registry import AgentRegistry, load_registry_config, load_trust
from a2a_mesh.security import load_private_key, public_jwk, sign_card

__all__ = [
    "INPUT_CONTRACT",
    "SKILL",
    "DiagnosisExecutor",
    "ServerSettings",
    "agent_card",
    "build_app",
    "build_runtime",
    "main",
]

SKILL: Final = "diagnose_incident"
INPUT_CONTRACT: Final = "diagnose-incident-input.v1"
CONTRACT_METADATA_KEY: Final = "mesh.contract"
_JSON: Final = "application/json"
_VERSION: Final = re.compile(r"1(\.[0-9]{1,3}){0,2}")
_VERSION_NOT_SUPPORTED: Final = JSON_RPC_ERROR_CODE_MAP[VersionNotSupportedError]
_log = logging.getLogger(__name__)


def agent_card(public_url: str) -> AgentCard:
    """The unsigned card; ``sign_card`` adds the signature at startup."""
    return AgentCard(
        name=AGENT_NAME,
        description=(
            "Diagnoses Rodalies incidents with read-only tools, plans policy-checked actions and "
            "delegates passenger-notice drafts to comms-agent. It never performs side effects."
        ),
        version=__version__,
        supported_interfaces=[
            AgentInterface(
                url=public_url.rstrip("/") + "/",
                protocol_binding="JSONRPC",
                protocol_version=PROTOCOL_VERSION_1_0,
            )
        ],
        capabilities=AgentCapabilities(streaming=False, push_notifications=False),
        default_input_modes=[_JSON],
        default_output_modes=[_JSON],
        skills=[
            AgentSkill(
                id=SKILL,
                name="Diagnose incident",
                description=(
                    "Input: one data part with diagnose-incident-input.v1. Output artifacts: "
                    "diagnosis.v1, action-plan.v1, notice-draft.v1 (one per language) and "
                    "incident-report.v1; usage.v1 in task metadata under mesh.usage."
                ),
                tags=["rodalies", "incident", "diagnosis"],
                input_modes=[_JSON],
                output_modes=[_JSON],
            )
        ],
    )


def _first_data(context: RequestContext) -> Any:
    message = context.message
    if message is None:
        return None
    return next((from_struct(p.data) for p in message.parts if p.HasField("data")), None)


class DiagnosisExecutor(AgentExecutor):
    def __init__(self, runner: IncidentRunner) -> None:
        self._runner = runner

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        task_id, context_id = context.task_id or "", context.context_id or ""
        if context.current_task is None:
            history = [context.message] if context.message is not None else []
            await event_queue.enqueue_event(
                new_task(task_id, context_id, TaskState.TASK_STATE_SUBMITTED, history=history)
            )
        updater = TaskUpdater(event_queue, task_id, context_id)
        payload = _first_data(context)
        try:
            validate(INPUT_CONTRACT, payload)
        except ContractError as error:
            await updater.reject(updater.new_agent_message([Part(text=str(error)[:500])]))
            return
        await updater.start_work()

        async def on_step(node: str) -> None:
            await updater.update_status(
                TaskState.TASK_STATE_WORKING,
                message=updater.new_agent_message([Part(text=f"{node} finished")]),
            )

        try:
            result = await self._runner.run(payload, on_step)
        except Exception as error:  # noqa: BLE001 - report the failure on the task, never the data
            _log.error("incident run failed: %s", type(error).__name__)
            await updater.failed(updater.new_agent_message([Part(text="incident run failed")]))
            return
        outputs = [
            ("diagnosis", "diagnosis.v1", result.diagnosis),
            ("action-plan", "action-plan.v1", result.plan),
            *((f"notice-draft-{d['language']}", "notice-draft.v1", d) for d in result.drafts),
            ("incident-report", "incident-report.v1", result.report),
        ]
        for name, contract, value in outputs:
            await updater.add_artifact(
                [Part(data=to_value(value), media_type=_JSON)],
                name=name,
                metadata={CONTRACT_METADATA_KEY: contract},
            )
        metadata = {USAGE_METADATA_KEY: result.usage} if result.usage is not None else None
        await updater.update_status(TaskState.TASK_STATE_COMPLETED, metadata=metadata)

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:  # noqa: ARG002
        raise UnsupportedOperationError(message="diagnose_incident tasks cannot be cancelled yet")


def _require_version(
    endpoint: Callable[[Request], Awaitable[Response]],
) -> Callable[[Request], Awaitable[Response]]:
    """Refuse anything but ``A2A-Version: 1.x`` before the SDK, whose error echoes the value."""

    async def guarded(request: Request) -> Response:
        if _VERSION.fullmatch(request.headers.get(VERSION_HEADER, "")):
            return await endpoint(request)
        # The body is not read: refusing must not parse untrusted input, so the id is null.
        return JSONResponse(
            {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": _VERSION_NOT_SUPPORTED, "message": "A2A-Version 1.0 is required"},
            }
        )

    return guarded


async def _healthz(_request: Request) -> JSONResponse:
    return JSONResponse({"status": "ok"})


def build_app(card: AgentCard, jwks: Mapping[str, Any], runner: IncidentRunner) -> Starlette:
    handler = DefaultRequestHandler(
        agent_executor=DiagnosisExecutor(runner), task_store=InMemoryTaskStore(), agent_card=card
    )
    document = dict(jwks)

    async def serve_jwks(_request: Request) -> JSONResponse:
        return JSONResponse(document)

    return Starlette(
        routes=[
            *create_agent_card_routes(card),
            Route("/.well-known/jwks.json", serve_jwks, methods=["GET"]),
            Route("/healthz", _healthz, methods=["GET"]),
            *(
                Route(route.path, _require_version(route.endpoint), methods=["POST"])
                for route in create_jsonrpc_routes(handler, rpc_url="/", enable_v0_3_compat=False)
            ),
        ]
    )


@dataclass(frozen=True, slots=True)
class ServerSettings:
    public_url: str
    signing_key_path: Path
    mcp_url: str
    port: int

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "ServerSettings":
        values = os.environ if env is None else env
        key = values.get("MESH_AGENT_SIGNING_KEY_PATH")
        if not key:
            raise ValueError("MESH_AGENT_SIGNING_KEY_PATH is required to sign the agent card")
        return cls(
            values.get("MESH_PUBLIC_URL", "http://diagnosis-agent:8080"),
            Path(key),
            values.get("MESH_MCP_URL", "http://mesh-tools:8080/mcp"),
            int(values.get("PORT", "8080")),
        )


def build_runtime(settings: ServerSettings) -> Starlette:
    """Wire the real adapters from the environment; every misconfiguration fails here."""
    key_pem = settings.signing_key_path.read_bytes()
    jwk = public_jwk(load_private_key(settings.signing_key_path))
    public = settings.public_url.rstrip("/")
    card = sign_card(agent_card(public), key_pem, f"{public}/.well-known/jwks.json")
    llm = LlmSettings.from_env()
    deps = GraphDeps(
        model=build_chat_model(llm),
        llm=llm,
        tools=McpToolbox(settings.mcp_url),
        registry=AgentRegistry(load_registry_config(), load_trust(), httpx.AsyncClient()),
        a2a=A2AClient(),
        policy=load_policy(),
    )
    return build_app(card, {"keys": [jwk]}, InProcessRunner(deps))


def main() -> None:  # pragma: no cover - process entry point, exercised by compose
    logging.basicConfig(level=logging.INFO)
    settings = ServerSettings.from_env()
    uvicorn.run(build_runtime(settings), host="0.0.0.0", port=settings.port)  # noqa: S104
