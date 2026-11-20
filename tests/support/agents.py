"""Resolve the in-process fake comms agent through the real registry."""

import httpx

from a2a_mesh.registry import AgentConfig, AgentEndpoint, AgentRegistry, RegistryConfig
from tests.support.fake_comms import BASE, FakeComms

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
