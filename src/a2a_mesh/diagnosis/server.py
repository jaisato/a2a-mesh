"""The diagnosis agent's A2A v1.0 server (``a2a-sdk``, JSON-RPC binding), port 8080 in-container.

The Agent Card ``diagnosis-agent`` offers one skill, ``diagnose_incident`` (input
``diagnose-incident-input.v1``), declares Keycloak OAuth2 ``clientCredentials`` security schemes
(scopes ``a2a:diagnose_incident`` and ``a2a:review_incident``), and is signed at startup with the
ES256 key at ``MESH_AGENT_SIGNING_KEY_PATH`` (``kid`` = RFC 7638 thumbprint, ``jku`` = the JWKS
served at ``/.well-known/jwks.json``).

``POST /`` requires an RS256 OAuth2 Bearer token for audience ``diagnosis-agent`` (unless
``MESH_AUTH_DISABLED=true`` in ``MESH_ENV=local|test``) and ``A2A-Version: 1.0``. Starting a new
incident requires ``a2a:diagnose_incident``; submitting a review requires ``a2a:review_incident``;
``GetTask`` / ``ListTasks`` accept either scope, enforcing task ownership when the caller lacks
``a2a:review_incident``. Public endpoints (``/.well-known/agent-card.json``,
``/.well-known/jwks.json``, ``/healthz``) stay unauthenticated.
"""

import asyncio
import json
import logging
import os
import re
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Protocol

import uvicorn
from a2a.auth.user import User
from a2a.helpers.proto_helpers import new_task
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.context import ServerCallContext
from a2a.server.events import EventQueue
from a2a.server.routes import create_agent_card_routes, create_jsonrpc_routes
from a2a.server.routes.common import DefaultServerCallContextBuilder
from a2a.server.tasks import TaskStore, TaskUpdater
from a2a.types import (
    AgentCapabilities,
    AgentCard,
    AgentInterface,
    AgentSkill,
    CancelTaskRequest,
    ClientCredentialsOAuthFlow,
    Message,
    OAuth2SecurityScheme,
    OAuthFlows,
    Part,
    Role,
    SecurityRequirement,
    SecurityScheme,
    SendMessageRequest,
    StringList,
    Task,
    TaskState,
)
from a2a.utils.constants import PROTOCOL_VERSION_1_0, VERSION_HEADER
from a2a.utils.errors import (
    JSON_RPC_ERROR_CODE_MAP,
    InternalError,
    InvalidParamsError,
    TaskNotFoundError,
    UnsupportedOperationError,
    VersionNotSupportedError,
)
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from a2a_mesh import __version__
from a2a_mesh.adapters.a2a_client import from_struct, to_value
from a2a_mesh.contracts import ContractError, validate
from a2a_mesh.diagnosis.graph import AGENT_NAME
from a2a_mesh.diagnosis.settings import Backends
from a2a_mesh.diagnosis.task_state import (
    CAN_REVIEW_STATE_KEY,
    SEQ_METADATA_KEY,
    WORKFLOW_METADATA_KEY,
    TaskRef,
    TaskStateStore,
)
from a2a_mesh.diagnosis.temporal_runner import ReviewRefused, TemporalRunner
from a2a_mesh.diagnosis.workflow import workflow_id
from a2a_mesh.policies import load_policy
from a2a_mesh.security import (
    MESH_ENV,
    AuthenticatedCaller,
    BearerAuthError,
    BearerTokenVerifier,
    load_private_key,
    mesh_env,
    public_jwk,
    require_any_scope,
    require_test_env,
    sign_card,
)
from a2a_mesh.telemetry import configure
from a2a_mesh.telemetry.a2a import TracedRequestHandler
from a2a_mesh.telemetry.metrics import A2A_ERRORS

