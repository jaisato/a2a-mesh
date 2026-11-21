"""The diagnosis agent's A2A v1.0 server (``a2a-sdk``, JSON-RPC binding), port 8080 in-container.

The Agent Card ``diagnosis-agent`` offers one skill, ``diagnose_incident`` (input
``diagnose-incident-input.v1``), and is signed at startup with the ES256 key at
``MESH_AGENT_SIGNING_KEY_PATH`` (``kid`` = RFC 7638 thumbprint, ``jku`` = the JWKS served at
``/.well-known/jwks.json``). Requests without ``A2A-Version: 1.0`` are refused: the SDK's dispatcher
reads a missing header as 0.3 and the 0.3 compat mode stays off. The executor validates the input,
starts (or attaches to) the incident's Temporal workflow and returns the task as ``working`` at
once; the workflow publishes every later state, ending with one artifact per contract (diagnosis,
action plan, each notice draft, report), to the Postgres task store that ``GetTask`` reads, so a
restart of this server loses no task (ADR-0005). While the run waits for its human review the task
is ``input-required`` with a ``review-request.v1`` artifact; a ``SendMessage`` to that task with a
``review-submission.v1`` data part goes to the run's ``review`` Update (ADR-0007): accepted, the
call returns the task and the run goes on; refused, the call fails with ``InvalidParams`` and a
fixed reason code, never with any part of the submission. ``DiagnosisRequestHandler`` does this
before the SDK's task machinery, so a refusal leaves the task as it was and the submission, which
carries approval tokens, never reaches the task history.
"""

import asyncio
import logging
import os
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Protocol

import uvicorn
from a2a.helpers.proto_helpers import new_task
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.context import ServerCallContext
from a2a.server.events import EventQueue
from a2a.server.routes import create_agent_card_routes, create_jsonrpc_routes
from a2a.server.tasks import TaskStore, TaskUpdater
from a2a.types import (
    AgentCapabilities,
    AgentCard,
    AgentInterface,
    AgentSkill,
    Message,
    Part,
    SendMessageRequest,
    Task,
    TaskState,
)
from a2a.utils.constants import PROTOCOL_VERSION_1_0, VERSION_HEADER
from a2a.utils.errors import (
    JSON_RPC_ERROR_CODE_MAP,
    InvalidParamsError,
    UnsupportedOperationError,
    VersionNotSupportedError,
)
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from a2a_mesh import __version__
from a2a_mesh.adapters.a2a_client import from_struct
from a2a_mesh.contracts import ContractError, validate
from a2a_mesh.diagnosis.graph import AGENT_NAME
from a2a_mesh.diagnosis.settings import Backends
from a2a_mesh.diagnosis.task_state import (
    SEQ_METADATA_KEY,
    WORKFLOW_METADATA_KEY,
    TaskRef,
    TaskStateStore,
)
from a2a_mesh.diagnosis.temporal_runner import ReviewRefused, TemporalRunner
from a2a_mesh.diagnosis.workflow import workflow_id
from a2a_mesh.policies import load_policy
from a2a_mesh.security import load_private_key, public_jwk, sign_card
from a2a_mesh.telemetry import configure
from a2a_mesh.telemetry.a2a import TracedRequestHandler
from a2a_mesh.telemetry.metrics import A2A_ERRORS

__all__ = [
    "INPUT_CONTRACT",
    "SKILL",
    "DiagnosisExecutor",
    "DiagnosisRequestHandler",
    "IncidentStarter",
    "ServerSettings",
    "agent_card",
    "build_app",
    "build_runtime",
    "main",
]

SKILL: Final = "diagnose_incident"
INPUT_CONTRACT: Final = "diagnose-incident-input.v1"
_JSON: Final = "application/json"
_VERSION: Final = re.compile(r"1(\.[0-9]{1,3}){0,2}")
_VERSION_NOT_SUPPORTED: Final = JSON_RPC_ERROR_CODE_MAP[VersionNotSupportedError]
_FINISHED: Final = frozenset(
    {
        TaskState.TASK_STATE_COMPLETED,
        TaskState.TASK_STATE_FAILED,
        TaskState.TASK_STATE_CANCELED,
        TaskState.TASK_STATE_REJECTED,
    }
)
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


def _data(message: Message | None) -> Any:
    if message is None:
        return None
    return next((from_struct(p.data) for p in message.parts if p.HasField("data")), None)


def _first_data(context: RequestContext) -> Any:
    return _data(context.message)


class IncidentStarter(Protocol):
    """Starts (or attaches ``task`` to) the incident's run and hands it reviews; ``TemporalRunner``
    in production. ``review`` raises ``ReviewRefused`` with a fixed code."""

    async def start(self, request: Mapping[str, Any], task: TaskRef) -> str: ...

    async def review(self, wid: str, submission: Mapping[str, Any]) -> dict[str, Any]: ...


