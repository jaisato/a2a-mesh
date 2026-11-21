"""siblings-relay pipes bytes both ways and listens only on the host-gateway address."""

import asyncio

import pytest

from a2a_mesh.relay import routes_from_env, serve


async def _echo(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    writer.write(b"echo:" + await reader.read(100))
    await writer.drain()
    writer.close()


@pytest.mark.anyio
async def test_connections_are_piped_to_the_target() -> None:
    upstream = await asyncio.start_server(_echo, "127.0.0.1", 0)
    target = upstream.sockets[0].getsockname()[1]
    (relay,) = await serve("127.0.0.1", {0: ("127.0.0.1", target)})
    port = relay.sockets[0].getsockname()[1]
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(b"GET /health")
    await writer.drain()
    assert await asyncio.wait_for(reader.read(100), 5) == b"echo:GET /health"
    writer.close()
    upstream.close()
    await upstream.wait_closed()
    # with the sibling down, the relay closes the connection instead of hanging
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    assert await asyncio.wait_for(reader.read(100), 5) == b""
    writer.close()
    relay.close()


def test_routes_from_env() -> None:
    address, routes = routes_from_env({"MESH_RELAY_HOST": "172.17.0.1"})
    assert address == "172.17.0.1"
    assert routes == {port: ("127.0.0.1", port) for port in (18081, 18084, 18085)}
    assert routes_from_env({"MESH_RELAY_HOST": "172.17.0.1", "MESH_RELAY_PORTS": "18085"})[1] == {
        18085: ("127.0.0.1", 18085)
    }
    for env in (
        {"MESH_RELAY_HOST": "0.0.0.0"},  # noqa: S104 - the case it refuses
        {"MESH_RELAY_HOST": "127.0.0.1"},
        {"MESH_RELAY_HOST": "172.17.0.1", "MESH_RELAY_PORTS": "22"},
        {"MESH_RELAY_HOST": "172.17.0.1", "MESH_RELAY_PORTS": ","},
    ):
        with pytest.raises(ValueError, match=r"refusing|MESH_RELAY_PORTS"):
            routes_from_env(env)