__all__ = [
    "DEFAULT_AUDIENCE",
    "DEFAULT_TOKEN_URL",
    "INPUT_CONTRACT",
    "MAX_REQUEST_BYTES",
    "SCOPE_DIAGNOSE",
    "SCOPE_REVIEW",
    "SKILL",
    "ConformanceExecutor",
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
SCOPE_DIAGNOSE: Final = "a2a:diagnose_incident"
SCOPE_REVIEW: Final = "a2a:review_incident"
DEFAULT_AUDIENCE: Final = "diagnosis-agent"
DEFAULT_TOKEN_URL: Final = "https://auth.mesh.jasato.com/realms/mesh/protocol/openid-connect/token"  # noqa: S105
MAX_REQUEST_BYTES: Final = 256 * 1024
_JSON: Final = "application/json"
_PROBLEM_JSON: Final = "application/problem+json"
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


def agent_card(public_url: str, *, token_url: str = DEFAULT_TOKEN_URL) -> AgentCard:
    """The unsigned card declaring OAuth2 security schemes; ``sign_card`` signs it at startup."""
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
        security_schemes={
            "oauth2": SecurityScheme(
                oauth2_security_scheme=OAuth2SecurityScheme(
                    description="Keycloak OAuth2 client credentials",
                    flows=OAuthFlows(
                        client_credentials=ClientCredentialsOAuthFlow(
                            token_url=token_url,
                            scopes={
                                SCOPE_DIAGNOSE: "Start and poll own incident diagnoses",
                                SCOPE_REVIEW: "Read incidents and submit human review decisions",
                            },
                        )
                    ),
                )
            )
        },
        security_requirements=[
            SecurityRequirement(schemes={"oauth2": StringList(list=[SCOPE_DIAGNOSE])}),
            SecurityRequirement(schemes={"oauth2": StringList(list=[SCOPE_REVIEW])}),
        ],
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


class _BearerUser(User):
    def __init__(self, subject: str) -> None:
        self._subject = subject

    @property
    def is_authenticated(self) -> bool:
        return True

    @property
    def user_name(self) -> str:
        return self._subject


class _AuthContextBuilder(DefaultServerCallContextBuilder):
    """Populates ``ServerCallContext.user`` and reviewer capability from the verified caller."""

    def build(self, request: Request) -> ServerCallContext:
        context = super().build(request)
        caller = getattr(request.state, "caller", None)
        if isinstance(caller, AuthenticatedCaller):
            context.user = _BearerUser(caller.subject)
            context.state["caller"] = caller
            context.state[CAN_REVIEW_STATE_KEY] = SCOPE_REVIEW in caller.scopes
        return context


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
        caller = context.call_context.state.get("caller")
        if isinstance(caller, AuthenticatedCaller) and SCOPE_DIAGNOSE not in caller.scopes:
            await event_queue.enqueue_event(
                new_task(task_id, context_id, TaskState.TASK_STATE_SUBMITTED, history=history)
            )
            await updater.reject(updater.new_agent_message([Part(text="insufficient_scope")]))
            return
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


class ConformanceExecutor(AgentExecutor):
    """A2A TCK 1.0.0.alpha3 executor scenarios selected by ``messageId`` prefix (``tck-*``).

    Wired only when ``MESH_A2A_CONFORMANCE_SCENARIOS=true`` in ``MESH_ENV=local|test`` (used by
    ``make conformance``); every other message delegates to ``DiagnosisExecutor``.
    """

    def __init__(self, delegate: AgentExecutor) -> None:
        self._delegate = delegate

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        message = context.message
        message_id = message.message_id if message is not None else ""
        task_id, context_id = context.task_id or "", context.context_id or ""
        updater = TaskUpdater(event_queue, task_id, context_id)
        history = [message] if message is not None else []
        is_tck_task = context.current_task is not None and WORKFLOW_METADATA_KEY not in from_struct(
            context.current_task.metadata
        )
        if context.current_task is not None and not is_tck_task:
            await self._delegate.execute(context, event_queue)
            return

        # Longest prefixes first: tck-artifact-file-url also starts with tck-artifact-file.
        if message_id.startswith("tck-message-response"):
            await event_queue.enqueue_event(
                Message(
                    message_id=str(uuid.uuid4()),
                    context_id=context_id,
                    role=Role.ROLE_AGENT,
                    parts=[Part(text="Direct message response")],
                )
            )
            return
        if message_id.startswith("tck-reject-task"):
            raise InternalError(message="rejected")
        if message_id.startswith("tck-complete-task"):
            if context.current_task is None:
                await event_queue.enqueue_event(
                    new_task(task_id, context_id, TaskState.TASK_STATE_SUBMITTED, history=history)
                )
            await updater.complete(updater.new_agent_message([Part(text="Hello from TCK")]))
            return
        if message_id.startswith("tck-artifact-text"):
            if context.current_task is None:
                await event_queue.enqueue_event(
                    new_task(task_id, context_id, TaskState.TASK_STATE_SUBMITTED, history=history)
                )
            await updater.add_artifact([Part(text="Generated text content")])
            await updater.complete()
            return
        if message_id.startswith("tck-artifact-file-url"):
            if context.current_task is None:
                await event_queue.enqueue_event(
                    new_task(task_id, context_id, TaskState.TASK_STATE_SUBMITTED, history=history)
                )
            await updater.add_artifact(
                [
                    Part(
                        url="https://example.com/output.txt",
                        filename="output.txt",
                        media_type="text/plain",
                    )
                ]
            )
            await updater.complete()
            return
        if message_id.startswith("tck-artifact-file"):
            if context.current_task is None:
                await event_queue.enqueue_event(
                    new_task(task_id, context_id, TaskState.TASK_STATE_SUBMITTED, history=history)
                )
            await updater.add_artifact(
                [Part(raw=b"tck", filename="output.txt", media_type="text/plain")]
            )
            await updater.complete()
            return
        if message_id.startswith("tck-artifact-data"):
            if context.current_task is None:
                await event_queue.enqueue_event(
                    new_task(task_id, context_id, TaskState.TASK_STATE_SUBMITTED, history=history)
                )
            await updater.add_artifact([Part(data=to_value({"key": "value", "count": 42}))])
            await updater.complete()
            return
        if message_id.startswith("tck-input-required"):
            if context.current_task is None:
                await event_queue.enqueue_event(
                    new_task(task_id, context_id, TaskState.TASK_STATE_SUBMITTED, history=history)
                )
            await updater.requires_input()
            return
        if is_tck_task:
            await updater.complete(updater.new_agent_message([Part(text="TCK follow-up complete")]))
            return
        await self._delegate.execute(context, event_queue)

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        if context.current_task is not None and WORKFLOW_METADATA_KEY not in from_struct(
            context.current_task.metadata
        ):
            updater = TaskUpdater(event_queue, context.task_id or "", context.context_id or "")
            await updater.cancel()
            return
        await self._delegate.cancel(context, event_queue)


class DiagnosisRequestHandler(TracedRequestHandler):
    """The traced SDK handler, with reviews routed to the run's Update before the SDK sees them.

    A message to a task waiting for its review, or any review-shaped data part (an object with a
    ``review_id`` or ``decisions``) sent to a task that follows a run, goes to the Update whatever
    the task's state: the validator decides, so a submission that arrives while the run is applying
    an earlier one is not lost. A finished task refuses it (``review_closed``); nothing is ever
    answered as a success without the Update having accepted it.
    """

    def __init__(
        self,
        runner: IncidentStarter,
        store: TaskStore,
        card: AgentCard,
        *,
        conformance: bool = False,
    ) -> None:
        base: AgentExecutor = DiagnosisExecutor(runner)
        executor: AgentExecutor = ConformanceExecutor(base) if conformance else base
        super().__init__(agent_executor=executor, task_store=store, agent_card=card)
        self._runner = runner
        self._store = store
        self._conformance = conformance

    async def _dispatch_message(
        self, params: SendMessageRequest, context: ServerCallContext
    ) -> Message | Task:
        caller = context.state.get("caller")
        task_id = params.message.task_id
        task = await self._store.get(task_id, context) if task_id else None
        submission = _data(params.message)
        review_shaped = isinstance(submission, dict) and (
            "review_id" in submission or "decisions" in submission
        )
        is_tck_task = (
            self._conformance
            and task is not None
            and WORKFLOW_METADATA_KEY not in from_struct(task.metadata)
        )
        if (
            task is None
            or is_tck_task
            or not (review_shaped or task.status.state == TaskState.TASK_STATE_INPUT_REQUIRED)
        ):
            if isinstance(caller, AuthenticatedCaller) and SCOPE_DIAGNOSE not in caller.scopes:
                raise InvalidParamsError(message="insufficient_scope")
            return await super()._dispatch_message(params, context)
        if isinstance(caller, AuthenticatedCaller) and SCOPE_REVIEW not in caller.scopes:
            raise InvalidParamsError(message="insufficient_scope")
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

    async def on_cancel_task(
        self, params: CancelTaskRequest, context: ServerCallContext
    ) -> Task | None:
        task = await self._store.get(params.id, context)
        if task is None:
            raise TaskNotFoundError()
        if self._conformance and WORKFLOW_METADATA_KEY not in from_struct(task.metadata):
            cancelled: Task | None = await super().on_cancel_task(params, context)
            return cancelled
        raise UnsupportedOperationError(message="diagnose_incident tasks cannot be cancelled yet")


def _problem(error: BearerAuthError) -> JSONResponse:
    title = "Unauthorized" if error.status_code == 401 else "Forbidden"
    www_auth = (
        'Bearer realm="a2a-mesh"'
        if error.status_code == 401
        else 'Bearer error="insufficient_scope"'
    )
    return JSONResponse(
        {
            "type": "about:blank",
            "title": title,
            "status": error.status_code,
            "code": error.code,
        },
        status_code=error.status_code,
        media_type=_PROBLEM_JSON,
        headers={"WWW-Authenticate": www_auth},
    )


def _problem_status(status_code: int, title: str) -> JSONResponse:
    return JSONResponse(
        {"type": "about:blank", "title": title, "status": status_code},
        status_code=status_code,
        media_type=_PROBLEM_JSON,
    )


def _required_scopes(parsed: Mapping[str, Any]) -> tuple[str, ...]:
    if parsed.get("method") != "SendMessage":
        return (SCOPE_DIAGNOSE, SCOPE_REVIEW)
    params = parsed.get("params")
    message = params.get("message") if isinstance(params, dict) else None
    if not isinstance(message, dict):
        return (SCOPE_DIAGNOSE,)
    # Only a follow-up targeting an existing task (camelCase or snake_case proto JSON) is a review;
    # starting a new incident always requires a2a:diagnose_incident regardless of message parts.
    if any(
        isinstance(raw, str) and raw.strip()
        for raw in (message.get("taskId"), message.get("task_id"))
    ):
        return (SCOPE_REVIEW,)
    return (SCOPE_DIAGNOSE,)


async def _read_bounded_body(request: Request, max_bytes: int) -> bytes | None:
    raw_len = request.headers.get("content-length")
    if raw_len is not None:
        try:
            declared = int(raw_len)
        except ValueError:
            declared = -1
        if declared > max_bytes:
            return None
    buf = bytearray()
    async for chunk in request.stream():
        buf.extend(chunk)
        if len(buf) > max_bytes:
            return None
    body = bytes(buf)
    request._body = body
    return body


def _guard_rpc(
    endpoint: Callable[[Request], Awaitable[Response]],
    verifier: BearerTokenVerifier | None,
) -> Callable[[Request], Awaitable[Response]]:
    """Enforce OAuth2 Bearer + skill scope (when enabled), 256 KiB cap and ``A2A-Version: 1.x``."""

    async def guarded(request: Request) -> Response:
        caller: AuthenticatedCaller | None = None
        if verifier is not None:
            try:
                caller = await verifier.verify_header(request.headers.get("authorization"))
            except BearerAuthError as error:
                A2A_ERRORS.add(1, {"a2a.method.name": "unknown", "error.type": error.code})
                return _problem(error)
        if not _VERSION.fullmatch(request.headers.get(VERSION_HEADER, "")):
            A2A_ERRORS.add(
                1, {"a2a.method.name": "unknown", "error.type": "VersionNotSupportedError"}
            )
            # The body is not read: refusing must not parse untrusted input, so the id is null.
            return JSONResponse(
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {
                        "code": _VERSION_NOT_SUPPORTED,
                        "message": "A2A-Version 1.0 is required",
                    },
                }
            )
        body = await _read_bounded_body(request, MAX_REQUEST_BYTES)
        if body is None:
            A2A_ERRORS.add(1, {"a2a.method.name": "unknown", "error.type": "PayloadTooLarge"})
            return _problem_status(413, "Payload Too Large")
        if caller is not None:
            try:
                parsed: Any = json.loads(body)
            except (ValueError, UnicodeDecodeError):
                A2A_ERRORS.add(1, {"a2a.method.name": "unknown", "error.type": "InvalidRequest"})
                return _problem_status(400, "Bad Request")
            if not isinstance(parsed, dict):
                A2A_ERRORS.add(1, {"a2a.method.name": "unknown", "error.type": "InvalidRequest"})
                return _problem_status(400, "Bad Request")
            try:
                require_any_scope(caller, _required_scopes(parsed))
            except BearerAuthError as error:
                A2A_ERRORS.add(1, {"a2a.method.name": "unknown", "error.type": error.code})
                return _problem(error)
            request.state.caller = caller
        return await endpoint(request)

    return guarded


