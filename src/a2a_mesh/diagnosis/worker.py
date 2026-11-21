"""The diagnosis worker: runs ``IncidentResponseWorkflow`` and its activities (queue ``diagnosis``).

Same image as the A2A server, its own process (``diagnosis-worker``). It wires the graph's real
adapters (LLM, mesh-tools, the signed-card registry, the OAuth2-authenticated A2A client towards
comms and ops) and the task store it publishes to, and serves ``/healthz`` on ``PORT`` for the
Compose healthcheck. It pins the approver's public JWKS (``MESH_APPROVAL_JWKS_FILE``, required)
that every approval of a review must verify against. The fake LLM, ``MESH_FAULT_POINT``, a test
approver key and ``MESH_REVIEW_TIMERS_SECONDS`` are refused at startup unless ``MESH_ENV`` is
``local`` or ``test``.
"""

import asyncio
import json
import logging
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any, Final

import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from temporalio.client import Client
from temporalio.worker import Worker
from temporalio.worker.workflow_sandbox import SandboxedWorkflowRunner, SandboxRestrictions

from a2a_mesh.adapters.a2a_client import A2AClient
from a2a_mesh.adapters.llm import LlmSettings, build_chat_model
from a2a_mesh.adapters.mcp_client import McpToolbox
from a2a_mesh.diagnosis.activities import IncidentActivities, fault_point
from a2a_mesh.diagnosis.graph import GraphDeps
from a2a_mesh.diagnosis.settings import Backends
from a2a_mesh.diagnosis.task_state import TaskStateStore
from a2a_mesh.diagnosis.workflow import TASK_QUEUE, IncidentResponseWorkflow
from a2a_mesh.policies import load_policy
from a2a_mesh.registry import AgentRegistry, load_registry_config, load_trust
from a2a_mesh.security import (
    TEST_ENVIRONMENTS,
    ClientCredentialsTokenSource,
    mesh_env,
    require_test_env,
)
from a2a_mesh.security.approvals import JwksError, is_test_only, parse_jwks
from a2a_mesh.telemetry import configure
from a2a_mesh.telemetry.spans import ainject_trace

__all__ = [
    "APPROVAL_JWKS_ENV",
    "REVIEW_TIMERS_ENV",
    "WorkerSettings",
    "approver_jwks",
    "build_deps",
    "build_worker",
    "main",
    "review_timers",
    "workflow_runner",
]

APPROVAL_JWKS_ENV: Final = "MESH_APPROVAL_JWKS_FILE"
REVIEW_TIMERS_ENV: Final = "MESH_REVIEW_TIMERS_SECONDS"
_TEST_FILE: Final = re.compile(r"(^|[-_.])test([-_.]|$)")  # the same rule as ops-agent

_log = logging.getLogger(__name__)


def approver_jwks(env: Mapping[str, str]) -> dict[str, Any]:
    """The approver's public JWKS from ``MESH_APPROVAL_JWKS_FILE``: required, pinned, ES256 only.

    A test key (``mesh_test_only``, or ``test`` in the file name) starts only in local or test.
    """
    configured = env.get(APPROVAL_JWKS_ENV)
    if not configured:
        raise ValueError(f"{APPROVAL_JWKS_ENV} is required: approvals must verify against a key")
    path = Path(configured)
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
        parse_jwks(document)
    except (OSError, UnicodeDecodeError, ValueError) as error:
        what = str(error) if isinstance(error, JwksError) else type(error).__name__
        raise ValueError(f"{APPROVAL_JWKS_ENV} is not a usable JWKS: {what}") from None
    if is_test_only(document) or _TEST_FILE.search(path.name):
        require_test_env(f"{APPROVAL_JWKS_ENV} with a test approver key", env)
    return dict(document)


def review_timers(env: Mapping[str, str]) -> tuple[int, int, int] | None:
    """``MESH_REVIEW_TIMERS_SECONDS=remind,escalate,expire`` (local and test only), or None."""
    configured = env.get(REVIEW_TIMERS_ENV) or None
    if configured is None:
        return None
    require_test_env(f"{REVIEW_TIMERS_ENV}={configured}", env)
    parts = configured.split(",")
    if len(parts) != 3 or not all(part.isdigit() for part in parts):
        raise ValueError(f"{REVIEW_TIMERS_ENV} must be three integers: remind,escalate,expire")
    remind, escalate, expire = (int(part) for part in parts)
    if not 0 < remind < escalate < expire:
        raise ValueError(f"{REVIEW_TIMERS_ENV} must strictly increase from at least 1 second")
    return remind, escalate, expire


