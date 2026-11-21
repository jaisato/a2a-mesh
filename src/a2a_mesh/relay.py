"""siblings-relay: lets three mesh containers, and only them, reach the siblings' loopback ports.

rodalies-pulse, legacy-to-ai and pregunta-dades publish their ports on the host's 127.0.0.1 only,
where no container reaches. ``compose.siblings.yaml`` creates a dedicated network, ``siblings``
(``10.217.61.0/29``, gateway ``10.217.61.1``), and gives ``ops-agent``, ``mesh-tools`` and
``mesh-intake`` fixed addresses on it. This process runs on the host network, listens on that
gateway address only and pipes a connection to ``127.0.0.1`` on the same port only when its peer
address is allowlisted for that port: ops-agent for legacy-to-ai (18081), mesh-tools for
pregunta-dades (18084) and rodalies-pulse (18085), mesh-intake for rodalies-pulse. Any other
container on the host can route to the gateway address, so the allowlist, not the address, is what
refuses it. At most ``MAX_CONNECTIONS`` at once; a connection idle for ``IDLE_SECONDS`` in either
direction is closed. It reads nothing it forwards. What it cannot protect is in ADR-0008.
"""

import asyncio
import functools
import ipaddress
import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final

__all__ = [
    "DEFAULT_ROUTES",
    "GATEWAY",
    "SUBNET",
    "Route",
    "main",
    "routes_from_env",
    "serve",
]

# Must match the `siblings` network and the ipv4_address values of compose.siblings.yaml.
SUBNET: Final = ipaddress.ip_network("10.217.61.0/29")
GATEWAY: Final = "10.217.61.1"
OPS_AGENT: Final = "10.217.61.2"
MESH_TOOLS: Final = "10.217.61.3"
MESH_INTAKE: Final = "10.217.61.4"
HOST_ENV: Final = "MESH_RELAY_HOST"
ROUTES_ENV: Final = "MESH_RELAY_ROUTES"
MAX_CONNECTIONS: Final = 32
IDLE_SECONDS: Final = 120.0
_CHUNK: Final = 64 * 1024
_LOG = logging.getLogger("a2a_mesh.relay")


@dataclass(frozen=True, slots=True)
class Route:
    target: tuple[str, int]
    peers: frozenset[str]


DEFAULT_ROUTES: Final = {
    18081: frozenset({OPS_AGENT}),  # legacy-to-ai
    18084: frozenset({MESH_TOOLS}),  # pregunta-dades
    18085: frozenset({MESH_TOOLS, MESH_INTAKE}),  # rodalies-pulse
}


class _Slots:
    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.active = 0


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, idle: float) -> None:
    try:
        while chunk := await asyncio.wait_for(reader.read(_CHUNK), idle):
            writer.write(chunk)
            await writer.drain()
        if writer.can_write_eof():
            writer.write_eof()  # a half-close passes through; the other direction keeps flowing
    except TimeoutError:
        raise  # idle: the task group cancels the other direction and the connection closes
    except OSError:
        pass


async def _forward(
    route: Route,
    slots: _Slots,
    idle: float,
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
) -> None:
    peer = writer.get_extra_info("peername")
    if not peer or peer[0] not in route.peers or slots.active >= slots.limit:
        _LOG.warning("refused %s on port %s", peer[0] if peer else "?", route.target[1])
        writer.close()
        return
    slots.active += 1
    try:
        try:
            upstream_reader, upstream_writer = await asyncio.open_connection(*route.target)
        except OSError:
            return  # the sibling is down: the client sees a closed connection
        try:
            async with asyncio.TaskGroup() as group:
                group.create_task(_pipe(reader, upstream_writer, idle))
                group.create_task(_pipe(upstream_reader, writer, idle))
        except* TimeoutError:
            pass
        finally:
            upstream_writer.close()
    finally:
        slots.active -= 1
        writer.close()


async def serve(
    listen: str,
    routes: Mapping[int, Route],
    *,
    max_connections: int = MAX_CONNECTIONS,
    idle_seconds: float = IDLE_SECONDS,
) -> list[asyncio.Server]:
    """One listener per ``listen:port``; all of them share the connection cap."""
    slots = _Slots(max_connections)
    return [
        await asyncio.start_server(
            functools.partial(_forward, route, slots, idle_seconds), listen, port
        )
        for port, route in routes.items()
    ]


def _peer(text: str) -> str:
    address = ipaddress.ip_address(text.strip())
    if (
        address not in SUBNET
        or str(address) == GATEWAY
        or address
        in (
            SUBNET.network_address,
            SUBNET.broadcast_address,
        )
    ):
        raise ValueError(f"{ROUTES_ENV}: {address} is not a mesh address of the siblings network")
    return str(address)


def routes_from_env(env: Mapping[str, str]) -> tuple[str, dict[int, Route]]:
    """The gateway address to listen on and the per-port peer allowlist (``MESH_RELAY_ROUTES``,
    ``port=peer,peer;…``, defaults to ``DEFAULT_ROUTES``); anything else is refused."""
    host = env.get(HOST_ENV) or GATEWAY
    if host != GATEWAY:
        raise ValueError(f"{HOST_ENV} must be the siblings network gateway {GATEWAY}, not {host}")
    allowed: dict[int, frozenset[str]] = dict(DEFAULT_ROUTES)
    if raw := env.get(ROUTES_ENV):
        allowed = {}
        for item in filter(None, (part.strip() for part in raw.split(";"))):
            port, _, peers = item.partition("=")
            if not port.strip().isdigit() or not 1024 <= int(port) <= 65535 or not peers.strip():
                raise ValueError(f"{ROUTES_ENV} must be port=peer,peer;… with unprivileged ports")
            allowed[int(port)] = frozenset(_peer(peer) for peer in peers.split(",") if peer.strip())
        if not allowed:
            raise ValueError(f"{ROUTES_ENV} lists no route")
    return GATEWAY, {port: Route(("127.0.0.1", port), peers) for port, peers in allowed.items()}


async def _run() -> None:  # pragma: no cover - process entry point, exercised by compose
    listen, routes = routes_from_env(os.environ)
    servers = await serve(listen, routes)
    for port, route in routes.items():
        _LOG.info(
            "relaying %s:%s to 127.0.0.1 for %s", listen, port, ", ".join(sorted(route.peers))
        )
    await asyncio.gather(*(server.serve_forever() for server in servers))


def main() -> None:  # pragma: no cover - process entry point, exercised by compose
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    asyncio.run(_run())


if __name__ == "__main__":  # pragma: no cover
    main()