async def _healthz(_request: Request) -> JSONResponse:
    return JSONResponse({"status": "ok"})


def build_app(
    card: AgentCard,
    jwks: Mapping[str, Any],
    runner: IncidentStarter,
    store: TaskStore,
    *,
    verifier: BearerTokenVerifier | None = None,
    conformance: bool = False,
) -> Starlette:
    handler = DiagnosisRequestHandler(runner, store, card, conformance=conformance)
    document = dict(jwks)

    async def serve_jwks(_request: Request) -> JSONResponse:
        return JSONResponse(document)

    @asynccontextmanager
    async def lifespan(_app: Starlette) -> AsyncIterator[None]:
        try:
            yield
        finally:
            if verifier is not None:
                await verifier.aclose()

    return Starlette(
        lifespan=lifespan,
        routes=[
            *create_agent_card_routes(card),
            Route("/.well-known/jwks.json", serve_jwks, methods=["GET"]),
            Route("/healthz", _healthz, methods=["GET"]),
            *(
                Route(route.path, _guard_rpc(route.endpoint, verifier), methods=["POST"])
                for route in create_jsonrpc_routes(
                    handler,
                    rpc_url="/",
                    context_builder=_AuthContextBuilder(),
                    enable_v0_3_compat=False,
                )
            ),
        ],
    )