def workflow_runner() -> SandboxedWorkflowRunner:
    """The sandbox the workflow runs in, the same for workers and the replay tests.

    ``cryptography`` passes through: the review validator verifies ES256 approvals with it, and it
    imports its OpenSSL backend lazily, which the sandbox cannot re-import (deterministic anyway).
    """
    restrictions = SandboxRestrictions.default.with_passthrough_modules("cryptography")
    return SandboxedWorkflowRunner(restrictions=restrictions)


@dataclass(frozen=True, slots=True)
class WorkerSettings:
    mcp_url: str
    port: int
    backends: Backends
    fault: str | None
    approver_jwks: dict[str, Any]
    review_timers: tuple[int, int, int] | None
    oauth_token_url: str | None = None
    oauth_client_id: str = "diagnosis-worker"
    oauth_client_secret: str | None = None

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "WorkerSettings":
        values = os.environ if env is None else env
        token_url = (values.get("MESH_OIDC_TOKEN_URL") or "").strip() or None
        client_id = (values.get("MESH_OAUTH_CLIENT_ID") or "diagnosis-worker").strip()
        client_secret = (values.get("MESH_OAUTH_CLIENT_SECRET") or "").strip() or None
        if bool(token_url) != bool(client_secret):
            raise ValueError(
                "MESH_OIDC_TOKEN_URL and MESH_OAUTH_CLIENT_SECRET must be configured together"
            )
        if token_url is None and mesh_env(values) not in TEST_ENVIRONMENTS:
            raise ValueError(
                "MESH_OIDC_TOKEN_URL and MESH_OAUTH_CLIENT_SECRET are required "
                "outside local or test"
            )
        return cls(
            values.get("MESH_MCP_URL", "http://mesh-tools:8080/mcp"),
            int(values.get("PORT", "8080")),
            Backends.from_env(values),
            fault_point(values),
            approver_jwks(values),
            review_timers(values),
            oauth_token_url=token_url,
            oauth_client_id=client_id,
            oauth_client_secret=client_secret,
        )


def build_deps(settings: WorkerSettings) -> GraphDeps:
    """The graph's real adapters from the environment; every misconfiguration fails here."""
    llm = LlmSettings.from_env()
    token_source: ClientCredentialsTokenSource | None = None
    if settings.oauth_token_url and settings.oauth_client_secret:
        token_source = ClientCredentialsTokenSource(
            settings.oauth_token_url,
            settings.oauth_client_id,
            settings.oauth_client_secret,
        )
    return GraphDeps(
        model=build_chat_model(llm),
        llm=llm,
        tools=McpToolbox(settings.mcp_url),
        registry=AgentRegistry(
            load_registry_config(),
            load_trust(),
            httpx.AsyncClient(event_hooks={"request": [ainject_trace]}),
        ),
        a2a=A2AClient(token_source=token_source),
        policy=load_policy(),
    )


def build_worker(
    client: Client,
    deps: GraphDeps,
    store: TaskStateStore,
    fault: str | None = None,
    *,
    task_queue: str = TASK_QUEUE,
    max_cached_workflows: int = 1000,
    approver_jwks: Mapping[str, Any] | None = None,
    review_timers: tuple[int, int, int] | None = None,
) -> Worker:
    """The workflow and its activities on ``task_queue`` (tests disable the workflow cache)."""
    activities = IncidentActivities(
        deps, store, fault, approver_jwks=approver_jwks, review_timers=review_timers
    )
    return Worker(
        client,
        task_queue=task_queue,
        workflows=[IncidentResponseWorkflow],
        workflow_runner=workflow_runner(),
        activities=activities.definitions(),
        max_cached_workflows=max_cached_workflows,
        # The SDK holds heartbeats back up to 0.8 x the heartbeat timeout (16 s): the delegation's
        # remote task id must reach the server at once, or a kill in that window sends it twice.
        max_heartbeat_throttle_interval=timedelta(seconds=1),
    )


async def _healthz(_request: Request) -> JSONResponse:
    return JSONResponse({"status": "ok"})


async def _run(settings: WorkerSettings) -> None:  # pragma: no cover - exercised by compose
    deps = build_deps(settings)
    if settings.fault is not None:
        _log.warning("fault point %s is active (test-only)", settings.fault)
    client = await settings.backends.temporal(lazy=False)
    store = settings.backends.store(create_table=False)
    health = Starlette(routes=[Route("/healthz", _healthz, methods=["GET"])])
    server = uvicorn.Server(uvicorn.Config(health, host="0.0.0.0", port=settings.port))  # noqa: S104
    worker = build_worker(
        client,
        deps,
        store,
        settings.fault,
        approver_jwks=settings.approver_jwks,
        review_timers=settings.review_timers,
    )
    async with worker:  # stops when uvicorn stops
        await server.serve()


def main() -> None:  # pragma: no cover - process entry point, exercised by compose
    logging.basicConfig(level=logging.INFO)
    configure("mesh-diagnosis-worker")
    asyncio.run(_run(WorkerSettings.from_env()))
