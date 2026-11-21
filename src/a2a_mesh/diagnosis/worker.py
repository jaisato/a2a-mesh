"""The diagnosis worker: runs ``IncidentResponseWorkflow`` and its activities (queue ``diagnosis``).

Same image as the A2A server, its own process (``diagnosis-worker``). It wires the graph's real
adapters (LLM, mesh-tools, the signed-card registry, the A2A client towards comms) and the task
store it publishes to, and serves ``/healthz`` on ``PORT`` for the Compose healthcheck. The fake
LLM and ``MESH_FAULT_POINT`` are refused at startup unless ``MESH_ENV`` is ``local`` or ``test``.
"""

import asyncio
import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import timedelta

import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from temporalio.client import Client
from temporalio.worker import Worker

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
from a2a_mesh.telemetry import configure
from a2a_mesh.telemetry.spans import ainject_trace
from a2a_mesh.telemetry.temporal import MeshTracingInterceptor

__all__ = ["WorkerSettings", "build_deps", "build_worker", "main"]

_log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class WorkerSettings:
    mcp_url: str
    port: int
    backends: Backends
    fault: str | None

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "WorkerSettings":
        values = os.environ if env is None else env
        return cls(
            values.get("MESH_MCP_URL", "http://mesh-tools:8080/mcp"),
            int(values.get("PORT", "8080")),
            Backends.from_env(values),
            fault_point(values),
        )


def build_deps(settings: WorkerSettings) -> GraphDeps:
    """The graph's real adapters from the environment; every misconfiguration fails here."""
    llm = LlmSettings.from_env()
    return GraphDeps(
        model=build_chat_model(llm),
        llm=llm,
        tools=McpToolbox(settings.mcp_url),
        registry=AgentRegistry(
            load_registry_config(),
            load_trust(),
            httpx.AsyncClient(event_hooks={"request": [ainject_trace]}),
        ),
        a2a=A2AClient(),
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
) -> Worker:
    """The workflow and its activities on ``task_queue`` (tests disable the workflow cache)."""
    return Worker(
        client,
        task_queue=task_queue,
        workflows=[IncidentResponseWorkflow],
        activities=IncidentActivities(deps, store, fault).definitions(),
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
    client = await Client.connect(
        settings.backends.temporal_address,
        namespace=settings.backends.temporal_namespace,
        interceptors=[MeshTracingInterceptor()],  # the workflow and activities continue the trace
    )
    store = settings.backends.store(create_table=False)
    health = Starlette(routes=[Route("/healthz", _healthz, methods=["GET"])])
    server = uvicorn.Server(uvicorn.Config(health, host="0.0.0.0", port=settings.port))  # noqa: S104
    async with build_worker(client, deps, store, settings.fault):  # stops when uvicorn stops
        await server.serve()


def main() -> None:  # pragma: no cover - process entry point, exercised by compose
    logging.basicConfig(level=logging.INFO)
    configure("mesh-diagnosis-worker")
    asyncio.run(_run(WorkerSettings.from_env()))