@dataclass(frozen=True, slots=True)
class ServerSettings:
    public_url: str
    signing_key_path: Path
    port: int
    backends: Backends
    auth_disabled: bool = False
    auth_issuer: str | None = None
    auth_jwks_url: str | None = None
    auth_audience: str = DEFAULT_AUDIENCE
    card_token_url: str = DEFAULT_TOKEN_URL
    conformance: bool = False
    env: str = "production"

    def __post_init__(self) -> None:
        env_map = {MESH_ENV: self.env}
        if self.auth_disabled:
            require_test_env("MESH_AUTH_DISABLED=true", env_map)
        if self.conformance:
            require_test_env("MESH_A2A_CONFORMANCE_SCENARIOS=true", env_map)

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "ServerSettings":
        values = os.environ if env is None else env
        key = values.get("MESH_AGENT_SIGNING_KEY_PATH")
        if not key:
            raise ValueError("MESH_AGENT_SIGNING_KEY_PATH is required to sign the agent card")
        auth_disabled = (values.get("MESH_AUTH_DISABLED") or "").strip().lower() == "true"
        if auth_disabled:
            require_test_env("MESH_AUTH_DISABLED=true", values)
            auth_issuer = (values.get("MESH_AUTH_ISSUER") or "").strip() or None
            auth_jwks_url = (values.get("MESH_AUTH_JWKS_URL") or "").strip() or None
        else:
            auth_issuer = (values.get("MESH_AUTH_ISSUER") or "").strip()
            auth_jwks_url = (values.get("MESH_AUTH_JWKS_URL") or "").strip()
            if not auth_issuer:
                raise ValueError("MESH_AUTH_ISSUER is required when authentication is enabled")
            if not auth_jwks_url:
                raise ValueError("MESH_AUTH_JWKS_URL is required when authentication is enabled")
        conformance = (values.get("MESH_A2A_CONFORMANCE_SCENARIOS") or "").strip().lower() == "true"
        if conformance:
            require_test_env("MESH_A2A_CONFORMANCE_SCENARIOS=true", values)
        auth_audience = (values.get("MESH_AUTH_AUDIENCE") or DEFAULT_AUDIENCE).strip()
        explicit_token_url = (values.get("MESH_AUTH_TOKEN_URL") or "").strip()
        if explicit_token_url:
            card_token_url = explicit_token_url
        elif auth_issuer:
            card_token_url = f"{auth_issuer.rstrip('/')}/protocol/openid-connect/token"
        else:
            card_token_url = DEFAULT_TOKEN_URL
        return cls(
            values.get("MESH_PUBLIC_URL", "http://diagnosis-agent:8080"),
            Path(key),
            int(values.get("PORT", "8080")),
            Backends.from_env(values),
            auth_disabled=auth_disabled,
            auth_issuer=auth_issuer,
            auth_jwks_url=auth_jwks_url,
            auth_audience=auth_audience,
            card_token_url=card_token_url,
            conformance=conformance,
            env=mesh_env(values),
        )


