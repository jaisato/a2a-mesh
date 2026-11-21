"""Resolve the in-process fake agents (comms; ops too for the review path) via the registry."""

import httpx

from a2a_mesh.registry import AgentConfig, AgentEndpoint, AgentRegistry, RegistryConfig
from tests.support.fake_comms import BASE, FakeComms
from tests.support.fake_ops import BASE as OPS_BASE
from tests.support.fake_ops import FakeOps

COMMS_CONFIG = RegistryConfig(
    (
        AgentConfig(
            "comms-agent",
            BASE,
            f"{BASE}/.well-known/jwks.json",
            frozenset({"draft_notice", "publish_notice"}),
        ),
    ),
    cache_ttl_seconds=300,
)


def comms_registry(fake: FakeComms, transport: httpx.AsyncBaseTransport) -> AgentRegistry:
    http = httpx.AsyncClient(transport=transport)
    return AgentRegistry(COMMS_CONFIG, {"comms-agent": frozenset({fake.key.kid})}, http)


async def comms_endpoint(fake: FakeComms, transport: httpx.AsyncBaseTransport) -> AgentEndpoint:
    return await comms_registry(fake, transport).resolve("draft_notice")


MESH_CONFIG = RegistryConfig(
    (
        *COMMS_CONFIG.agents,
        AgentConfig(
            "ops-agent",
            OPS_BASE,
            f"{OPS_BASE}/.well-known/jwks.json",
            frozenset({"propose_ticket", "open_ticket"}),
        ),
    ),
    cache_ttl_seconds=300,
)


class MeshTransport(httpx.AsyncBaseTransport):
    """Routes each request to the in-process agent its host names (comms-agent, ops-agent)."""

    def __init__(self, routes: dict[str, httpx.AsyncBaseTransport]) -> None:
        self._routes = routes

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return await self._routes[request.url.host].handle_async_request(request)


def mesh_transport(comms: FakeComms, ops: FakeOps) -> MeshTransport:
    return MeshTransport({"comms-agent": comms.transport(), "ops-agent": ops.transport()})


def mesh_registry(
    comms: FakeComms, ops: FakeOps, transport: httpx.AsyncBaseTransport
) -> AgentRegistry:
    pinned = {"comms-agent": frozenset({comms.key.kid}), "ops-agent": frozenset({ops.key.kid})}
    return AgentRegistry(MESH_CONFIG, pinned, httpx.AsyncClient(transport=transport))