class DiagnosisExecutor(AgentExecutor):
    def __init__(self, runner: IncidentStarter) -> None:
        self._runner = runner

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        task_id, context_id = context.task_id or "", context.context_id or ""
        if context.current_task is not None:
            return  # a follow-up message to a task that already follows its workflow
        message = context.message
        history = [message] if message is not None else []
        updater = TaskUpdater(event_queue, task_id, context_id)
        payload = _first_data(context)
        try:
            validate(INPUT_CONTRACT, payload)
        except ContractError as error:
            await event_queue.enqueue_event(
                new_task(task_id, context_id, TaskState.TASK_STATE_SUBMITTED, history=history)
            )
            await updater.reject(updater.new_agent_message([Part(text=str(error)[:500])]))
            return
        task = new_task(task_id, context_id, TaskState.TASK_STATE_WORKING, history=history)
        task.status.timestamp.GetCurrentTime()
        wid = workflow_id(payload["incident"]["incident_id"])
        task.metadata.update({SEQ_METADATA_KEY: 0, WORKFLOW_METADATA_KEY: wid})
        await event_queue.enqueue_event(task)  # the only SDK write: the workflow publishes the rest
        ref: TaskRef = {
            "task_id": task_id,
            "context_id": context_id,
            "owner": context.call_context.user.user_name,
        }
        try:
            await self._runner.start(payload, ref)
        except Exception as error:  # noqa: BLE001 - report the failure on the task, never the data
            _log.error("incident start failed: %s", type(error).__name__)
            await updater.failed(updater.new_agent_message([Part(text="incident run failed")]))

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:  # noqa: ARG002
        raise UnsupportedOperationError(message="diagnose_incident tasks cannot be cancelled yet")


class DiagnosisRequestHandler(TracedRequestHandler):
    """The traced SDK handler, with reviews routed to the run's Update before the SDK sees them.

    A message to a task waiting for its review, or any review-shaped data part (an object with a
    ``review_id`` or ``decisions``) sent to a task that follows a run, goes to the Update whatever
    the task's state: the validator decides, so a submission that arrives while the run is applying
    an earlier one is not lost. A finished task refuses it (``review_closed``); nothing is ever
    answered as a success without the Update having accepted it.
    """

    def __init__(self, runner: IncidentStarter, store: TaskStore, card: AgentCard) -> None:
        super().__init__(
            agent_executor=DiagnosisExecutor(runner), task_store=store, agent_card=card
        )
        self._runner = runner
        self._store = store

    async def _dispatch_message(
        self, params: SendMessageRequest, context: ServerCallContext
    ) -> Message | Task:
        task_id = params.message.task_id
        task = await self._store.get(task_id, context) if task_id else None
        submission = _data(params.message)
        review_shaped = isinstance(submission, dict) and (
            "review_id" in submission or "decisions" in submission
        )
        if task is None or not (
            review_shaped or task.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
        ):
            return await super()._dispatch_message(params, context)
        workflow = from_struct(task.metadata).get(WORKFLOW_METADATA_KEY)
        try:
            if task.status.state in _FINISHED or not isinstance(workflow, str):
                raise ReviewRefused("review_closed")
            if not isinstance(submission, dict):
                raise ReviewRefused("submission_malformed")
            await self._runner.review(workflow, submission)
        except ReviewRefused as refused:
            raise InvalidParamsError(message=refused.code) from None
        return await self._store.get(task_id, context) or task


def _require_version(
    endpoint: Callable[[Request], Awaitable[Response]],
) -> Callable[[Request], Awaitable[Response]]:
    """Refuse anything but ``A2A-Version: 1.x`` before the SDK, whose error echoes the value."""

    async def guarded(request: Request) -> Response:
        if _VERSION.fullmatch(request.headers.get(VERSION_HEADER, "")):
            return await endpoint(request)
        A2A_ERRORS.add(1, {"a2a.method.name": "unknown", "error.type": "VersionNotSupportedError"})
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


def build_app(
    card: AgentCard, jwks: Mapping[str, Any], runner: IncidentStarter, store: TaskStore
) -> Starlette:
    handler = DiagnosisRequestHandler(runner, store, card)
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
    port: int
    backends: Backends

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "ServerSettings":
        values = os.environ if env is None else env
        key = values.get("MESH_AGENT_SIGNING_KEY_PATH")
        if not key:
            raise ValueError("MESH_AGENT_SIGNING_KEY_PATH is required to sign the agent card")
        return cls(
            values.get("MESH_PUBLIC_URL", "http://diagnosis-agent:8080"),
            Path(key),
            int(values.get("PORT", "8080")),
            Backends.from_env(values),
        )


async def build_runtime(settings: ServerSettings) -> tuple[Starlette, TaskStateStore]:
    """Wire the card, Temporal and the task store from the environment; misconfiguration fails."""
    key_pem = settings.signing_key_path.read_bytes()
    jwk = public_jwk(load_private_key(settings.signing_key_path))
    public = settings.public_url.rstrip("/")
    card = sign_card(agent_card(public), key_pem, f"{public}/.well-known/jwks.json")
    store = settings.backends.store(create_table=True)
    runner = TemporalRunner(await settings.backends.temporal(), store, load_policy())
    return build_app(card, {"keys": [jwk]}, runner, store), store


async def _serve(settings: ServerSettings) -> None:  # pragma: no cover - exercised by compose
    app, store = await build_runtime(settings)
    await store.initialize()  # create the task table before the first request
    config = uvicorn.Config(app, host="0.0.0.0", port=settings.port)  # noqa: S104
    await uvicorn.Server(config).serve()


def main() -> None:  # pragma: no cover - process entry point, exercised by compose
    logging.basicConfig(level=logging.INFO)
    configure("mesh-diagnosis-agent")
    asyncio.run(_serve(ServerSettings.from_env()))