async def build_runtime(settings: ServerSettings) -> tuple[Starlette, TaskStateStore]:
    """Wire the card, auth verifier, Temporal and task store from the environment."""
    key_pem = settings.signing_key_path.read_bytes()
    jwk = public_jwk(load_private_key(settings.signing_key_path))
    public = settings.public_url.rstrip("/")
    card = sign_card(
        agent_card(public, token_url=settings.card_token_url),
        key_pem,
        f"{public}/.well-known/jwks.json",
    )
    verifier: BearerTokenVerifier | None = None
    if not settings.auth_disabled:
        if not settings.auth_issuer or not settings.auth_jwks_url:
            raise ValueError("MESH_AUTH_ISSUER and MESH_AUTH_JWKS_URL are required")
        verifier = BearerTokenVerifier(
            settings.auth_jwks_url,
            settings.auth_issuer,
            settings.auth_audience,
        )
    store = settings.backends.store(create_table=True)
    runner = TemporalRunner(await settings.backends.temporal(), store, load_policy())
    return (
        build_app(
            card,
            {"keys": [jwk]},
            runner,
            store,
            verifier=verifier,
            conformance=settings.conformance,
        ),
        store,
    )


async def _serve(settings: ServerSettings) -> None:  # pragma: no cover - exercised by compose
    app, store = await build_runtime(settings)
    await store.initialize()  # create the task table before the first request
    config = uvicorn.Config(app, host="0.0.0.0", port=settings.port)  # noqa: S104
    await uvicorn.Server(config).serve()


def main() -> None:  # pragma: no cover - process entry point, exercised by compose
    logging.basicConfig(level=logging.INFO)
    configure("mesh-diagnosis-agent")
    asyncio.run(_serve(ServerSettings.from_env()))
