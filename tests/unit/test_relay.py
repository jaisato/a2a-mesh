"""siblings-relay: per-port peer allowlist, connection cap, idle timeout, gateway-only listening."""

import asyncio
import logging
from pathlib import Path

import pytest
import yaml

from a2a_mesh.relay import (
    DEFAULT_ROUTES,
    GATEWAY,
    MESH_INTAKE,
    MESH_TOOLS,
    OPS_AGENT,
    SUBNET,
    Route,
    routes_from_env,
    serve,
)
from tests.support.telemetry import Telemetry

ROOT = Path(__file__).resolve().parents[2]


class Upstream:
    """An echo server that counts the connections that reach it (the sibling)."""

    def __init__(self) -> None:
        self.connections = 0
        self.server: asyncio.Server | None = None

    async def _echo(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.connections += 1
        data = await reader.read(100)
        if data:
            writer.write(b"echo:" + data)
            await writer.drain()
        await reader.read(100)  # hold the connection until the client closes it
        writer.close()

    async def start(self) -> int:
        self.server = await asyncio.start_server(self._echo, "127.0.0.1", 0)
        port: int = self.server.sockets[0].getsockname()[1]
        return port


def _port(server: asyncio.Server) -> int:
    port: int = server.sockets[0].getsockname()[1]
    return port


async def _exchange(port: int, payload: bytes = b"GET /health") -> bytes:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(payload)
    await writer.drain()
    try:
        answer = await asyncio.wait_for(reader.read(100), 5)
    except ConnectionResetError:
        answer = b""  # refused after our bytes arrived: the kernel resets instead of closing
    writer.close()
    return answer


@pytest.mark.anyio
async def test_a_peer_is_piped_only_on_the_ports_it_is_allowlisted_for() -> None:
    upstream = Upstream()
    target = ("127.0.0.1", await upstream.start())
    # The test client connects from 127.0.0.1: allowlisted for the first port, not the second
    # (which only mesh-intake's address may use), as ops-agent is for 18081 and not for 18085.
    (allowed,) = await serve("127.0.0.1", {0: Route(target, frozenset({"127.0.0.1"}))})
    (other,) = await serve("127.0.0.1", {0: Route(target, frozenset({"10.217.61.4"}))})
    assert await _exchange(_port(allowed)) == b"echo:GET /health"
    assert await _exchange(_port(other)) == b""  # closed before anything reaches the sibling
    assert upstream.connections == 1
    allowed.close()
    other.close()


@pytest.mark.anyio
async def test_the_connection_cap_and_the_idle_timeout() -> None:
    upstream = Upstream()
    target = ("127.0.0.1", await upstream.start())
    (relay,) = await serve(
        "127.0.0.1",
        {0: Route(target, frozenset({"127.0.0.1"}))},
        max_connections=1,
        idle_seconds=0.3,
    )
    port = _port(relay)
    held_reader, held_writer = await asyncio.open_connection("127.0.0.1", port)
    held_writer.write(b"first")
    await held_writer.drain()
    assert await asyncio.wait_for(held_reader.read(100), 5) == b"echo:first"
    assert await _exchange(port, b"second") == b""  # over the cap: closed at once
    # the held connection now sits idle: the relay closes it
    assert await asyncio.wait_for(held_reader.read(100), 5) == b""
    held_writer.close()
    await asyncio.sleep(0.05)
    assert await _exchange(port, b"third") == b"echo:third"  # its slot was freed
    relay.close()


@pytest.mark.anyio
async def test_a_down_sibling_closes_the_connection() -> None:
    upstream = Upstream()
    port = await upstream.start()
    assert upstream.server is not None
    upstream.server.close()
    await upstream.server.wait_closed()
    (relay,) = await serve("127.0.0.1", {0: Route(("127.0.0.1", port), frozenset({"127.0.0.1"}))})
    assert await _exchange(_port(relay)) == b""
    relay.close()


def test_routes_from_env() -> None:
    listen, routes = routes_from_env({})
    assert listen == GATEWAY == "10.217.61.1"
    assert {port: route.peers for port, route in routes.items()} == DEFAULT_ROUTES
    assert routes[18081].peers == {"10.217.61.2"}  # ops-agent only reaches legacy-to-ai
    assert all(route.target == ("127.0.0.1", port) for port, route in routes.items())
    assert routes_from_env({"MESH_RELAY_HOST": GATEWAY})[0] == GATEWAY
    _, custom = routes_from_env({"MESH_RELAY_ROUTES": "28085=10.217.61.3,10.217.61.4;"})
    assert custom == {28085: Route(("127.0.0.1", 28085), frozenset({"10.217.61.3", "10.217.61.4"}))}


@pytest.mark.parametrize(
    ("env", "match"),
    [
        ({"MESH_RELAY_HOST": "172.17.0.1"}, "must be the siblings network gateway"),
        ({"MESH_RELAY_HOST": "192.168.1.20"}, "must be the siblings network gateway"),
        ({"MESH_RELAY_HOST": "0.0.0.0"}, "must be the siblings network gateway"),  # noqa: S104
        ({"MESH_RELAY_ROUTES": "18085=192.168.1.20"}, "not a mesh address"),
        ({"MESH_RELAY_ROUTES": "18085=10.217.61.1"}, "not a mesh address"),
        ({"MESH_RELAY_ROUTES": "18085=10.217.61.7"}, "not a mesh address"),
        ({"MESH_RELAY_ROUTES": "22=10.217.61.3"}, "unprivileged"),
        ({"MESH_RELAY_ROUTES": "18085="}, "unprivileged"),
        ({"MESH_RELAY_ROUTES": ";"}, "no route"),
    ],
)
def test_anything_but_the_gateway_and_mesh_peers_is_refused(
    env: dict[str, str], match: str
) -> None:
    with pytest.raises(ValueError, match=match):
        routes_from_env(env)


def test_compose_matches_the_relay_allowlist() -> None:
    compose = yaml.safe_load((ROOT / "compose.siblings.yaml").read_text(encoding="utf-8"))
    (pool,) = compose["networks"]["siblings"]["ipam"]["config"]
    assert (pool["subnet"], pool["gateway"]) == (str(SUBNET), GATEWAY)
    services = compose["services"]
    addresses = {
        name: services[name]["networks"]["siblings"]["ipv4_address"]
        for name in ("ops-agent", "mesh-tools", "mesh-intake")
    }
    assert addresses == {
        "ops-agent": OPS_AGENT,
        "mesh-tools": MESH_TOOLS,
        "mesh-intake": MESH_INTAKE,
    }
    assert services["siblings-relay"]["network_mode"] == "host"
    assert "ports" not in str(services)  # nothing in the overlay publishes a port


@pytest.mark.anyio
async def test_refused_connections_are_counted_and_warnings_are_rate_limited(
    caplog: pytest.LogCaptureFixture, telemetry: Telemetry
) -> None:
    upstream = Upstream()
    target = ("127.0.0.1", await upstream.start())
    clock = [100.0]
    (relay,) = await serve(
        "127.0.0.1",
        {0: Route(target, frozenset({"10.217.61.4"}))},
        refusal_burst=2,
        refusal_window_seconds=60.0,
        clock=lambda: clock[0],
    )
    port = _port(relay)
    with caplog.at_level(logging.WARNING, logger="a2a_mesh.relay"):
        for _ in range(7):
            assert await _exchange(port) == b""
        # Only the burst (2) warned during the window; the other 5 were suppressed.
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 2
        clock[0] += 60.0
        assert await _exchange(port) == b""
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 3
        assert "5 earlier refusals suppressed" in warnings[-1].getMessage()
    assert telemetry.points()["mesh.relay.refused"] == [({"mesh.reason": "peer_not_allowed"}, 8)]
    relay.close()


@pytest.mark.anyio
async def test_connection_cap_refusals_count_with_connection_cap_reason(
    telemetry: Telemetry,
) -> None:
    upstream = Upstream()
    target = ("127.0.0.1", await upstream.start())
    (relay,) = await serve(
        "127.0.0.1",
        {0: Route(target, frozenset({"127.0.0.1"}))},
        max_connections=1,
        idle_seconds=2.0,
    )
    port = _port(relay)
    held_reader, held_writer = await asyncio.open_connection("127.0.0.1", port)
    held_writer.write(b"first")
    await held_writer.drain()
    assert await asyncio.wait_for(held_reader.read(100), 5) == b"echo:first"
    assert await _exchange(port, b"second") == b""
    held_writer.close()
    assert telemetry.points()["mesh.relay.refused"] == [({"mesh.reason": "connection_cap"}, 1)]
    relay.close()
